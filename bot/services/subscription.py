"""BME Premium Subscription Service, Feature Gating & On-Chain USDT (BSC) Payment Verifier (v2.0.0)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from bot.config import BOT_VERSION
from bot.formatting import DHAKA_TZ, ensure_utc, escape, format_dhaka_event_datetime
from bot.i18n import normalize_lang
from bot.ui import mark_protected_notification_message

logger = logging.getLogger(__name__)

# Official Binance-Peg BSC-USD (USDT BEP-20) contract address — strictly enforced!
BSC_USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"
BSC_USDT_DECIMALS = 18
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DEFAULT_BSC_PUBLIC_RPC = "https://bsc-dataseed.binance.org"
DEFAULT_BSC_PUBLIC_RPCS: tuple[str, ...] = (
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.binance.org",
    "https://bsc-dataseed2.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
    "https://bsc-rpc.publicnode.com",
)

MIN_SUB_MONTHS = 1
MAX_SUB_MONTHS = 12
MIN_SUB_DAYS = 30
MAX_SUB_DAYS = 365
DAYS_PER_MONTH = 30
MIN_CHANNEL_ADMIN_SUBS = 3000
MAX_GIFT_DAYS = 365
CHANNEL_REJECT_COOLDOWN_HOURS = 24
GIFT_RATE_LIMIT_MAX = 30
GIFT_RATE_LIMIT_WINDOW_SECONDS = 60.0
CHANNEL_SUBMIT_RATE_LIMIT_MAX = 5
CHANNEL_SUBMIT_RATE_LIMIT_WINDOW_SECONDS = 60.0

# Exact Decimal amount tolerance (up to 0.02 USDT short is accepted; no tx age limit)
PAYMENT_AMOUNT_TOLERANCE_USDT = Decimal("0.02")
DEFAULT_RECEIPT_RETRY_ATTEMPTS = 3
DEFAULT_RECEIPT_RETRY_DELAYS: tuple[float, ...] = (1.5, 2.0)
VERIFY_RATE_LIMIT_MAX = 5
VERIFY_RATE_LIMIT_WINDOW_SECONDS = 60.0
CACHE_TTL_SECONDS = 25.0
SUB_AUTH_CACHE_TTL_SECONDS = 30.0
MAX_SUB_CACHE_ENTRIES = 5000

ETH_ADDR_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
TELEGRAM_CHANNEL_LINK_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/=-]{3,120}$",
    re.IGNORECASE,
)
USERNAME_RE = re.compile(r"^@?[A-Za-z][A-Za-z0-9_]{2,31}$")
CONTACT_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
CHANNEL_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
PRIVATE_INVITE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)",
    re.IGNORECASE,
)


class ChannelApplicationError(ValueError):
    """Structured BN/EN error for channel applications and premium gifts."""

    def __init__(
        self,
        code: str,
        *,
        message_en: str = "",
        message_bn: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.message_en = message_en or code
        self.message_bn = message_bn or message_en or code
        self.extra = dict(extra or {})


def normalize_contact_username(raw: Any) -> str:
    """Validate and normalise required contact Telegram username (5-32 chars, starts with letter, lowercase, no @)."""
    s = str(raw or "").strip()
    if not s:
        raise ChannelApplicationError(
            "contact_username_required",
            message_en="Contact Telegram username is required so admins can reach you.",
            message_bn="যোগাযোগের Telegram username অবশ্যই দিতে হবে, যাতে admin-রা যোগাযোগ করতে পারে।",
        )
    cleaned = s[1:] if s.startswith("@") else s
    if not CONTACT_USERNAME_RE.match(cleaned):
        raise ChannelApplicationError(
            "invalid_contact_username",
            message_en="Invalid Telegram username (5–32 chars, letters/digits/underscore, must start with a letter).",
            message_bn="সঠিক Telegram username দিন (৫–৩২ অক্ষর, অক্ষর দিয়ে শুরু, শুধু অক্ষর/সংখ্যা/আন্ডারস্কোর)।",
        )
    return cleaned.lower()


def normalize_channel_reference(raw: Any) -> tuple[str, str]:
    """Reduce any public Telegram channel link/username/post URL to (canonical_key, display_link).

    Rejects private invite links (t.me/+... / joinchat/...) with a clear BN/EN error.
    """
    s = str(raw or "").strip()
    if not s:
        raise ChannelApplicationError(
            "invalid_channel_link",
            message_en="Please enter a public Telegram channel link or @username.",
            message_bn="অনুগ্রহ করে একটি পাবলিক Telegram channel link বা @username দিন।",
        )
    if PRIVATE_INVITE_RE.match(s):
        raise ChannelApplicationError(
            "private_channel_link_not_supported",
            message_en="Private invite links cannot be verified automatically. Please submit your public channel link or @username.",
            message_bn="প্রাইভেট ইনভাইট লিংক যাচাই করা যায় না। অনুগ্রহ করে পাবলিক channel link বা @username দিন।",
        )

    # Strip query string and fragment before extracting handle
    no_query = re.split(r"[?#]", s, maxsplit=1)[0].strip()
    handle = ""
    had_url = False

    m_url = re.match(
        r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([^/\s]+)(?:/.*)?$",
        no_query,
        re.IGNORECASE,
    )
    if m_url:
        had_url = True
        handle = m_url.group(1).strip()
        if handle.lower() == "s":
            # Handle https://t.me/s/ChannelName preview URLs cleanly
            m_s = re.match(
                r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/s/([^/\s]+)(?:/.*)?$",
                no_query,
                re.IGNORECASE,
            )
            handle = m_s.group(1).strip() if m_s else ""
    else:
        handle = no_query[1:] if no_query.startswith("@") else no_query
        if "/" in handle or " " in handle:
            handle = ""

    if handle.startswith("+") or handle.lower() == "joinchat":
        raise ChannelApplicationError(
            "private_channel_link_not_supported",
            message_en="Private invite links cannot be verified automatically. Please submit your public channel link or @username.",
            message_bn="প্রাইভেট ইনভাইট লিংক যাচাই করা যায় না। অনুগ্রহ করে পাবলিক channel link বা @username দিন।",
        )
    if not handle or not CHANNEL_HANDLE_RE.match(handle):
        raise ChannelApplicationError(
            "invalid_channel_link",
            message_en="Please enter a valid public Telegram channel link (e.g. https://t.me/ChannelName or @ChannelName).",
            message_bn="সঠিক পাবলিক Telegram channel link বা @username দিন (যেমন https://t.me/ChannelName বা @ChannelName)।",
        )

    canonical_key = handle.lower()
    if had_url:
        display_link = s if s.lower().startswith(("http://", "https://")) else f"https://{s}"
    else:
        display_link = f"https://t.me/{handle}"
    return canonical_key, display_link


def format_dhaka_gift_date(dt: datetime) -> str:
    """Format expiry date in Asia/Dhaka human format (e.g. '22 Dec 2026')."""
    local_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    return f"{local_dt.day} {local_dt.strftime('%b %Y')}"


def render_gift_notification_message(
    days: int,
    expires_at: datetime,
    lang: str,
) -> str:
    """Locked BN/EN transactional notification template for gifted Premium days (Section 3.5)."""
    norm = normalize_lang(lang)
    expiry_date = format_dhaka_gift_date(expires_at)
    if norm == "bn":
        return (
            "🎁 <b>Premium Gift পেয়েছো!</b>\n"
            f"তোমাকে <b>{int(days)} দিনের</b> Premium gift দেওয়া হয়েছে।\n"
            f"মেয়াদ শেষ: <b>{escape(expiry_date)}</b>\n"
            "এখন সব Premium feature ব্যবহার করতে পারবে।"
        )
    return (
        "🎁 <b>You received a Premium Gift!</b>\n"
        f"You have been gifted <b>{int(days)} days</b> of Premium.\n"
        f"Valid until: <b>{escape(expiry_date)}</b>\n"
        "All Premium features are now unlocked for you."
    )


def parse_strict_gift_days(raw: Any) -> int:
    """Strictly parse integer gift days in [1, 365]; reject bool, float, decimal strings, <=0, >365."""
    if isinstance(raw, bool) or raw is None:
        raise ChannelApplicationError(
            "invalid_gift_days",
            message_en="Days must be a whole number between 1 and 365.",
            message_bn="দিন ১ থেকে ৩৬৫ এর মধ্যে একটি পূর্ণ সংখ্যা হতে হবে।",
        )
    if isinstance(raw, float):
        raise ChannelApplicationError(
            "invalid_gift_days",
            message_en="Days must be a whole number between 1 and 365 (no decimals).",
            message_bn="দিন ১ থেকে ৩৬৫ এর মধ্যে একটি পূর্ণ সংখ্যা হতে হবে (দশমিক গ্রহণযোগ্য নয়)।",
        )
    if isinstance(raw, int):
        val = raw
    else:
        s = str(raw).strip()
        if not re.fullmatch(r"\d+", s):
            raise ChannelApplicationError(
                "invalid_gift_days",
                message_en="Days must be a whole number between 1 and 365.",
                message_bn="দিন ১ থেকে ৩৬৫ এর মধ্যে একটি পূর্ণ সংখ্যা হতে হবে।",
            )
        val = int(s)
    if val < 1 or val > MAX_GIFT_DAYS:
        raise ChannelApplicationError(
            "invalid_gift_days",
            message_en="Days must be a whole number between 1 and 365.",
            message_bn="দিন ১ থেকে ৩৬৫ এর মধ্যে একটি পূর্ণ সংখ্যা হতে হবে।",
        )
    return val

# Canonical 10 Granular Controlled Features (v2.0.3)
CONTROLLED_FEATURES: tuple[dict[str, Any], ...] = (
    {
        "key": "spot_tournament",
        "name_en": "Binance Internal Spot",
        "name_bn": "বাইন্যান্স ইন্টারনাল স্পট",
        "benefits_en": "• Live Spot Trading Tournaments, full rank tables & proportional pool breakdown",
        "benefits_bn": "• লাইভ স্পট ট্রেডিং টুর্নামেন্ট, সম্পূর্ণ র‍্যাংক টেবিল ও রিওয়ার্ড হিসাব",
        "category_key": "binance_internal",
        "subcategory_key": "spot_trading_tournament",
        "event_type": "spot_tournament",
        "legacy_key": "binance_internal",
        "kind": "browse",
    },
    {
        "key": "web3_defi",
        "name_en": "Binance Web3 DeFi",
        "name_bn": "বাইন্যান্স Web3 DeFi",
        "benefits_en": "• Web3 DeFi vaults, on-chain participant estimates, APY & redemption rules",
        "benefits_bn": "• Web3 DeFi ভল্ট, অন-চেইন অংশগ্রহণকারী হিসাব, APY ও রিডেম্পশন নিয়ম",
        "category_key": "binance_web3",
        "subcategory_key": "defi_event",
        "event_type": "defi",
        "legacy_key": "binance_web3",
        "kind": "browse",
    },
    {
        "key": "web3_booster",
        "name_en": "Booster",
        "name_bn": "বুস্টার (Booster)",
        "benefits_en": "• Binance Wallet Booster campaigns, quest lists, vesting & claim schedules",
        "benefits_bn": "• বাইন্যান্স ওয়ালেট বুস্টার ক্যাম্পেইন, কোয়েস্ট তালিকা ও ক্লেইম সময়সূচী",
        "category_key": "binance_web3",
        "subcategory_key": "booster_campaign",
        "event_type": "booster",
        "legacy_key": "binance_web3",
        "kind": "browse",
    },
    {
        "key": "web3_pre_tge",
        "name_en": "Pre-TGE",
        "name_bn": "Pre-TGE",
        "benefits_en": "• Pre-TGE campaigns, commit windows, Alpha Points thresholds & allocations",
        "benefits_bn": "• Pre-TGE ক্যাম্পেইন, কমিট সময়সীমা, আলফা পয়েন্টস শর্ত ও অ্যালোকেশন",
        "category_key": "binance_web3",
        "subcategory_key": "pre_tge",
        "event_type": "pre_tge",
        "legacy_key": "binance_web3",
        "kind": "browse",
    },
    {
        "key": "alpha_points",
        "name_en": "Alpha Points",
        "name_bn": "আলফা পয়েন্টস",
        "benefits_en": "• Alpha Points airdrops, live threshold drops, claim windows & rules",
        "benefits_bn": "• আলফা পয়েন্টস এয়ারড্রপ, লাইভ থ্রেশহোল্ড ড্রপ ও ক্লেইম সময়সীমা",
        "category_key": "binance_alpha",
        "subcategory_key": "alpha_points_events",
        "event_type": "alpha_points",
        "legacy_key": "binance_alpha",
        "kind": "browse",
    },
    {
        "key": "alpha_trading",
        "name_en": "Alpha Trading",
        "name_bn": "আলফা ট্রেডিং",
        "benefits_en": "• Alpha Trading Competitions, Early Bird boost multipliers & round details",
        "benefits_bn": "• আলফা ট্রেডিং কম্পিটিশন, আর্লি বার্ড বুস্ট মাল্টিপ্লায়ার ও রাউন্ড তথ্য",
        "category_key": "binance_alpha",
        "subcategory_key": "alpha_trading_competition",
        "event_type": "alpha_trading",
        "legacy_key": "binance_alpha",
        "kind": "browse",
    },
    {
        "key": "calculators",
        "name_en": "Reward Calculator",
        "name_bn": "রিওয়ার্ড ক্যালকুলেটর",
        "benefits_en": "• Spot Reward Calculator & Alpha Effective Volume Calculator with live data",
        "benefits_bn": "• স্পট রিওয়ার্ড ক্যালকুলেটর ও আলফা ইফেক্টিভ ভলিউম ক্যালকুলেটর",
        "category_key": None,
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "leaderboard_notifications",
        "name_en": "Leaderboard Notifications",
        "name_bn": "লিডারবোর্ড নোটিফিকেশন",
        "benefits_en": "• Instant alerts whenever Spot Tournament leaderboards update",
        "benefits_bn": "• স্পট টুর্নামেন্ট লিডারবোর্ড আপডেট হওয়ার সাথে সাথে তাৎক্ষণিক অ্যালার্ট",
        "category_key": None,
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": "notifications",
        "kind": "notification",
    },
    {
        "key": "new_event_notifications",
        "name_en": "New Event Notifications",
        "name_bn": "নতুন ইভেন্ট নোটিফিকেশন",
        "benefits_en": "• Instant alerts for new Binance events, reminders & key milestones",
        "benefits_bn": "• নতুন বাইন্যান্স ইভেন্ট, রিমাইন্ডার ও গুরুত্বপূর্ণ আপডেটের তাৎক্ষণিক অ্যালার্ট",
        "category_key": None,
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": "notifications",
        "kind": "notification",
    },
    {
        "key": "join_guides",
        "name_en": "Join Guides",
        "name_bn": "জয়েন গাইড",
        "benefits_en": "• Friendly step-by-step BN/EN join guides & rule breakdowns for every event",
        "benefits_bn": "• প্রতিটি ইভেন্টের সহজ বাংলা/ইংরেজি জয়েন গাইড ও নিয়ম ব্যাখ্যা",
        "category_key": None,
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    # Tools (6 features — v2.1.0; NO AI Advisor)
    {
        "key": "tools_price",
        "name_en": "Tools: Price",
        "name_bn": "টুলস: দাম (Price)",
        "benefits_en": "• Instant Binance Alpha & Spot token prices with 24h range, volume & liquidity",
        "benefits_bn": "• তাৎক্ষণিক বাইন্যান্স আলফা ও স্পট টোকেনের দাম, ২৪ ঘণ্টা পরিসর ও ভলিউম",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "tools_chart",
        "name_en": "Tools: Chart",
        "name_bn": "টুলস: চার্ট (Chart)",
        "benefits_en": "• Live candlestick chart images (15m / 1h / 4h / 1d) in Dhaka time",
        "benefits_bn": "• ঢাকা সময়ে লাইভ ক্যান্ডেলস্টিক চার্ট (15m / 1h / 4h / 1d)",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "tools_hourly",
        "name_en": "Tools: Hourly Volume",
        "name_bn": "টুলস: ঘণ্টার Volume",
        "benefits_en": "• 24-hour bar breakdown with busiest hour & median multiple detection",
        "benefits_bn": "• শেষ ২৪ ঘণ্টার ঘণ্টা অনুযায়ী ভলিউম বার ও অস্বাভাবিক ভলিউম হিসাব",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "tools_search",
        "name_en": "Tools: Search",
        "name_bn": "টুলস: খুঁজুন (Search)",
        "benefits_en": "• Fast token lookup by symbol, name or contract address across chains",
        "benefits_bn": "• নাম, সিম্বল বা কন্ট্রাক্ট অ্যাড্রেস দিয়ে দ্রুত টোকেন খোঁজা",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "tools_info",
        "name_en": "Tools: Info",
        "name_bn": "টুলস: তথ্য (Info)",
        "benefits_en": "• Full contract address, chain, supply, holders, liquidity & explorer links",
        "benefits_bn": "• সম্পূর্ণ কন্ট্রাক্ট, চেইন, সাপ্লাই, হোল্ডার, লিকুইডিটি ও এক্সপ্লোরার লিংক",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    {
        "key": "tools_top_losers",
        "name_en": "Tools: Top/Losers",
        "name_bn": "টুলস: Top/Losers",
        "benefits_en": "• Top 5 Gainers & Top 5 Losers (24h) filtered for real trading volume",
        "benefits_bn": "• ২৪ ঘণ্টার শীর্ষ ৫ গেইনার ও শীর্ষ ৫ লুজার (বাস্তব ভলিউম ফিল্টারসহ)",
        "category_key": "tools",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "tool",
    },
    # Alerts (3 features — v2.1.0)
    {
        "key": "alerts_price",
        "name_en": "Alerts: Price Alert",
        "name_bn": "অ্যালার্ট: Price Alert",
        "benefits_en": "• Custom above/below price alerts with crossing detection & optional repeat",
        "benefits_bn": "• নিজের টার্গেট দামে উপরে/নিচে গেলে তাৎক্ষণিক Price Alert",
        "category_key": "alerts",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "notification",
    },
    {
        "key": "alerts_whale",
        "name_en": "Alerts: Whale Alert",
        "name_bn": "অ্যালার্ট: Whale Alert",
        "benefits_en": "• Custom big-trade (buy/sell) alerts in USDT with anti-spam summaries",
        "benefits_bn": "• নিজের নির্ধারিত USDT পরিমাণের বড় কেনা/বেচা হলে Whale Alert",
        "category_key": "alerts",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "notification",
    },
    {
        "key": "alerts_spike",
        "name_en": "Alerts: Spike Alert",
        "name_bn": "অ্যালার্ট: Spike Alert",
        "benefits_en": "• Custom sudden percent-move + volume-multiple alerts (15m / 1h)",
        "benefits_bn": "• হঠাৎ % পরিবর্তন ও ভলিউম বৃদ্ধি হলে তাৎক্ষণিক Spike Alert",
        "category_key": "alerts",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "notification",
    },
    # Details (5 features — v2.1.0)
    {
        "key": "details_airdrops",
        "name_en": "Details: Airdrops",
        "name_bn": "ডিটেইলস: Airdrop",
        "benefits_en": "• Verified Binance Alpha airdrop history with dates, amounts & official links",
        "benefits_bn": "• যাচাইকৃত বাইন্যান্স আলফা এয়ারড্রপ ইতিহাস, পরিমাণ ও অফিসিয়াল লিংক",
        "category_key": "details",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "browse",
    },
    {
        "key": "details_upcoming",
        "name_en": "Details: Upcoming",
        "name_bn": "ডিটেইলস: আসন্ন (Upcoming)",
        "benefits_en": "• Upcoming TGE, token sale & first-listing schedule in Dhaka time",
        "benefits_bn": "• আসন্ন TGE, টোকেন সেল ও ফার্স্ট লিস্টিং সময়সূচী (ঢাকা সময়)",
        "category_key": "details",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "browse",
    },
    {
        "key": "details_project",
        "name_en": "Details: Project",
        "name_bn": "ডিটেইলস: Project",
        "benefits_en": "• Verified project description, categories, supply basics & official links",
        "benefits_bn": "• যাচাইকৃত প্রজেক্ট বিবরণ, বিভাগ, সাপ্লাই ও অফিসিয়াল লিংক",
        "category_key": "details",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "browse",
    },
    {
        "key": "details_backers",
        "name_en": "Details: Backers",
        "name_bn": "ডিটেইলস: Backers",
        "benefits_en": "• Source-verified VC backers, funding rounds & lead investors",
        "benefits_bn": "• সূত্র-যাচাইকৃত ভিসি ব্যাকার, ফান্ডিং রাউন্ড ও লিড ইনভেস্টর তথ্য",
        "category_key": "details",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "browse",
    },
    {
        "key": "details_unlocks",
        "name_en": "Details: Unlocks",
        "name_bn": "ডিটেইলস: Unlock",
        "benefits_en": "• Source-verified token unlock dates, circulating % & optional 24h reminders",
        "benefits_bn": "• সূত্র-যাচাইকৃত টোকেন আনলক তারিখ, সাপ্লাই % ও ২৪ ঘণ্টা আগের রিমাইন্ডার",
        "category_key": "details",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "browse",
    },
    {
        "key": "bme_advisor",
        "name_en": "BME Advisor",
        "name_bn": "BME Advisor",
        "benefits_en": "• Personal event analyst, profit simulator, charts & instant bot actions",
        "benefits_bn": "• ব্যক্তিগত ইভেন্ট বিশ্লেষক, লাভের সিমুলেটর, চার্ট ও বট অ্যাকশন সহায়ক",
        "category_key": "bme_advisor",
        "subcategory_key": None,
        "event_type": None,
        "legacy_key": None,
        "kind": "advisor",
    },
)

DEFAULT_FREE_FEATURE_KEYS: frozenset[str] = frozenset({"bme_advisor"})

CONTROLLED_FEATURE_KEYS: tuple[str, ...] = tuple(f["key"] for f in CONTROLLED_FEATURES)
CONTROLLED_FEATURE_MAP: dict[str, dict[str, Any]] = {f["key"]: f for f in CONTROLLED_FEATURES}

SUBCATEGORY_KEY_TO_FEATURE: dict[str, str] = {
    str(f["subcategory_key"]): str(f["key"])
    for f in CONTROLLED_FEATURES
    if f.get("subcategory_key")
}
EVENT_TYPE_TO_FEATURE: dict[str, str] = {
    str(f["event_type"]): str(f["key"])
    for f in CONTROLLED_FEATURES
    if f.get("event_type")
}
CATEGORY_KEY_TO_FEATURES: dict[str, tuple[str, ...]] = {
    "binance_internal": ("spot_tournament",),
    "binance_web3": ("web3_defi", "web3_booster", "web3_pre_tge"),
    "binance_alpha": ("alpha_points", "alpha_trading"),
    "tools": (
        "tools_price",
        "tools_chart",
        "tools_hourly",
        "tools_search",
        "tools_info",
        "tools_top_losers",
    ),
    "alerts": ("alerts_price", "alerts_whale", "alerts_spike"),
    "details": (
        "details_airdrops",
        "details_upcoming",
        "details_project",
        "details_backers",
        "details_unlocks",
    ),
}

ALL_FEATURE_KEYS: tuple[str, ...] = (
    *CONTROLLED_FEATURE_KEYS,
    "binance_internal",
    "binance_web3",
    "binance_alpha",
    "notifications",
    "live_data",
    "equal_share_priority",
)


def is_feature_free_in_flags(flags: dict[str, bool], feature_key: str) -> bool:
    """Resolve granular + legacy parent/child feature flags deterministically."""
    fk = str(feature_key or "").strip()
    if not fk:
        return False
    if flags.get(fk, False):
        return True
    spec = CONTROLLED_FEATURE_MAP.get(fk)
    if spec is not None:
        legacy_k = spec.get("legacy_key")
        if legacy_k and flags.get(str(legacy_k), False):
            return True
        return False
    if fk in CATEGORY_KEY_TO_FEATURES:
        return any(flags.get(child, False) for child in CATEGORY_KEY_TO_FEATURES[fk])
    if fk == "notifications":
        return bool(
            flags.get("leaderboard_notifications", False)
            or flags.get("new_event_notifications", False)
        )
    if fk == "live_data":
        return bool(flags.get("spot_tournament", False) or flags.get("binance_internal", False))
    return False


def render_feature_toggle_broadcast(
    feature_key: str,
    is_free: bool,
    lang: str,
    *,
    webapp_url: str = "",
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Render locked BN/EN broadcast template for feature Free/Premium lock & unlock."""
    spec = CONTROLLED_FEATURE_MAP.get(feature_key)
    if spec is None:
        raise ValueError(f"unknown_feature:{feature_key}")
    norm = normalize_lang(lang)
    feat_name = spec["name_bn"] if norm == "bn" else spec["name_en"]
    benefits = spec["benefits_bn"] if norm == "bn" else spec["benefits_en"]
    if not is_free:
        # Locked template: 🔒 Feature এখন Premium + benefits + Premium button
        if norm == "bn":
            text = (
                f"🔒 <b>{escape(feat_name)} এখন Premium</b>\n\n"
                f"{escape(benefits)}\n\n"
                f"✨ সব প্রিমিয়াম সুবিধা আনলক করতে নিচের বাটনে ট্যাপ করুন।"
            )
            btn_lbl = "⚡ প্রিমিয়াম আনলক করুন"
        else:
            text = (
                f"🔒 <b>{escape(feat_name)} is now Premium</b>\n\n"
                f"{escape(benefits)}\n\n"
                f"✨ Tap below to unlock full BME Premium access."
            )
            btn_lbl = "⚡ Unlock BME Premium"
        return text, build_webapp_inline_markup(btn_lbl, webapp_url)
    # Unlocked template: 🔓 Feature এখন Free + use now
    if norm == "bn":
        text = (
            f"🔓 <b>{escape(feat_name)} এখন Free</b>\n\n"
            f"{escape(benefits)}\n\n"
            f"🚀 এখনই ব্যবহার করুন! /menu চাপুন।"
        )
    else:
        text = (
            f"🔓 <b>{escape(feat_name)} is now Free</b>\n\n"
            f"{escape(benefits)}\n\n"
            f"🚀 Use it now! Tap /menu to get started."
        )
    return text, None


LOCK_MARKER = "🔒"


def mark_locked_label(label: str, is_locked: bool) -> str:
    """Append 🔒 marker beside a ReplyKeyboard button label when locked (free stays normal)."""
    clean = str(label or "")
    if not is_locked:
        return clean
    if LOCK_MARKER in clean:
        return clean
    return f"{clean} {LOCK_MARKER}"


_CATEGORY_DISPLAY_META: dict[str, tuple[str, str, str, str]] = {
    "binance_internal": (
        "Binance Internal",
        "বাইন্যান্স ইন্টারনাল",
        "• Spot Trading Tournaments, full rank tables & proportional pool breakdown",
        "• স্পট ট্রেডিং টুর্নামেন্ট, সম্পূর্ণ র‍্যাংক টেবিল ও রিওয়ার্ড হিসাব",
    ),
    "binance_web3": (
        "Binance Web3",
        "বাইন্যান্স Web3",
        "• Web3 DeFi vaults, Booster campaigns & Pre-TGE events",
        "• Web3 DeFi ভল্ট, বুস্টার ক্যাম্পেইন ও Pre-TGE ইভেন্ট",
    ),
    "binance_alpha": (
        "Binance Alpha",
        "বাইন্যান্স আলফা",
        "• Alpha Points drops, live thresholds & Alpha Trading competitions",
        "• আলফা পয়েন্টস ড্রপ, লাইভ থ্রেশহোল্ড ও আলফা ট্রেডিং কম্পিটিশন",
    ),
    "notifications": (
        "Live Notifications",
        "লাইভ নোটিফিকেশন",
        "• Instant new event & Spot leaderboard alerts directly in Telegram",
        "• নতুন ইভেন্ট ও স্পট লিডারবোর্ড আপডেটের তাৎক্ষণিক অ্যালার্ট",
    ),
    "live_data": (
        "Live Leaderboard",
        "লাইভ লিডারবোর্ড",
        "• Live Spot Tournament Top-10 leaderboard & pool volume updates",
        "• লাইভ স্পট টুর্নামেন্ট টপ-১০ লিডারবোর্ড ও পুল আপডেট",
    ),
}


def render_locked_feature_prompt(
    feature_key: str | None,
    lang: str,
    *,
    webapp_url: str = "",
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Render BN/EN Premium prompt + inline WebApp button when a non-premium user taps a locked button."""
    norm = normalize_lang(lang)
    fk = str(feature_key or "").strip()
    spec = CONTROLLED_FEATURE_MAP.get(fk)
    if spec is not None:
        fname = spec["name_bn"] if norm == "bn" else spec["name_en"]
        benefits = spec["benefits_bn"] if norm == "bn" else spec["benefits_en"]
    elif fk in _CATEGORY_DISPLAY_META:
        en_n, bn_n, en_b, bn_b = _CATEGORY_DISPLAY_META[fk]
        fname = bn_n if norm == "bn" else en_n
        benefits = bn_b if norm == "bn" else en_b
    else:
        fname = "BME প্রিমিয়াম" if norm == "bn" else "BME Premium"
        benefits = (
            "• সব বাইন্যান্স ইভেন্ট, লাইভ লিডারবোর্ড, ক্যালকুলেটর ও তাৎক্ষণিক অ্যালার্ট"
            if norm == "bn"
            else "• All Binance events, live leaderboards, calculators & instant alerts"
        )

    if norm == "bn":
        text = (
            f"🔒 <b>প্রিমিয়াম ফিচার লক করা — {escape(fname)}</b>\n\n"
            f"{escape(benefits)}\n\n"
            f"👑 এই ফিচারটি আনলক করতে <b>BME Premium</b> চালু করুন — নিচের বাটনে ট্যাপ করুন।"
        )
        btn_lbl = "⚡ প্রিমিয়াম আনলক করুন"
    else:
        text = (
            f"🔒 <b>Premium Feature Locked — {escape(fname)}</b>\n\n"
            f"{escape(benefits)}\n\n"
            f"👑 Upgrade to <b>BME Premium</b> to unlock instant access — tap below."
        )
        btn_lbl = "⚡ Unlock BME Premium"
    return text, build_webapp_inline_markup(btn_lbl, webapp_url)


def normalize_evm_address(raw: str) -> str | None:
    s = (raw or "").strip()
    if not ETH_ADDR_RE.match(s):
        return None
    return s.lower()


def normalize_tx_hash(raw: str) -> str | None:
    s = (raw or "").strip()
    if not TX_HASH_RE.match(s):
        return None
    return s.lower()


def normalize_support_usernames(raw: Any) -> list[str]:
    """Normalize one or many Telegram @usernames into clean lowercase-deduped list."""
    items: list[str] = []
    if isinstance(raw, str):
        parts = re.split(r"[\s,;]+", raw.strip())
    elif isinstance(raw, list):
        parts = [str(x).strip() for x in raw]
    else:
        parts = []
    seen: set[str] = set()
    for p in parts:
        cleaned = p.lstrip("@").strip()
        if not cleaned:
            continue
        if not USERNAME_RE.match(cleaned):
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            items.append(cleaned)
    return items


def normalize_custom_plans(raw: Any) -> list[dict[str, Any]]:
    """Normalize unlimited owner/admin-created custom plans from settings JSON."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not pid or not name or pid in seen_ids:
            continue
        try:
            months = int(item.get("months") or 0)
            price = Decimal(str(item.get("price_usdt") or "").strip())
        except (InvalidOperation, TypeError, ValueError):
            continue
        if months < 1 or months > 120 or price <= 0 or price > Decimal("100000"):
            continue
        days = int(item.get("days") or (365 if months == 12 else months * DAYS_PER_MONTH))
        seen_ids.add(pid)
        out.append(
            {
                "id": pid,
                "name": name[:60],
                "months": months,
                "days": max(1, days),
                "price_usdt": f"{price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
                "is_custom": True,
            }
        )
    return out


def format_usdt_decimal(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return str(int(q))
    return format(q.normalize(), "f")


def format_usdt_precise(val: Decimal) -> str:
    """Format exact USDT amount up to 6 decimals without losing sub-cent differences like 0.021."""
    q = val.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return str(int(q))
    return format(q.normalize(), "f")


def compute_days_left(sub: dict[str, Any] | None, *, now_utc: datetime | None = None) -> int | None:
    """Return integer remaining days (ceil), None if unlimited, or 0 if expired/inactive."""
    if not sub or sub.get("status") != "active":
        return 0
    if sub.get("unlimited"):
        return None
    exp = sub.get("expires_at")
    if not isinstance(exp, datetime):
        return 0
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    exp_utc = ensure_utc(exp)
    delta_s = (exp_utc - now_dt).total_seconds()
    if delta_s <= 0:
        return 0
    return max(1, int(math.ceil(delta_s / 86400.0)))


def versioned_webapp_url(webapp_url: str, *, version: str = BOT_VERSION) -> str:
    """Append ?v=<BOT_VERSION> to the Telegram Web App launch URL for cache busting on deploy."""
    url = (webapp_url or "").strip()
    if not url:
        return ""
    ver = str(version or "").strip()
    if not ver:
        return url
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "v"]
    q.append(("v", ver))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def build_webapp_inline_markup(label: str, webapp_url: str) -> InlineKeyboardMarkup | None:
    """Sole approved inline button: opens the BME Telegram Web App cleanly."""
    url = (webapp_url or "").strip()
    if not url:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text=label, web_app=WebAppInfo(url=url))]]
    )


def render_subscription_cancel_notification_message(
    *,
    was_unlimited: bool,
    language: str,
    reason: str | None = None,
    released_channels: list[str] | None = None,
) -> str:
    """Render transactional BN/EN DM sent when an owner/admin cancels a user's membership."""
    lang = normalize_lang(language)
    clean_reason = (reason or "").strip()
    ch_handles = [
        f"@{str(c).strip().lstrip('@')}"
        for c in (released_channels or [])
        if str(c or "").strip()
    ]
    ch_str = ", ".join(ch_handles)
    if lang == "bn":
        header = (
            "⚠️ <b>আনলিমিটেড প্রিমিয়াম মেম্বারশিপ বাতিল করা হয়েছে</b>"
            if was_unlimited
            else "⚠️ <b>প্রিমিয়াম মেম্বারশিপ বাতিল করা হয়েছে</b>"
        )
        intro = (
            "অ্যাডমিনের মাধ্যমে আপনার <b>Binance Master Event (BME)</b> আনলিমিটেড প্রিমিয়াম অ্যাক্সেস বাতিল করা হয়েছে।"
            if was_unlimited
            else "অ্যাডমিনের মাধ্যমে আপনার <b>Binance Master Event (BME)</b> প্রিমিয়াম সাবস্ক্রিপশন বাতিল করা হয়েছে।"
        )
        lines = [header, "", intro]
        if clean_reason:
            lines.append(f"📝 কারণ: {escape(clean_reason)}")
        if ch_str:
            lines.append(
                f"🔓 রিলিজ হওয়া চ্যানেল: <b>{escape(ch_str)}</b> — যোগ্য হলে পরবর্তীতে আবার আবেদন করতে পারবেন।"
            )
        lines.append("")
        lines.append(
            "প্রিমিয়াম ফিচার ও লাইভ নোটিফিকেশন এখন বন্ধ করা হয়েছে। যেকোনো সময় Web App থেকে সাবস্ক্রাইব বা পুনরায় আবেদন করতে পারবেন।"
        )
        return "\n".join(lines)

    header = (
        "⚠️ <b>Unlimited Premium Membership Cancelled</b>"
        if was_unlimited
        else "⚠️ <b>Premium Membership Cancelled</b>"
    )
    intro = (
        "Your <b>Binance Master Event (BME)</b> Unlimited Premium access has been cancelled by an administrator."
        if was_unlimited
        else "Your <b>Binance Master Event (BME)</b> Premium subscription has been cancelled by an administrator."
    )
    lines = [header, "", intro]
    if clean_reason:
        lines.append(f"📝 Reason: {escape(clean_reason)}")
    if ch_str:
        lines.append(
            f"🔓 Released channel: <b>{escape(ch_str)}</b> — you may apply again later if eligible."
        )
    lines.append("")
    lines.append(
        "Premium features and live notifications are now paused. You can subscribe anytime or re-apply in the Web App."
    )
    return "\n".join(lines)


@dataclass
class PaymentVerifyOutcome:
    ok: bool
    code: str
    message_en: str
    message_bn: str
    required_amount: Decimal | None = None
    received_amount: Decimal | None = None
    short_by: Decimal | None = None
    overpaid_by: Decimal | None = None
    days_granted: int = 0
    expires_at: datetime | None = None
    tx_hash: str | None = None
    payment: dict[str, Any] | None = None
    subscription: dict[str, Any] | None = None


class SubscriptionService:
    """Manages BME subscriptions, owner feature flags, early-renewal math, channel admins & reminders."""

    def __init__(
        self,
        db: Any,
        *,
        premium_enabled: bool = False,
        webapp_url: str = "",
        bot: Any | None = None,
        owner_telegram_id: int | None = None,
        cache: Any | None = None,
        cache_ttl_seconds: float = CACHE_TTL_SECONDS,
        broadcast_rate_per_second: int = 25,
    ) -> None:
        self.db = db
        self.premium_enabled = bool(premium_enabled)
        self.webapp_url = (webapp_url or "").strip()
        self.bot = bot
        self.owner_telegram_id = int(owner_telegram_id) if owner_telegram_id else None
        self.cache = cache
        self._cache_ttl = max(1.0, float(cache_ttl_seconds))
        self._broadcast_rate_per_second = max(1, min(int(broadcast_rate_per_second), 28))
        self._sub_cache: OrderedDict[int, tuple[float, dict[str, Any] | None]] = OrderedDict()
        self._flags_cache: tuple[float, dict[str, bool]] | None = None
        self._settings_cache: tuple[float, dict[str, Any]] | None = None
        self._cache_epoch: int = 1
        self._in_flight_feature_toggles: set[tuple[str, bool]] = set()
        self._recent_feature_dedupes: set[str] = set()
        self._gift_rate_window: dict[int, deque[float]] = {}
        self._gift_request_cache: dict[str, dict[str, Any]] = {}
        self._gift_recent_fallback: dict[tuple[int, int, int], tuple[float, dict[str, Any]]] = {}
        self._channel_submit_rate_window: dict[int, deque[float]] = {}
        self._channel_submit_lock = asyncio.Lock()

    @property
    def cache_epoch(self) -> int:
        return self._cache_epoch

    def bump_cache_epoch(self) -> int:
        self._cache_epoch += 1
        return self._cache_epoch

    def invalidate_user(self, user_id: int) -> None:
        self._sub_cache.pop(int(user_id), None)

    def invalidate_flags(self) -> None:
        self._flags_cache = None
        self._cache_epoch += 1
        if self.cache is not None and hasattr(self.cache, "invalidate_menus"):
            self.cache.invalidate_menus()

    def invalidate_settings(self) -> None:
        self._settings_cache = None
        self._cache_epoch += 1
        if self.cache is not None and hasattr(self.cache, "invalidate_menus"):
            self.cache.invalidate_menus()

    def invalidate_all(self) -> None:
        self._sub_cache.clear()
        self._flags_cache = None
        self._settings_cache = None
        self._cache_epoch += 1
        if self.cache is not None and hasattr(self.cache, "invalidate_menus"):
            self.cache.invalidate_menus()

    async def get_settings(self, *, bypass_cache: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not bypass_cache and self._settings_cache is not None:
            ts, data = self._settings_cache
            if now - ts < self._cache_ttl:
                return dict(data)
        raw = await self.db.get_all_premium_settings() if hasattr(self.db, "get_all_premium_settings") else {}
        fee_raw = raw.get("monthly_fee_usdt", "")
        fee_dec: Decimal | None = None
        if str(fee_raw or "").strip():
            try:
                parsed_fee = Decimal(str(fee_raw).strip())
                if parsed_fee > 0:
                    fee_dec = parsed_fee
            except (InvalidOperation, TypeError, ValueError):
                fee_dec = None
        out = {
            "monthly_fee_usdt": format_usdt_decimal(fee_dec) if fee_dec is not None else "",
            "monthly_fee_decimal": fee_dec,
            "payment_wallet": str(raw.get("payment_wallet") or "").strip(),
            "support_usernames": normalize_support_usernames(raw.get("support_usernames") or []),
            "min_months": int(raw.get("min_months") or MIN_SUB_MONTHS),
            "max_months": int(raw.get("max_months") or MAX_SUB_MONTHS),
            "min_channel_subs": int(raw.get("min_channel_subs") or MIN_CHANNEL_ADMIN_SUBS),
            "custom_plans": normalize_custom_plans(raw.get("custom_plans") or []),
            "free_for_everyone": bool(raw.get("free_for_everyone", False)),
            "channel_admins_free_enabled": bool(raw.get("channel_admins_free_enabled", True)),
            "free_trial_enabled": bool(raw.get("free_trial_enabled", False)),
            "kill_tools": bool(raw.get("kill_tools", False)),
            "kill_alerts": bool(raw.get("kill_alerts", False)),
            "kill_details": bool(raw.get("kill_details", False)),
        }
        self._settings_cache = (now, out)
        return dict(out)

    async def get_feature_flags(self, *, bypass_cache: bool = False) -> dict[str, bool]:
        now = time.monotonic()
        if not bypass_cache and self._flags_cache is not None:
            ts, data = self._flags_cache
            if now - ts < self._cache_ttl:
                return dict(data)
        raw = await self.db.get_all_feature_flags() if hasattr(self.db, "get_all_feature_flags") else {}
        merged = {k: bool(raw.get(k, k in DEFAULT_FREE_FEATURE_KEYS)) for k in ALL_FEATURE_KEYS}
        self._flags_cache = (now, merged)
        return dict(merged)

    async def get_subscription(
        self, user_id: int, *, bypass_cache: bool = False
    ) -> dict[str, Any] | None:
        uid = int(user_id)
        now = time.monotonic()
        eff_sub_ttl = min(self._cache_ttl, SUB_AUTH_CACHE_TTL_SECONDS)
        if not bypass_cache and uid in self._sub_cache:
            ts, cached = self._sub_cache[uid]
            if now - ts < eff_sub_ttl:
                self._sub_cache.move_to_end(uid)
                return dict(cached) if cached is not None else None
        row = await self.db.get_subscription(uid) if hasattr(self.db, "get_subscription") else None
        self._sub_cache[uid] = (now, dict(row) if row is not None else None)
        self._sub_cache.move_to_end(uid)
        while len(self._sub_cache) > MAX_SUB_CACHE_ENTRIES:
            self._sub_cache.popitem(last=False)
        return dict(row) if row is not None else None

    async def is_user_premium(
        self, user_id: int, *, now_utc: datetime | None = None, bypass_cache: bool = False
    ) -> bool:
        sub = await self.get_subscription(user_id, bypass_cache=bypass_cache)
        if not sub or sub.get("status") != "active":
            return False
        if sub.get("unlimited"):
            return True
        exp = sub.get("expires_at")
        if not isinstance(exp, datetime):
            return False
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        return ensure_utc(exp) > now_dt

    async def has_feature_access(
        self,
        user_id: int,
        feature_key: str,
        *,
        role: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Strict server-side access check for every premium action & notification."""
        if not self.premium_enabled:
            return True
        if role in ("owner", "admin"):
            return True
        if self.owner_telegram_id and int(user_id) == self.owner_telegram_id:
            return True
        if role is None and hasattr(self.db, "get_admin"):
            try:
                adm = await self.db.get_admin(int(user_id))
                if isinstance(adm, dict) and adm.get("role") in ("owner", "admin"):
                    return True
            except Exception:  # noqa: BLE001
                pass
        if await self.is_user_premium(user_id, now_utc=now_utc):
            return True
        cfg = await self.get_settings()
        if cfg.get("free_for_everyone"):
            return True
        flags = await self.get_feature_flags()
        return is_feature_free_in_flags(flags, feature_key)

    async def is_section_killed(self, section: str, *, bypass_cache: bool = False) -> bool:
        """Return True if the owner disabled Tools, Alerts, or Details via section kill switch."""
        sec = str(section or "").strip().lower()
        if sec not in ("tools", "alerts", "details"):
            return False
        cfg = await self.get_settings(bypass_cache=bypass_cache)
        return bool(cfg.get(f"kill_{sec}", False))

    async def set_section_killed(
        self,
        section: str,
        killed: bool,
        *,
        actor_id: int,
        actor_role: str,
    ) -> bool:
        """Owner-only maintenance kill switch for Tools, Alerts, or Details."""
        if actor_role != "owner":
            raise PermissionError("owner_only_setting")
        sec = str(section or "").strip().lower()
        if sec not in ("tools", "alerts", "details"):
            raise ValueError("unknown_section")
        key = f"kill_{sec}"
        await self.db.set_premium_setting(key, bool(killed), updated_by=int(actor_id))
        self.invalidate_settings()
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "section_kill_switch",
                None,
                {"section": sec, "killed": bool(killed)},
            )
        return bool(killed)

    async def has_any_free_browse_feature(
        self,
        *,
        bypass_cache: bool = False,
    ) -> bool:
        """True if free_for_everyone or at least one user-facing bot menu feature is currently Free."""
        cfg = await self.get_settings(bypass_cache=bypass_cache)
        if cfg.get("free_for_everyone"):
            return True
        flags = await self.get_feature_flags(bypass_cache=bypass_cache)
        menu_keys = (
            "spot_tournament",
            "web3_defi",
            "web3_booster",
            "web3_pre_tge",
            "alpha_points",
            "alpha_trading",
            "calculators",
            "leaderboard_notifications",
            "new_event_notifications",
            "binance_internal",
            "binance_web3",
            "binance_alpha",
            "notifications",
        )
        return any(is_feature_free_in_flags(flags, k) for k in menu_keys)

    async def has_notification_access(
        self,
        user_id: int,
        category_key: str,
        *,
        role: str | None = None,
        now_utc: datetime | None = None,
        kind: str | None = None,
        event_type: str | None = None,
    ) -> bool:
        """Strict server-side notification gate across both notification type and event feature."""
        if not self.premium_enabled:
            return True
        if role in ("owner", "admin"):
            return True
        if self.owner_telegram_id and int(user_id) == self.owner_telegram_id:
            return True
        if await self.is_user_premium(user_id, now_utc=now_utc):
            return True
        cfg = await self.get_settings()
        if cfg.get("free_for_everyone"):
            return True
        flags = await self.get_feature_flags()

        # 1. Check notification-channel feature gate (Leaderboard vs New Event vs legacy 'notifications')
        norm_kind = str(kind or "").strip().lower()
        if norm_kind in ("leaderboard", "final_leaderboard"):
            kind_ok = is_feature_free_in_flags(flags, "leaderboard_notifications")
        elif norm_kind:
            kind_ok = is_feature_free_in_flags(flags, "new_event_notifications")
        else:
            kind_ok = is_feature_free_in_flags(flags, "notifications")
        if not kind_ok:
            return False

        # 2. Check specific event-type feature gate (falls back to category_key when event_type omitted)
        norm_et = str(event_type or "").strip().lower()
        if norm_et and norm_et in EVENT_TYPE_TO_FEATURE:
            return is_feature_free_in_flags(flags, EVENT_TYPE_TO_FEATURE[norm_et])
        if category_key in ALL_FEATURE_KEYS:
            return is_feature_free_in_flags(flags, category_key)
        return True

    async def count_affected_users_for_feature_toggle(
        self, *, now_utc: datetime | None = None
    ) -> int:
        """Return exact count of active non-premium public users affected by a feature Free/Premium toggle."""
        if hasattr(self.db, "count_non_premium_affected_users"):
            return int(await self.db.count_non_premium_affected_users(now_utc=now_utc))
        if hasattr(self.db, "list_non_premium_broadcast_targets"):
            rows = await self.db.list_non_premium_broadcast_targets(now_utc=now_utc)
            return sum(1 for r in rows if not r.get("is_blocked", False))
        return 0

    async def get_controlled_features_status(
        self,
        *,
        bypass_cache: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return all 10 controlled features with live Free/Premium status and exact affected user count."""
        flags = await self.get_feature_flags(bypass_cache=bypass_cache)
        cfg = await self.get_settings(bypass_cache=bypass_cache)
        free_all = bool(cfg.get("free_for_everyone", False))
        affected = await self.count_affected_users_for_feature_toggle(now_utc=now_utc)
        out: list[dict[str, Any]] = []
        for spec in CONTROLLED_FEATURES:
            key = str(spec["key"])
            eff_free = bool(free_all or is_feature_free_in_flags(flags, key))
            raw_free = bool(flags.get(key, False))
            out.append(
                {
                    "key": key,
                    "name_en": spec["name_en"],
                    "name_bn": spec["name_bn"],
                    "benefits_en": spec["benefits_en"],
                    "benefits_bn": spec["benefits_bn"],
                    "kind": spec["kind"],
                    "is_free": raw_free,
                    "effective_free": eff_free,
                    "status": "free" if raw_free else "premium",
                    "affected_users": affected,
                }
            )
        return out

    async def get_checkout_premium_features(
        self,
        *,
        bypass_cache: bool = False,
    ) -> list[dict[str, Any]]:
        """Return server-driven list of ONLY currently Premium features for Plans & Checkout.

        Free features are strictly excluded. Immediately reflects admin Free <-> Premium toggles.
        """
        cfg = await self.get_settings(bypass_cache=bypass_cache)
        if cfg.get("free_for_everyone", False):
            return []
        flags = await self.get_feature_flags(bypass_cache=bypass_cache)
        out: list[dict[str, Any]] = []
        for spec in CONTROLLED_FEATURES:
            key = str(spec["key"])
            if is_feature_free_in_flags(flags, key):
                continue
            out.append(
                {
                    "key": key,
                    "name_en": spec["name_en"],
                    "name_bn": spec["name_bn"],
                    "benefits_en": spec["benefits_en"],
                    "benefits_bn": spec["benefits_bn"],
                    "kind": spec["kind"],
                    "status": "premium",
                }
            )
        return out

    async def _send_feature_notice_one(
        self,
        user_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None,
        counters: dict[str, int],
        *,
        cache: Any | None = None,
    ) -> str:
        """Deliver one protected feature toggle notice with 429 retry-once and 403 block handling."""
        if self.bot is None:
            return "skipped"
        try:
            sent_msg = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent_msg)
            return "sent"
        except RetryAfter as exc:
            counters["retried_429"] += 1
            raw_delay = getattr(exc, "retry_after", 0.5)
            delay = (
                raw_delay.total_seconds()
                if isinstance(raw_delay, timedelta)
                else float(raw_delay)
            )
            await asyncio.sleep(min(max(0.01, delay), 30.0))
            try:
                sent_msg = await self.bot.send_message(
                    chat_id=int(user_id),
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(int(user_id), sent_msg)
                return "sent"
            except Forbidden:
                counters["blocked_403"] += 1
                if hasattr(self.db, "mark_user_blocked"):
                    await self.db.mark_user_blocked(int(user_id))
                eff_cache = cache or self.cache
                if eff_cache is not None and hasattr(eff_cache, "invalidate_user"):
                    eff_cache.invalidate_user(int(user_id))
                return "blocked"
            except (TelegramError, Exception) as retry_err:  # noqa: BLE001
                logger.warning("Feature toggle retry failed for user_id=%s: %s", user_id, retry_err)
                return "failed"
        except Forbidden:
            counters["blocked_403"] += 1
            if hasattr(self.db, "mark_user_blocked"):
                await self.db.mark_user_blocked(int(user_id))
            eff_cache = cache or self.cache
            if eff_cache is not None and hasattr(eff_cache, "invalidate_user"):
                eff_cache.invalidate_user(int(user_id))
            return "blocked"
        except (TelegramError, Exception) as exc:  # noqa: BLE001
            logger.warning("Feature toggle send failed for user_id=%s: %s", user_id, exc)
            return "failed"

    async def toggle_feature_access(
        self,
        feature_key: str,
        is_free: bool,
        *,
        actor_id: int,
        actor_role: str,
        confirmed: bool = False,
        cache: Any | None = None,
        dedupe_key: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Toggle one of the 10 controlled features Free <-> Premium with confirmation,
        audit log, instant cache invalidation, and rate-limited BN/EN protected broadcast.
        """
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        fk = str(feature_key or "").strip()
        if fk not in CONTROLLED_FEATURE_MAP:
            raise ValueError("unknown_feature")
        if not confirmed:
            raise ValueError("confirmation_required")

        target_free = bool(is_free)
        eff_cache = cache or self.cache
        flags_before = await self.get_feature_flags(bypass_cache=True)
        prev_free = bool(flags_before.get(fk, False))
        affected_count = await self.count_affected_users_for_feature_toggle(now_utc=now_utc)

        # Dedupe: no-op state or duplicate explicit dedupe_key or concurrent in-flight toggle
        norm_dedupe = str(dedupe_key or "").strip()
        if norm_dedupe and norm_dedupe in self._recent_feature_dedupes:
            return {
                "ok": True,
                "changed": False,
                "deduped": True,
                "feature": fk,
                "previous_is_free": prev_free,
                "is_free": prev_free,
                "affected_users": affected_count,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "blocked_403": 0,
                "retried_429": 0,
                "feature_flags": flags_before,
            }
        flight_key = (fk, target_free)
        if prev_free == target_free or flight_key in self._in_flight_feature_toggles:
            return {
                "ok": True,
                "changed": False,
                "deduped": True,
                "feature": fk,
                "previous_is_free": prev_free,
                "is_free": prev_free,
                "affected_users": affected_count,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "blocked_403": 0,
                "retried_429": 0,
                "feature_flags": flags_before,
            }

        self._in_flight_feature_toggles.add(flight_key)
        try:
            # 1. Persist flag change
            await self.db.set_feature_flag(fk, target_free, updated_by=int(actor_id))

            # 2. Instant cache invalidation (SubscriptionService + BotCache)
            self.invalidate_flags()
            if eff_cache is not None and hasattr(eff_cache, "invalidate_all"):
                eff_cache.invalidate_all()

            # 3. Audit log (always recorded on every toggle)
            if hasattr(self.db, "log_audit"):
                await self.db.log_audit(
                    int(actor_id),
                    "feature_access_toggle",
                    None,
                    {
                        "feature": fk,
                        "previous_is_free": prev_free,
                        "is_free": target_free,
                        "status": "free" if target_free else "premium",
                        "affected_users": affected_count,
                        "actor_role": actor_role,
                    },
                )

            # 4. Rate-limited, deduped, protected BN/EN broadcast to non-premium users
            sent = 0
            failed = 0
            skipped = 0
            counters = {"blocked_403": 0, "retried_429": 0}
            log_key = norm_dedupe or f"feature_toggle:{fk}:{'free' if target_free else 'premium'}:{int(time.time())}"
            claim_id: int | None = None
            if norm_dedupe and hasattr(self.db, "claim_notification"):
                claim = await self.db.claim_notification(None, "feature_toggle", norm_dedupe)
                if not claim.get("claimed"):
                    self._recent_feature_dedupes.add(norm_dedupe)
                    updated_flags = await self.get_feature_flags(bypass_cache=True)
                    return {
                        "ok": True,
                        "changed": True,
                        "deduped": True,
                        "feature": fk,
                        "previous_is_free": prev_free,
                        "is_free": target_free,
                        "affected_users": affected_count,
                        "sent": 0,
                        "failed": 0,
                        "skipped": 0,
                        "blocked_403": 0,
                        "retried_429": 0,
                        "feature_flags": updated_flags,
                    }
                claim_id = claim.get("claim_id")

            targets = (
                await self.db.list_non_premium_broadcast_targets(now_utc=now_utc)
                if hasattr(self.db, "list_non_premium_broadcast_targets")
                else []
            )
            deliverable: list[dict[str, Any]] = []
            for row in targets:
                if row.get("is_blocked", False) or not row.get("notifications_on", True):
                    skipped += 1
                else:
                    deliverable.append(row)

            rendered_by_lang: dict[str, tuple[str, InlineKeyboardMarkup | None]] = {}
            for lang_code in ("bn", "en"):
                rendered_by_lang[lang_code] = render_feature_toggle_broadcast(
                    fk, target_free, lang_code, webapp_url=self.webapp_url
                )

            if deliverable and self.bot is not None:
                batch_size = self._broadcast_rate_per_second
                sem = asyncio.Semaphore(batch_size)
                has_user_claim = hasattr(self.db, "claim_user_notification_delivery")

                async def _send_wrapped(u_row: dict[str, Any]) -> str:
                    uid = int(u_row["id"])
                    if has_user_claim and not await self.db.claim_user_notification_delivery(
                        claim_id=claim_id,
                        event_id=None,
                        kind="feature_toggle",
                        dedupe_key=log_key,
                        user_id=uid,
                    ):
                        return "skipped"
                    u_lang = normalize_lang(u_row.get("language") or "en")
                    txt, markup = rendered_by_lang[u_lang]
                    async with sem:
                        res = await self._send_feature_notice_one(
                            uid, txt, markup, counters, cache=eff_cache
                        )
                    if has_user_claim and hasattr(self.db, "mark_user_notification_delivery"):
                        await self.db.mark_user_notification_delivery(
                            event_id=None,
                            kind="feature_toggle",
                            dedupe_key=log_key,
                            user_id=uid,
                            status=("sent" if res == "sent" else ("blocked" if res == "blocked" else "failed")),
                        )
                    return res

                for start_i in range(0, len(deliverable), batch_size):
                    batch = deliverable[start_i : start_i + batch_size]
                    t0 = asyncio.get_running_loop().time()
                    results = await asyncio.gather(*(_send_wrapped(u) for u in batch))
                    for res in results:
                        if res == "sent":
                            sent += 1
                        elif res in ("blocked", "skipped"):
                            skipped += 1
                        else:
                            failed += 1
                    if start_i + batch_size < len(deliverable):
                        elapsed = asyncio.get_running_loop().time() - t0
                        if elapsed < 1.0:
                            await asyncio.sleep(1.0 - elapsed)
            elif deliverable and self.bot is None:
                skipped += len(deliverable)

            if norm_dedupe:
                self._recent_feature_dedupes.add(norm_dedupe)
                if len(self._recent_feature_dedupes) > 500:
                    self._recent_feature_dedupes.clear()

            if claim_id is not None and hasattr(self.db, "update_notification_claim"):
                try:
                    await self.db.update_notification_claim(
                        claim_id,
                        status=("sent" if (sent > 0 or failed == 0) else "failed"),
                        sent_count=sent,
                        failed_count=failed,
                    )
                except Exception as log_exc:  # noqa: BLE001
                    logger.debug("feature_toggle claim update skipped: %s", log_exc)
            elif hasattr(self.db, "log_notification"):
                try:
                    await self.db.log_notification(None, "feature_toggle", log_key, sent, failed)
                except Exception as log_exc:  # noqa: BLE001
                    logger.debug("feature_toggle notifications_log skipped: %s", log_exc)

            updated_flags = await self.get_feature_flags(bypass_cache=True)
            return {
                "ok": True,
                "changed": True,
                "deduped": False,
                "feature": fk,
                "previous_is_free": prev_free,
                "is_free": target_free,
                "status": "free" if target_free else "premium",
                "affected_users": affected_count,
                "sent": sent,
                "failed": failed,
                "skipped": skipped,
                "blocked_403": counters["blocked_403"],
                "retried_429": counters["retried_429"],
                "feature_flags": updated_flags,
            }
        finally:
            self._in_flight_feature_toggles.discard(flight_key)

    async def quote_subscription(
        self,
        *,
        months: int | None = None,
        days: int | None = None,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute exact required USDT amount (custom plan or fee x duration, zero hidden charges)."""
        cfg = await self.get_settings()
        if plan_id:
            clean_pid = str(plan_id).strip()
            for cp in cfg.get("custom_plans") or []:
                if cp["id"] == clean_pid:
                    req = Decimal(cp["price_usdt"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    return {
                        "plan": cp["name"],
                        "plan_id": cp["id"],
                        "months": int(cp["months"]),
                        "days": int(cp["days"]),
                        "monthly_fee_usdt": cfg["monthly_fee_usdt"] or format_usdt_decimal(req),
                        "required_amount_usdt": format_usdt_decimal(req),
                        "required_amount_decimal": req,
                    }

        monthly_fee: Decimal | None = cfg["monthly_fee_decimal"]
        if monthly_fee is None:
            raise ValueError("fee_not_configured")

        if days is not None:
            d = int(days)
            if d < MIN_SUB_DAYS or d > MAX_SUB_DAYS:
                raise ValueError(f"Duration must be between {MIN_SUB_DAYS} and {MAX_SUB_DAYS} days.")
            eff_days = d
            eff_months = max(1, int(round(d / DAYS_PER_MONTH)))
            if d == 365:
                req = (monthly_fee * Decimal("12")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                plan = "yearly"
            elif d % DAYS_PER_MONTH == 0:
                m_exact = d // DAYS_PER_MONTH
                req = (monthly_fee * Decimal(m_exact)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                plan = {1: "monthly", 3: "quarterly", 6: "biannual", 12: "yearly"}.get(m_exact, "custom")
            else:
                req = ((monthly_fee * Decimal(d)) / Decimal(DAYS_PER_MONTH)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                plan = "custom"
        else:
            m = int(months if months is not None else 1)
            if m < MIN_SUB_MONTHS or m > MAX_SUB_MONTHS:
                raise ValueError(f"Term must be between {MIN_SUB_MONTHS} and {MAX_SUB_MONTHS} months.")
            eff_months = m
            eff_days = 365 if m == 12 else m * DAYS_PER_MONTH
            req = (monthly_fee * Decimal(m)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            plan = {1: "monthly", 3: "quarterly", 6: "biannual", 12: "yearly"}.get(m, "custom")

        return {
            "plan": plan,
            "months": eff_months,
            "days": eff_days,
            "monthly_fee_usdt": format_usdt_decimal(monthly_fee),
            "required_amount_usdt": format_usdt_decimal(req),
            "required_amount_decimal": req,
        }

    def compute_new_window(
        self,
        existing: dict[str, Any] | None,
        *,
        days: int,
        now_utc: datetime | None = None,
    ) -> tuple[datetime, datetime, int]:
        """Early-renewal math: if active & not expired, adds new days onto remaining time (2 + 30 = 32)."""
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        add_delta = timedelta(days=int(days))
        if (
            existing
            and existing.get("status") == "active"
            and not existing.get("unlimited")
            and isinstance(existing.get("expires_at"), datetime)
        ):
            cur_exp = ensure_utc(existing["expires_at"])
            if cur_exp > now_dt:
                starts_at = ensure_utc(existing["starts_at"]) if isinstance(existing.get("starts_at"), datetime) else now_dt
                new_exp = cur_exp + add_delta
                total_days_left = max(1, int(math.ceil((new_exp - now_dt).total_seconds() / 86400.0)))
                return starts_at, new_exp, total_days_left
        new_exp = now_dt + add_delta
        return now_dt, new_exp, int(days)

    async def grant_subscription(
        self,
        target_user_id: int,
        *,
        days: int | None = None,
        unlimited: bool = False,
        actor_id: int,
        actor_role: str,
        source: str | None = None,
        plan: str | None = None,
        note: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Grant or extend a user's subscription. STRICT: manual unlimited is OWNER-ONLY!"""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        if unlimited and source != "channel" and actor_role != "owner":
            raise PermissionError("owner_only_unlimited")

        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        uid = int(target_user_id)
        eff_source = source or ("owner" if actor_role == "owner" else "admin")

        if unlimited:
            sub = await self.db.upsert_subscription(
                uid,
                plan=plan or ("channel_admin" if eff_source == "channel" else "unlimited"),
                starts_at=now_dt,
                expires_at=None,
                unlimited=True,
                source=eff_source,
                status="active",
                granted_by=int(actor_id),
                note=note,
                reset_reminders=True,
            )
        else:
            d = int(days or DAYS_PER_MONTH)
            if d < 1 or d > 3650:
                raise ValueError("Days must be between 1 and 3650.")
            existing = await self.get_subscription(uid, bypass_cache=True)
            starts_at, new_exp, _ = self.compute_new_window(existing, days=d, now_utc=now_dt)
            sub = await self.db.upsert_subscription(
                uid,
                plan=plan or ("yearly" if d >= 365 else "monthly" if d == 30 else "custom"),
                starts_at=starts_at,
                expires_at=new_exp,
                unlimited=False,
                source=eff_source,
                status="active",
                granted_by=int(actor_id),
                note=note,
                reset_reminders=True,
            )

        self.invalidate_user(uid)
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "subscription_grant_unlimited" if unlimited else "subscription_grant",
                None,
                {
                    "target_user_id": uid,
                    "unlimited": bool(unlimited),
                    "days": days,
                    "source": eff_source,
                    "note": note,
                },
            )
        return sub

    async def cancel_subscription(
        self,
        target_user_id: int,
        *,
        actor_id: int,
        actor_role: str,
        reason: str | None = None,
        confirmed: bool = True,
        release_channels: bool = True,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Cancel a user's active subscription (including Unlimited).

        - Owner & appointed admins can cancel (non-owner cannot cancel owner).
        - Requires explicit confirmation for Unlimited cancellations.
        - Clears unlimited=False, sets status='cancelled' & expires_at=now_utc so ZERO access remains.
        - Releases all unreleased active channel applications for the user so the same channel can apply again later.
        - Invalidates user & bot caches immediately, logs detailed audit entry, and sends protected BN/EN DM.
        """
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        uid = int(target_user_id)
        if self.owner_telegram_id and uid == self.owner_telegram_id and actor_role != "owner":
            raise PermissionError("cannot_cancel_owner")

        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        clean_reason = (reason or "").strip()[:200] or None

        existing = await self.get_subscription(uid, bypass_cache=True)
        was_unlimited = bool(existing and existing.get("unlimited"))
        was_active = bool(
            existing
            and existing.get("status") == "active"
            and (
                existing.get("unlimited")
                or (isinstance(existing.get("expires_at"), datetime) and ensure_utc(existing["expires_at"]) > now_dt)
            )
        )

        if was_unlimited and not confirmed:
            raise ChannelApplicationError(
                "confirmation_required",
                message_en="Please confirm cancelling this user's Unlimited membership.",
                message_bn="এই ইউজারের আনলিমিটেড মেম্বারশিপ বাতিল করার আগে নিশ্চিত করুন।",
            )

        released_rows: list[dict[str, Any]] = []
        if release_channels and hasattr(self.db, "release_user_active_channel_applications"):
            released_rows = await self.db.release_user_active_channel_applications(
                uid,
                released_by=int(actor_id),
                reason=clean_reason or "Unlimited membership cancelled",
            )
        released_app_ids = [str(r["id"]) for r in released_rows]
        released_keys = [
            str(r["canonical_channel_key"])
            for r in released_rows
            if r.get("canonical_channel_key")
        ]

        if not existing or not was_active:
            self.invalidate_user(uid)
            if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                self.cache.invalidate_user(uid)
            return {
                "ok": True,
                "already_inactive": True,
                "was_unlimited": False,
                "subscription": existing,
                "released_application_ids": released_app_ids,
                "released_channels": released_keys,
                "notification_delivered": False,
            }

        cancel_note = (
            f"Cancelled by {actor_role} {int(actor_id)}: {clean_reason}"
            if clean_reason
            else f"Cancelled by {actor_role} {int(actor_id)}"
        )
        updated = await self.db.mark_subscription_status(
            uid,
            "cancelled",
            unlimited=False,
            expires_at=now_dt,
            cancelled_by=int(actor_id),
            cancelled_at=now_dt,
            cancel_reason=clean_reason,
            note=cancel_note,
        )

        # Instant cache invalidation everywhere so ZERO premium access remains
        self.invalidate_user(uid)
        if self.cache is not None and hasattr(self.cache, "invalidate_user"):
            self.cache.invalidate_user(uid)

        # Transactional protected BN/EN DM (delivery failure NEVER rolls back cancellation)
        notif_delivered = False
        user_lang = "en"
        try:
            u_row = await self.db.get_user(uid) if hasattr(self.db, "get_user") else None
            if u_row and u_row.get("language"):
                user_lang = normalize_lang(u_row["language"])
        except Exception:  # noqa: BLE001
            pass

        if self.bot is not None:
            msg_text = render_subscription_cancel_notification_message(
                was_unlimited=was_unlimited,
                language=user_lang,
                reason=clean_reason,
                released_channels=released_keys,
            )
            markup = build_webapp_inline_markup(
                "⚡ প্ল্যান দেখুন" if user_lang == "bn" else "⚡ View Plans",
                self.webapp_url,
            )
            try:
                sent_msg = await self.bot.send_message(
                    chat_id=uid,
                    text=msg_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(uid, sent_msg)
                notif_delivered = True
            except Forbidden:
                logger.info("Cancel notification blocked (403) for user_id=%s; cancellation kept intact", uid)
                if hasattr(self.db, "mark_user_blocked"):
                    await self.db.mark_user_blocked(uid)
                if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                    self.cache.invalidate_user(uid)
                notif_delivered = False
            except Exception as exc:  # noqa: BLE001
                logger.warning("Cancel notification failed for user_id=%s: %s", uid, type(exc).__name__)
                notif_delivered = False

        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "subscription_cancel_unlimited" if was_unlimited else "subscription_cancel",
                None,
                {
                    "target_user_id": uid,
                    "actor_role": actor_role,
                    "was_unlimited": was_unlimited,
                    "previous_plan": existing.get("plan"),
                    "previous_source": existing.get("source"),
                    "reason": clean_reason,
                    "released_application_ids": released_app_ids,
                    "released_channels": released_keys,
                    "notification_delivered": notif_delivered,
                },
            )

        return {
            "ok": True,
            "already_inactive": False,
            "was_unlimited": was_unlimited,
            "subscription": updated,
            "released_application_ids": released_app_ids,
            "released_channels": released_keys,
            "notification_delivered": notif_delivered,
        }

    def _check_sliding_rate_limit(
        self,
        store: dict[int, deque[float]],
        key: int,
        max_calls: int,
        window_seconds: float,
    ) -> None:
        now_m = time.monotonic()
        dq = store.setdefault(int(key), deque())
        while dq and (now_m - dq[0]) >= window_seconds:
            dq.popleft()
        if len(dq) >= max_calls:
            raise ChannelApplicationError(
                "rate_limited",
                message_en="Too many requests. Please wait a minute and try again.",
                message_bn="অনেক বেশি অনুরোধ পাঠানো হয়েছে। অনুগ্রহ করে এক মিনিট পরে আবার চেষ্টা করুন।",
            )
        dq.append(now_m)

    async def gift_premium_days(
        self,
        target_user_id: int,
        days: Any,
        *,
        actor_id: int,
        actor_role: str,
        request_id: str | None = None,
        unlimited: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Gift 1–365 timed Premium days to a user (Owner & Admin; NEVER unlimited; excludes revenue).

        Enforces exact extend-from-expiry math, idempotency via request_id / short dedupe window,
        audit logging, instant cache invalidation, and transactional protected BN/EN notification.
        """
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        if unlimited:
            raise ChannelApplicationError(
                "gift_cannot_be_unlimited",
                message_en="Unlimited access cannot be gifted through this action.",
                message_bn="এই অপশন থেকে আনলিমিটেড অ্যাক্সেস গিফট করা যাবে না।",
            )
        try:
            uid = int(target_user_id)
        except (TypeError, ValueError) as exc:
            raise ChannelApplicationError(
                "invalid_user_id",
                message_en="Invalid target user ID.",
                message_bn="সঠিক ইউজার আইডি দিন।",
            ) from exc
        if uid <= 0:
            raise ChannelApplicationError(
                "invalid_user_id",
                message_en="Invalid target user ID.",
                message_bn="সঠিক ইউজার আইডি দিন।",
            )

        days_int = parse_strict_gift_days(days)
        rid = str(request_id or "").strip() or None
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

        # 1. Idempotency check (request_id in memory & DB, plus 10s fallback dedupe if no request_id)
        if rid:
            if rid in self._gift_request_cache:
                cached = dict(self._gift_request_cache[rid])
                cached["idempotent_replay"] = True
                return cached
            if hasattr(self.db, "get_gift_by_request_id"):
                prev_log = await self.db.get_gift_by_request_id(rid)
                if prev_log:
                    cur_sub = await self.get_subscription(uid, bypass_cache=True)
                    replay = {
                        "ok": True,
                        "idempotent_replay": True,
                        "subscription": cur_sub,
                        "days": int(prev_log["days"]),
                        "old_expires_at": prev_log.get("old_expires_at"),
                        "new_expires_at": prev_log["new_expires_at"],
                        "notification_delivered": bool(prev_log.get("notification_delivered", False)),
                    }
                    self._gift_request_cache[rid] = dict(replay)
                    return replay
        else:
            fb_key = (int(actor_id), uid, days_int)
            fb_hit = self._gift_recent_fallback.get(fb_key)
            if fb_hit and (time.monotonic() - fb_hit[0]) < 10.0:
                replay = dict(fb_hit[1])
                replay["idempotent_replay"] = True
                return replay

        # 2. Rate limit per admin
        self._check_sliding_rate_limit(
            self._gift_rate_window,
            int(actor_id),
            GIFT_RATE_LIMIT_MAX,
            GIFT_RATE_LIMIT_WINDOW_SECONDS,
        )

        # 3. Verify existing subscription (reject unlimited users cleanly!)
        existing = await self.get_subscription(uid, bypass_cache=True)
        if existing and existing.get("status") == "active" and existing.get("unlimited"):
            raise ChannelApplicationError(
                "user_already_unlimited",
                message_en="This user already has Unlimited Premium access.",
                message_bn="এই ইউজারের ইতিমধ্যেই আনলিমিটেড প্রিমিয়াম অ্যাক্সেস আছে।",
            )

        old_exp: datetime | None = None
        if existing and isinstance(existing.get("expires_at"), datetime):
            old_exp = ensure_utc(existing["expires_at"])

        starts_at, new_exp, _ = self.compute_new_window(existing, days=days_int, now_utc=now_dt)
        plan_name = "yearly" if days_int == 365 else ("monthly" if days_int == 30 else "gift")
        sub = await self.db.upsert_subscription(
            uid,
            plan=plan_name,
            starts_at=starts_at,
            expires_at=new_exp,
            unlimited=False,
            source="gift",
            status="active",
            granted_by=int(actor_id),
            note=f"Gifted {days_int} days by {actor_role} {int(actor_id)}",
            reset_reminders=True,
        )

        # Instant cache invalidation so Premium features & unlocked buttons activate immediately
        self.invalidate_user(uid)
        if self.cache is not None and hasattr(self.cache, "invalidate_user"):
            self.cache.invalidate_user(uid)

        # 4. Send transactional protected notification in target user's language (never roll back on failure!)
        notif_delivered = False
        user_lang = "en"
        try:
            u_row = await self.db.get_user(uid) if hasattr(self.db, "get_user") else None
            if u_row and u_row.get("language"):
                user_lang = normalize_lang(u_row["language"])
        except Exception:  # noqa: BLE001
            pass

        if self.bot is not None:
            msg_text = render_gift_notification_message(days_int, new_exp, user_lang)
            try:
                sent_msg = await self.bot.send_message(
                    chat_id=uid,
                    text=msg_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(uid, sent_msg)
                notif_delivered = True
            except Forbidden:
                logger.info("Gift notification blocked (403) for user_id=%s; gift kept intact", uid)
                if hasattr(self.db, "mark_user_blocked"):
                    await self.db.mark_user_blocked(uid)
                if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                    self.cache.invalidate_user(uid)
                notif_delivered = False
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gift notification failed for user_id=%s: %s", uid, type(exc).__name__)
                notif_delivered = False

        # 5. Persist gift log & audit log
        if hasattr(self.db, "insert_gift_log"):
            try:
                await self.db.insert_gift_log(
                    request_id=rid,
                    admin_id=int(actor_id),
                    target_user_id=uid,
                    days=days_int,
                    old_expires_at=old_exp,
                    new_expires_at=new_exp,
                    notification_delivered=notif_delivered,
                )
            except Exception as gl_exc:  # noqa: BLE001
                logger.warning("premium_gift_log insert skipped: %s", gl_exc)

        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "subscription_gift",
                None,
                {
                    "target_user_id": uid,
                    "days": days_int,
                    "old_expires_at": old_exp.isoformat() if old_exp else None,
                    "new_expires_at": new_exp.isoformat(),
                    "request_id": rid,
                    "notification_delivered": notif_delivered,
                    "actor_role": actor_role,
                },
            )

        outcome = {
            "ok": True,
            "idempotent_replay": False,
            "subscription": sub,
            "days": days_int,
            "old_expires_at": old_exp,
            "new_expires_at": new_exp,
            "notification_delivered": notif_delivered,
        }
        if rid:
            self._gift_request_cache[rid] = dict(outcome)
            if len(self._gift_request_cache) > 500:
                self._gift_request_cache.clear()
        else:
            self._gift_recent_fallback[(int(actor_id), uid, days_int)] = (time.monotonic(), dict(outcome))
        return outcome

    async def update_settings(
        self,
        payload: dict[str, Any],
        *,
        actor_id: int,
        actor_role: str,
    ) -> dict[str, Any]:
        """Update premium settings & feature flags with strict Owner vs Admin separation."""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")

        owner_only_keys = {
            "payment_wallet",
            "support_usernames",
            "feature_flags",
            "free_for_everyone",
            "channel_admins_free_enabled",
            "free_trial_enabled",
            "kill_tools",
            "kill_alerts",
            "kill_details",
        }
        if actor_role != "owner" and any(k in payload for k in owner_only_keys):
            raise PermissionError("owner_only_setting")

        changes: dict[str, Any] = {}

        if "monthly_fee_usdt" in payload:
            try:
                fee = Decimal(str(payload["monthly_fee_usdt"]).strip())
            except (InvalidOperation, ValueError) as exc:
                raise ValueError("Monthly fee must be a positive number.") from exc
            if fee <= 0 or fee > Decimal("10000"):
                raise ValueError("Monthly fee must be between 0.01 and 10,000 USDT.")
            fee_str = format_usdt_decimal(fee)
            await self.db.set_premium_setting("monthly_fee_usdt", fee_str, updated_by=int(actor_id))
            changes["monthly_fee_usdt"] = fee_str

        if "payment_wallet" in payload:
            raw_w = str(payload["payment_wallet"] or "").strip()
            if raw_w:
                norm_w = normalize_evm_address(raw_w)
                if not norm_w:
                    raise ValueError("Invalid BSC wallet address (must start with 0x followed by 40 hex characters).")
                await self.db.set_premium_setting("payment_wallet", raw_w, updated_by=int(actor_id))
                changes["payment_wallet"] = raw_w
            else:
                await self.db.set_premium_setting("payment_wallet", "", updated_by=int(actor_id))
                changes["payment_wallet"] = ""

        if "support_usernames" in payload:
            clean_list = normalize_support_usernames(payload["support_usernames"])
            await self.db.set_premium_setting("support_usernames", clean_list, updated_by=int(actor_id))
            changes["support_usernames"] = clean_list

        for bool_key in (
            "free_for_everyone",
            "channel_admins_free_enabled",
            "free_trial_enabled",
            "kill_tools",
            "kill_alerts",
            "kill_details",
        ):
            if bool_key in payload:
                bval = bool(payload[bool_key])
                await self.db.set_premium_setting(bool_key, bval, updated_by=int(actor_id))
                changes[bool_key] = bval

        if "feature_flags" in payload:
            ff = payload["feature_flags"]
            if not isinstance(ff, dict):
                raise ValueError("feature_flags must be an object.")
            updated_ff: dict[str, bool] = {}
            for fk, fv in ff.items():
                if fk in ALL_FEATURE_KEYS:
                    await self.db.set_feature_flag(fk, bool(fv), updated_by=int(actor_id))
                    updated_ff[fk] = bool(fv)
            changes["feature_flags"] = updated_ff
            self.invalidate_flags()

        self.invalidate_settings()
        if changes and hasattr(self.db, "log_audit"):
            await self.db.log_audit(int(actor_id), "premium_settings_update", None, changes)

        return {
            "settings": await self.get_settings(bypass_cache=True),
            "feature_flags": await self.get_feature_flags(bypass_cache=True),
        }

    async def create_custom_plan(
        self,
        *,
        name: str,
        months: int,
        price_usdt: Any,
        actor_id: int,
        actor_role: str,
    ) -> dict[str, Any]:
        """Create a new custom subscription plan (unlimited — zero cap on plan count)."""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        clean_name = (name or "").strip()
        if not clean_name or len(clean_name) > 60:
            raise ValueError("Plan name must be between 1 and 60 characters.")
        try:
            m_int = int(months)
        except (TypeError, ValueError) as exc:
            raise ValueError("Months must be a whole number (1 or more).") from exc
        if m_int < 1 or m_int > 120:
            raise ValueError("Months must be between 1 and 120.")
        try:
            p_dec = Decimal(str(price_usdt).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Price must be a positive USDT amount.") from exc
        if p_dec <= 0 or p_dec > Decimal("100000"):
            raise ValueError("Price must be between 0.01 and 100,000 USDT.")

        cfg = await self.get_settings(bypass_cache=True)
        existing: list[dict[str, Any]] = list(cfg.get("custom_plans") or [])
        new_plan = {
            "id": f"custom_{uuid.uuid4().hex[:10]}",
            "name": clean_name,
            "months": m_int,
            "days": 365 if m_int == 12 else m_int * DAYS_PER_MONTH,
            "price_usdt": f"{p_dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
            "is_custom": True,
        }
        existing.append(new_plan)
        await self.db.set_premium_setting("custom_plans", existing, updated_by=int(actor_id))
        self.invalidate_settings()
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(int(actor_id), "custom_plan_create", None, new_plan)
        return {"plan": new_plan, "custom_plans": existing}

    async def delete_custom_plan(
        self,
        plan_id: str,
        *,
        actor_id: int,
        actor_role: str,
    ) -> dict[str, Any]:
        """Remove a custom subscription plan by id."""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        pid = str(plan_id or "").strip()
        cfg = await self.get_settings(bypass_cache=True)
        existing: list[dict[str, Any]] = list(cfg.get("custom_plans") or [])
        remaining = [p for p in existing if p["id"] != pid]
        if len(remaining) == len(existing):
            raise ValueError("plan_not_found")
        await self.db.set_premium_setting("custom_plans", remaining, updated_by=int(actor_id))
        self.invalidate_settings()
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(int(actor_id), "custom_plan_delete", None, {"plan_id": pid})
        return {"custom_plans": remaining}

    async def _fetch_live_channel_member_count(self, canonical_key: str) -> int:
        """Fetch real current member count from Telegram Bot API for a public channel @handle.

        Never invents a count. Distinguishes channel-not-found vs temporary API failure.
        """
        if self.bot is None or not hasattr(self.bot, "get_chat_member_count"):
            raise ChannelApplicationError(
                "telegram_check_failed",
                message_en="Could not verify your channel right now. Please try again in a few minutes.",
                message_bn="এই মুহূর্তে channel যাচাই করা যায়নি। কয়েক মিনিট পর আবার চেষ্টা করো।",
            )
        target = f"@{canonical_key}"
        if hasattr(self.bot, "get_chat"):
            try:
                chat_obj = await self.bot.get_chat(target)
                ctype = str(getattr(chat_obj, "type", "") or "").lower()
                if ctype and ctype != "channel":
                    raise ChannelApplicationError(
                        "channel_not_found",
                        message_en="Channel not found. Please check that the public channel link/username is correct.",
                        message_bn="channel পাওয়া যায়নি, public link ঠিক আছে কিনা দেখো।",
                    )
            except ChannelApplicationError:
                raise
            except (BadRequest, Forbidden) as exc:
                logger.info("Channel lookup not found/inaccessible for @%s: %s", canonical_key, exc)
                raise ChannelApplicationError(
                    "channel_not_found",
                    message_en="Channel not found. Please check that the public channel link/username is correct.",
                    message_bn="channel পাওয়া যায়নি, public link ঠিক আছে কিনা দেখো।",
                ) from exc
            except Exception as exc:  # noqa: BLE001
                logger.warning("Telegram get_chat temporary failure for @%s: %s", canonical_key, exc)
                raise ChannelApplicationError(
                    "telegram_check_failed",
                    message_en="Could not verify your channel right now. Please try again in a few minutes.",
                    message_bn="এই মুহূর্তে channel যাচাই করা যায়নি। কয়েক মিনিট পর আবার চেষ্টা করো।",
                ) from exc

        try:
            cnt = await self.bot.get_chat_member_count(target)
            if not isinstance(cnt, int) or cnt < 0:
                raise ChannelApplicationError(
                    "telegram_check_failed",
                    message_en="Could not verify your channel right now. Please try again in a few minutes.",
                    message_bn="এই মুহূর্তে channel যাচাই করা যায়নি। কয়েক মিনিট পর আবার চেষ্টা করো।",
                )
            return int(cnt)
        except ChannelApplicationError:
            raise
        except (BadRequest, Forbidden) as exc:
            logger.info("Channel member count not found/inaccessible for @%s: %s", canonical_key, exc)
            raise ChannelApplicationError(
                "channel_not_found",
                message_en="Channel not found. Please check that the public channel link/username is correct.",
                message_bn="channel পাওয়া যায়নি, public link ঠিক আছে কিনা দেখো।",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            logger.warning("Telegram get_chat_member_count temporary failure for @%s: %s", canonical_key, exc)
            raise ChannelApplicationError(
                "telegram_check_failed",
                message_en="Could not verify your channel right now. Please try again in a few minutes.",
                message_bn="এই মুহূর্তে channel যাচাই করা যায়নি। কয়েক মিনিট পর আবার চেষ্টা করো।",
            ) from exc

    async def submit_channel_admin_application(
        self,
        *,
        user_id: int,
        username: str | None = None,
        contact_username: str | None = None,
        channel_link: str,
        subs: int | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Submit Admin Priority Plan channel application.

        Strict validation order (Section 4.4):
          1. Feature enabled + rate limit
          2. Format validation (required contact username + public channel normalisation)
          3. One-channel-one-account duplicate check + 24h rejected cooldown + pending check
          4. Live Telegram member-count verification (>= 3,000; never trusts client-supplied subs)
          5. DB insert guarded by unique partial index on canonical_channel_key
        """
        _ = subs  # Never trust client-typed subscriber counts (Section 5.2)!
        uid = int(user_id)
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

        cfg = await self.get_settings()
        if not cfg.get("channel_admins_free_enabled", True):
            raise ChannelApplicationError(
                "channel_admin_plan_disabled",
                message_en="Channel admin applications are currently disabled.",
                message_bn="চ্যানেল অ্যাডমিন আবেদন বর্তমানে বন্ধ আছে।",
            )

        self._check_sliding_rate_limit(
            self._channel_submit_rate_window,
            uid,
            CHANNEL_SUBMIT_RATE_LIMIT_MAX,
            CHANNEL_SUBMIT_RATE_LIMIT_WINDOW_SECONDS,
        )

        # 1. Contact Telegram username (REQUIRED — Section 6)
        raw_contact = contact_username if contact_username is not None else username
        clean_contact = normalize_contact_username(raw_contact)

        # 2. Canonical public channel identity (Section 4.2)
        canonical_key, display_link = normalize_channel_reference(channel_link)

        # Serialize concurrent submissions in-process alongside DB unique partial index
        async with self._channel_submit_lock:
            # 3. Duplicate check (active pending/approved, not released -> privacy-safe rejection!)
            if hasattr(self.db, "get_active_channel_application_by_key"):
                active_dup = await self.db.get_active_channel_application_by_key(canonical_key)
                if active_dup is not None:
                    logger.warning(
                        "Duplicate channel application blocked: account_id=%s canonical_channel_key=%s",
                        uid,
                        canonical_key,
                    )
                    if hasattr(self.db, "log_audit"):
                        try:
                            await self.db.log_audit(
                                uid,
                                "channel_duplicate_blocked",
                                None,
                                {"account_id": uid, "canonical_channel_key": canonical_key},
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    raise ChannelApplicationError(
                        "channel_already_used",
                        message_en="This channel has already been used for an application. One channel can be used by only one account.",
                        message_bn="এই channel দিয়ে ইতিমধ্যে আবেদন করা হয়েছে। এক channel দিয়ে শুধু একটি account-ই এই সুবিধা পেতে পারে।",
                    )

            # 3b. 24-hour rejected cooldown for same account + same rejected channel (Section 4.3)
            if hasattr(self.db, "get_latest_rejected_channel_application"):
                prev_rej = await self.db.get_latest_rejected_channel_application(uid, canonical_key)
                if prev_rej is not None:
                    rej_at = prev_rej.get("reviewed_at") or prev_rej.get("created_at")
                    if isinstance(rej_at, datetime):
                        elapsed = now_dt - ensure_utc(rej_at)
                        cooldown = timedelta(hours=CHANNEL_REJECT_COOLDOWN_HOURS)
                        if elapsed < cooldown:
                            rem_hours = max(
                                1,
                                int(math.ceil((cooldown - elapsed).total_seconds() / 3600.0)),
                            )
                            raise ChannelApplicationError(
                                "rejected_cooldown",
                                message_en=f"Your previous application for this channel was recently rejected. Please wait {rem_hours} hour(s) before submitting again.",
                                message_bn=f"এই channel-এর আগের আবেদন সম্প্রতি বাতিল হয়েছে। পুনরায় আবেদন করতে {rem_hours} ঘণ্টা অপেক্ষা করো।",
                                extra={"hours_left": rem_hours},
                            )

            existing = await self.db.get_latest_channel_admin_application_for_user(uid)
            if existing and existing.get("status") == "pending" and not existing.get("released_at"):
                raise ChannelApplicationError(
                    "application_already_pending",
                    message_en="You already have a pending application under review.",
                    message_bn="আপনার একটি আবেদন ইতিমধ্যেই যাচাইয়ের অপেক্ষায় আছে।",
                )

            # 4. Live Telegram member-count verification (limit = 3,000; Section 5.2)
            min_subs = int(cfg.get("min_channel_subs") or MIN_CHANNEL_ADMIN_SUBS)
            current_members = await self._fetch_live_channel_member_count(canonical_key)
            if current_members < min_subs:
                needed = min_subs - current_members
                cur_fmt = f"{current_members:,}"
                req_fmt = f"{min_subs:,}"
                need_fmt = f"{needed:,}"
                raise ChannelApplicationError(
                    "insufficient_members",
                    message_en=(
                        f"❌ Not enough members\n"
                        f"Your channel currently has {cur_fmt} members.\n"
                        f"Required: {req_fmt} · You need {need_fmt} more members.\n"
                        f"Apply again once your channel grows."
                    ),
                    message_bn=(
                        f"❌ পর্যাপ্ত member নেই\n"
                        f"তোমার channel-এ বর্তমান member: {cur_fmt}\n"
                        f"দরকার: {req_fmt} · আরো {need_fmt} member লাগবে।\n"
                        f"Member বাড়লে আবার আবেদন করতে পারবে।"
                    ),
                    extra={"current": current_members, "required": min_subs, "needed": needed},
                )

            # 5. Persist application (catch DB unique constraint race cleanly -> duplicate error, NEVER 500)
            applicant_own_username = (username or "").strip().lstrip("@").lower() or clean_contact
            try:
                return await self.db.create_channel_admin_application(
                    user_id=uid,
                    username=applicant_own_username,
                    contact_username=clean_contact,
                    channel_link=display_link,
                    canonical_channel_key=canonical_key,
                    subs=current_members,
                    member_count_at_submit=current_members,
                    checked_at=now_dt,
                )
            except Exception as exc:
                err_low = str(exc).lower()
                if "unique" in err_low or "duplicate key" in err_low or "uq_channel_apps_canonical_active" in err_low:
                    raise ChannelApplicationError(
                        "channel_already_used",
                        message_en="This channel has already been used for an application. One channel can be used by only one account.",
                        message_bn="এই channel দিয়ে ইতিমধ্যে আবেদন করা হয়েছে। এক channel দিয়ে শুধু একটি account-ই এই সুবিধা পেতে পারে।",
                    ) from exc
                raise

    async def review_channel_admin_application(
        self,
        app_id: str,
        *,
        approve: bool,
        actor_id: int,
        actor_role: str,
        note: str = "",
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        app_row = await self.db.get_channel_admin_application(app_id)
        if not app_row:
            raise ValueError("application_not_found")

        # Approval-time re-check: block granting a second unlimited for the same canonical channel key (Section 4.4)
        if approve and hasattr(self.db, "get_active_channel_application_by_key"):
            ckey = (app_row.get("canonical_channel_key") or "").strip().lower()
            if not ckey and app_row.get("channel_link"):
                try:
                    ckey, _ = normalize_channel_reference(app_row["channel_link"])
                except ValueError:
                    ckey = ""
            if ckey:
                other = await self.db.get_active_channel_application_by_key(ckey, exclude_app_id=str(app_id))
                if other and other.get("status") == "approved":
                    raise ChannelApplicationError(
                        "channel_already_approved_other",
                        message_en="Another approved application already holds this channel. Release it first before approving.",
                        message_bn="এই channel-এ ইতিমধ্যে অন্য একটি অনুমোদিত আবেদন রয়েছে। আগে সেটি রিলিজ করতে হবে।",
                    )

        new_status = "approved" if approve else "rejected"
        updated = await self.db.update_channel_admin_application_status(
            app_id,
            status=new_status,
            reviewed_by=int(actor_id),
            review_note=(note or "").strip() or None,
        )
        target_uid = int(app_row["user_id"])
        sub_row = None
        if approve:
            sub_row = await self.grant_subscription(
                target_uid,
                unlimited=True,
                actor_id=int(actor_id),
                actor_role=actor_role,
                source="channel",
                plan="channel_admin",
                note=f"Channel admin approved: {app_row['channel_link']}",
                now_utc=now_utc,
            )
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                f"channel_admin_{new_status}",
                None,
                {
                    "application_id": str(app_id),
                    "target_user_id": target_uid,
                    "canonical_channel_key": app_row.get("canonical_channel_key"),
                    "note": note,
                },
            )
        await self._notify_channel_application_result(target_uid, approve=approve, note=note)
        return {"application": updated, "subscription": sub_row}

    async def release_channel_application(
        self,
        app_id: str,
        *,
        actor_id: int,
        actor_role: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Owner-only explicit release of a locked canonical channel key (Section 4.3)."""
        if actor_role != "owner":
            raise PermissionError("owner_only_release")
        app_row = await self.db.get_channel_admin_application(app_id)
        if not app_row:
            raise ValueError("application_not_found")
        updated = await self.db.release_channel_admin_application(app_id, released_by=int(actor_id))
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "channel_release",
                None,
                {
                    "application_id": str(app_id),
                    "target_user_id": int(app_row["user_id"]),
                    "canonical_channel_key": app_row.get("canonical_channel_key"),
                    "reason": (reason or "").strip() or None,
                },
            )
        return updated or app_row

    async def recheck_channel_application_members(
        self,
        app_id: str,
        *,
        actor_id: int,
        actor_role: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Refresh live Telegram member count on an existing channel application (Owner/Admin)."""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        app_row = await self.db.get_channel_admin_application(app_id)
        if not app_row:
            raise ValueError("application_not_found")
        ckey = (app_row.get("canonical_channel_key") or "").strip().lower()
        if not ckey:
            ckey, _ = normalize_channel_reference(app_row.get("channel_link") or "")
        live_count = await self._fetch_live_channel_member_count(ckey)
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        updated = await self.db.update_channel_application_member_count(
            app_id, member_count=live_count, checked_at=now_dt
        )
        return updated or app_row

    async def _notify_channel_application_result(
        self, user_id: int, *, approve: bool, note: str = ""
    ) -> None:
        if self.bot is None:
            return
        lang = "en"
        try:
            u = await self.db.get_user(int(user_id))
            if u and u.get("language"):
                lang = normalize_lang(u["language"])
        except Exception:  # noqa: BLE001
            pass
        if approve:
            text = (
                "🎉 <b>অভিনন্দন! চ্যানেল অ্যাডমিন আবেদন অনুমোদিত হয়েছে</b>\n\n"
                "আপনার <b>Binance Master Event (BME)</b> ফ্রি আনলিমিটেড প্রিমিয়াম অ্যাক্সেস চালু হয়েছে!"
                if lang == "bn"
                else "🎉 <b>Approved! Channel Admin Free Unlimited Activated</b>\n\n"
                "Your free unlimited <b>Binance Master Event (BME)</b> Premium access is now active!"
            )
        else:
            reason_line = f"\n\n📝 কারণ: {escape(note)}" if (note and lang == "bn") else (f"\n\n📝 Note: {escape(note)}" if note else "")
            text = (
                f"❌ <b>চ্যানেল অ্যাডমিন আবেদন অনুমোদিত হয়নি</b>{reason_line}"
                if lang == "bn"
                else f"❌ <b>Channel Admin Application Rejected</b>{reason_line}"
            )
        try:
            sent = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Channel application notice failed for user=%s: %s", user_id, exc)

    async def notify_payment_activated(
        self,
        user_id: int,
        *,
        days_granted: int,
        expires_at: datetime,
        overpaid_by: Decimal | None = None,
    ) -> None:
        if self.bot is None:
            return
        lang = "en"
        try:
            u = await self.db.get_user(int(user_id))
            if u and u.get("language"):
                lang = normalize_lang(u["language"])
        except Exception:  # noqa: BLE001
            pass
        exp_str = escape(format_dhaka_event_datetime(expires_at, lang))
        over_note = ""
        if overpaid_by and overpaid_by > 0:
            ov = escape(format_usdt_decimal(overpaid_by))
            over_note = (
                f"\nℹ️ অতিরিক্ত {ov} USDT স্বয়ংক্রিয়ভাবে রিফান্ড হয় না — সাহায্যের জন্য সাপোর্টে যোগাযোগ করুন।"
                if lang == "bn"
                else f"\nℹ️ Extra {ov} USDT is not automatically refunded — contact Support in the Web App if needed."
            )
        text = (
            f"✅ <b>BME প্রিমিয়াম চালু হয়েছে!</b>\n\n"
            f"📅 যোগ হয়েছে: <b>{int(days_granted)} দিন</b>\n"
            f"⏰ মেয়াদ শেষ: <b>{exp_str} Dhaka</b>{over_note}"
            if lang == "bn"
            else f"✅ <b>BME Premium Activated!</b>\n\n"
            f"📅 Added: <b>{int(days_granted)} days</b>\n"
            f"⏰ Expires: <b>{exp_str} Dhaka</b>{over_note}"
        )
        try:
            sent = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Activation message failed for user=%s: %s", user_id, exc)

    async def process_daily_expiries_and_reminders(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Restart-safe scheduler job: sends 2-day renew reminders once and deactivates expired subs."""
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        reminded = 0
        expired = 0

        # 1. 2-day (48h) renewal reminders — sent ONCE per expires_at
        due_reminders = await self.db.list_subscriptions_needing_reminder(now_dt, horizon_hours=48)
        for row in due_reminders:
            uid = int(row["user_id"])
            exp_dt = row.get("expires_at")
            if not isinstance(exp_dt, datetime):
                continue
            lang = normalize_lang(row.get("language") or "en")
            exp_str = escape(format_dhaka_event_datetime(exp_dt, lang))
            days_rem = compute_days_left(row, now_utc=now_dt) or 1
            markup = build_webapp_inline_markup(
                "⚡ প্রিমিয়াম রিনিউ করুন" if lang == "bn" else "⚡ Renew Premium",
                self.webapp_url,
            )
            text = (
                f"⏳ <b>BME প্রিমিয়াম মেয়াদ শেষ হতে বাকি ~{days_rem} দিন</b>\n\n"
                f"⏰ মেয়াদ শেষ: <b>{exp_str} Dhaka</b>\n"
                f"✨ আগেই রিনিউ করলে বাকি দিন নতুন মেয়াদের সাথে যোগ হবে!"
                if lang == "bn"
                else f"⏳ <b>Your BME Premium expires in ~{days_rem} day(s)</b>\n\n"
                f"⏰ Expires: <b>{exp_str} Dhaka</b>\n"
                f"✨ Renew early and your remaining days will be added on top!"
            )
            if hasattr(self.db, "claim_subscription_reminder") and exp_dt is not None:
                claimed_renew = await self.db.claim_subscription_reminder(
                    uid, kind="renew", target_expires_at=exp_dt
                )
                if not claimed_renew:
                    continue
            else:
                await self.db.mark_subscription_status(
                    uid, "active", renew_reminder_sent_for=exp_dt
                )
            self.invalidate_user(uid)
            reminded += 1
            if self.bot is not None:
                try:
                    sent = await self.bot.send_message(
                        chat_id=uid,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=True,
                    )
                    mark_protected_notification_message(uid, sent)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Renew reminder failed for user=%s: %s", uid, exc)

        # 2. Deactivate expired subscriptions & notify ONCE
        due_expired = await self.db.list_expired_active_subscriptions(now_dt)
        for row in due_expired:
            uid = int(row["user_id"])
            exp_dt = row.get("expires_at")
            if hasattr(self.db, "claim_subscription_reminder") and exp_dt is not None:
                already_notified = not await self.db.claim_subscription_reminder(
                    uid, kind="expiry", target_expires_at=exp_dt
                )
            else:
                already_notified = row.get("expiry_notified_for") == exp_dt
                await self.db.mark_subscription_status(
                    uid, "expired", unlimited=False, expiry_notified_for=exp_dt
                )
            if already_notified:
                await self.db.mark_subscription_status(uid, "expired", unlimited=False)
            self.invalidate_user(uid)
            expired += 1
            if self.bot is not None and not already_notified:
                lang = normalize_lang(row.get("language") or "en")
                markup = build_webapp_inline_markup(
                    "⚡ আবার প্রিমিয়াম চালু করুন" if lang == "bn" else "⚡ Renew BME Premium",
                    self.webapp_url,
                )
                text = (
                    "⚪ <b>আপনার BME প্রিমিয়াম মেয়াদ শেষ হয়েছে</b>\n\n"
                    "প্রিমিয়াম অ্যাক্সেস ও লাইভ নোটিফিকেশন বন্ধ করা হয়েছে। যেকোনো সময় Web App থেকে রিনিউ করুন।"
                    if lang == "bn"
                    else "⚪ <b>Your BME Premium has expired</b>\n\n"
                    "Premium access and notifications have been paused. Renew anytime in the Web App."
                )
                try:
                    sent = await self.bot.send_message(
                        chat_id=uid,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=True,
                    )
                    mark_protected_notification_message(uid, sent)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Expiry notice failed for user=%s: %s", uid, exc)

        return {"reminded": reminded, "expired": expired}


class PaymentVerifyService:
    """Read-only on-chain BSC USDT payment verifier (never requests seed/private key)."""

    def __init__(
        self,
        db: Any,
        subscription_service: SubscriptionService,
        *,
        bsc_rpc_url: str = "",
        bsc_rpc_urls: tuple[str, ...] | list[str] | None = None,
        rpc_call: Callable[[str, list[Any]], Awaitable[Any]] | None = None,
        receipt_retry_attempts: int = DEFAULT_RECEIPT_RETRY_ATTEMPTS,
        receipt_retry_delays: tuple[float, ...] | list[float] = DEFAULT_RECEIPT_RETRY_DELAYS,
        rate_limit_max: int = VERIFY_RATE_LIMIT_MAX,
        rate_limit_window_seconds: float = VERIFY_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self.db = db
        self.subs = subscription_service
        urls: list[str] = []
        primary = (bsc_rpc_url or "").strip()
        if primary:
            urls.append(primary)
        for u in (bsc_rpc_urls if bsc_rpc_urls is not None else DEFAULT_BSC_PUBLIC_RPCS):
            cu = str(u or "").strip()
            if cu and cu not in urls:
                urls.append(cu)
        self.bsc_rpc_urls: tuple[str, ...] = tuple(urls or [DEFAULT_BSC_PUBLIC_RPC])
        self.bsc_rpc_url = self.bsc_rpc_urls[0]
        self._custom_rpc = rpc_call
        self._receipt_retry_attempts = max(1, int(receipt_retry_attempts))
        self._receipt_retry_delays = tuple(max(0.0, float(d)) for d in receipt_retry_delays)
        self._rate_limit_max = max(1, int(rate_limit_max))
        self._rate_limit_window = max(1.0, float(rate_limit_window_seconds))
        self._attempts_by_user: dict[int, deque[float]] = {}
        self._in_flight_txs: set[str] = set()
        self._in_flight_users: set[int] = set()

    def _check_rate_limit(self, user_id: int) -> bool:
        now = time.monotonic()
        dq = self._attempts_by_user.setdefault(int(user_id), deque())
        while dq and (now - dq[0]) >= self._rate_limit_window:
            dq.popleft()
        if len(dq) >= self._rate_limit_max:
            return False
        dq.append(now)
        return True

    async def _rpc_single(self, client: httpx.AsyncClient, url: str, method: str, params: list[Any]) -> Any:
        resp = await client.post(
            url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(str(data["error"]))
        if not isinstance(data, dict) or "result" not in data:
            raise RuntimeError("malformed_jsonrpc_response")
        return data.get("result")

    async def _rpc(self, method: str, params: list[Any], *, prefer_non_null: bool = False) -> Any:
        """Query BSC JSON-RPC with automatic fallback across healthy public/configured endpoints.

        Distinguishes real RPC failures (all endpoints errored -> raises RuntimeError)
        from a confirmed null response (at least one healthy endpoint returned null -> returns None).
        When prefer_non_null=True, tries remaining fallback RPCs if an earlier node returns null
        (guards against lagging BSC dataseed replicas returning null for freshly mined txs).
        """
        if self._custom_rpc is not None:
            return await self._custom_rpc(method, params)

        last_exc: Exception | None = None
        any_healthy_null = False
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in self.bsc_rpc_urls:
                try:
                    res = await self._rpc_single(client, url, method, params)
                    if res is not None:
                        return res
                    any_healthy_null = True
                    if not prefer_non_null:
                        return None
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    logger.debug("BSC RPC %s failed for %s: %s", url, method, type(exc).__name__)
                    continue

        if any_healthy_null:
            return None
        raise RuntimeError(f"all_bsc_rpcs_failed: {type(last_exc).__name__ if last_exc else 'unknown'}")

    async def _fetch_receipt_with_retries(self, norm_tx: str) -> tuple[dict[str, Any] | None, bool, str | None]:
        """Fetch tx receipt with retries & fallback RPCs.

        Returns (receipt_dict_or_none, tx_is_pending_onchain, rpc_error_reason_or_none).
        Never confuses an RPC outage with tx_not_found, and retries freshly submitted txs.
        """
        last_err: str | None = None
        for attempt in range(self._receipt_retry_attempts):
            try:
                receipt = await self._rpc("eth_getTransactionReceipt", [norm_tx], prefer_non_null=True)
                if isinstance(receipt, dict):
                    return receipt, False, None
                last_err = None
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)

            if attempt < self._receipt_retry_attempts - 1:
                delay = (
                    self._receipt_retry_delays[attempt]
                    if attempt < len(self._receipt_retry_delays)
                    else (self._receipt_retry_delays[-1] if self._receipt_retry_delays else 0.0)
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        if last_err is not None:
            return None, False, last_err

        # Receipt was null across retries: check eth_getTransactionByHash to distinguish pending vs not found!
        try:
            tx_obj = await self._rpc("eth_getTransactionByHash", [norm_tx], prefer_non_null=True)
            if isinstance(tx_obj, dict):
                return None, True, None
        except Exception as exc:  # noqa: BLE001
            logger.debug("BSC eth_getTransactionByHash check failed for tx=%s: %s", norm_tx[:14], exc)
        return None, False, None

    @staticmethod
    def _decode_topic_address(topic_hex: str) -> str | None:
        t_clean = (topic_hex or "").strip().lower()
        if t_clean.startswith("0x"):
            t_clean = t_clean[2:]
        if len(t_clean) != 64:
            return None
        return "0x" + t_clean[-40:]

    async def verify_and_activate(
        self,
        *,
        user_id: int,
        sender_wallet: str,
        tx_hash: str,
        months: int | None = None,
        days: int | None = None,
        plan_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> PaymentVerifyOutcome:
        """Verify USDT (BSC) transfer on-chain (no tx age limit, 0.02 USDT tolerance) and activate atomically."""
        uid = int(user_id)
        norm_tx_pre = normalize_tx_hash(tx_hash)

        # Guard against concurrent double-submit races for the same user or tx_hash
        if uid in self._in_flight_users or (norm_tx_pre and norm_tx_pre in self._in_flight_txs):
            return PaymentVerifyOutcome(
                ok=False,
                code="verification_in_progress",
                message_en="Verification is already in progress. Please wait a moment.",
                message_bn="পেমেন্ট যাচাই ইতিমধ্যেই চলছে। অনুগ্রহ করে একটু অপেক্ষা করুন।",
                tx_hash=norm_tx_pre,
            )

        self._in_flight_users.add(uid)
        if norm_tx_pre:
            self._in_flight_txs.add(norm_tx_pre)
        try:
            return await self._verify_and_activate_inner(
                uid=uid,
                sender_wallet=sender_wallet,
                tx_hash=tx_hash,
                months=months,
                days=days,
                plan_id=plan_id,
                now_utc=now_utc,
            )
        finally:
            self._in_flight_users.discard(uid)
            if norm_tx_pre:
                self._in_flight_txs.discard(norm_tx_pre)

    async def _verify_and_activate_inner(
        self,
        *,
        uid: int,
        sender_wallet: str,
        tx_hash: str,
        months: int | None = None,
        days: int | None = None,
        plan_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> PaymentVerifyOutcome:
        if not self._check_rate_limit(uid):
            return PaymentVerifyOutcome(
                ok=False,
                code="rate_limited",
                message_en="Too many verification attempts. Please wait 1 minute and try again.",
                message_bn="অতিরিক্ত যাচাইয়ের চেষ্টা করা হয়েছে। ১ মিনিট অপেক্ষা করে আবার চেষ্টা করুন।",
            )

        norm_sender = normalize_evm_address(sender_wallet)
        if not norm_sender:
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_sender",
                message_en="Invalid sender wallet address. Enter a valid 0x... BSC wallet address (never enter a private key or seed phrase).",
                message_bn="সঠিক Sender ওয়ালেট অ্যাড্রেস দিন (0x... ফরম্যাট)। কখনোই প্রাইভেট কী বা সিড ফ্রেজ দেবেন না।",
            )

        norm_tx = normalize_tx_hash(tx_hash)
        if not norm_tx:
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_tx_hash",
                message_en="Invalid transaction hash. Enter a valid 66-character 0x... BSC transaction ID.",
                message_bn="সঠিক BSC Transaction Hash দিন (0x দিয়ে শুরু ৬৬ অক্ষর)।",
            )

        try:
            quote = await self.subs.quote_subscription(months=months, days=days, plan_id=plan_id)
        except ValueError as exc:
            if "fee_not_configured" in str(exc):
                return PaymentVerifyOutcome(
                    ok=False,
                    code="fee_not_configured",
                    message_en="Monthly subscription fee has not been set by the owner yet. Please check back shortly.",
                    message_bn="ওনার এখনো মাসিক সাবস্ক্রিপশন ফি সেট করেননি। অনুগ্রহ করে একটু পরে আবার চেষ্টা করুন।",
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_duration",
                message_en=str(exc),
                message_bn="সাবস্ক্রিপশনের মেয়াদ ১ মাস থেকে ১ বছরের মধ্যে হতে হবে।",
            )

        required_amount: Decimal = quote["required_amount_decimal"]
        cfg = await self.subs.get_settings(bypass_cache=True)
        owner_wallet = normalize_evm_address(cfg.get("payment_wallet") or "")
        if not owner_wallet:
            return PaymentVerifyOutcome(
                ok=False,
                code="wallet_not_configured",
                message_en="Payment receiving wallet is not configured yet. Please contact Support.",
                message_bn="পেমেন্ট রিসিভিং ওয়ালেট এখনো সেট করা হয়নি। অনুগ্রহ করে সাপোর্টে যোগাযোগ করুন।",
            )

        # Check tx uniqueness BEFORE hitting RPC
        if await self.db.get_payment_by_tx_hash(norm_tx) is not None:
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_already_used",
                message_en="This transaction ID has already been used.",
                message_bn="এই Transaction ID আগেই ব্যবহার করা হয়েছে।",
                tx_hash=norm_tx,
            )

        # 1. Fetch receipt read-only from BSC RPC with fallback & pending retries (never burns tx)
        receipt, is_pending, rpc_err = await self._fetch_receipt_with_retries(norm_tx)
        if rpc_err is not None:
            logger.warning("BSC RPC receipt fetch failed for tx=%s: %s", norm_tx[:14], rpc_err)
            return PaymentVerifyOutcome(
                ok=False,
                code="rpc_error",
                message_en="Could not reach BSC network right now. Please wait a few seconds and try again.",
                message_bn="এই মুহূর্তে BSC নেটওয়ার্কে সংযোগ করা যায়নি। কয়েক সেকেন্ড পর আবার চেষ্টা করুন।",
                tx_hash=norm_tx,
            )

        if not isinstance(receipt, dict):
            if is_pending:
                return PaymentVerifyOutcome(
                    ok=False,
                    code="tx_pending",
                    message_en="Transaction is still confirming on BSC. Wait a few seconds and tap Verify again.",
                    message_bn="Transaction-টি এখনো BSC নেটওয়ার্কে কনফার্ম হচ্ছে। কয়েক সেকেন্ড পর আবার যাচাই করুন।",
                    tx_hash=norm_tx,
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_not_found",
                message_en="Transaction not found on BSC yet. Double-check the TxID, wait a few seconds, and try again.",
                message_bn="BSC নেটওয়ার্কে Transaction এখনো পাওয়া যায়নি। TxID যাচাই করে কয়েক সেকেন্ড পর আবার চেষ্টা করুন।",
                tx_hash=norm_tx,
            )

        # 2. Transaction succeeded?
        status_hex = str(receipt.get("status") or "").lower()
        if status_hex not in ("0x1", "1", "true"):
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_failed_onchain",
                message_en="This transaction failed on-chain (reverted).",
                message_bn="এই Transaction-টি BSC ব্লকচেইনে ব্যর্থ (reverted) হয়েছে।",
                tx_hash=norm_tx,
            )

        # 3. Inspect ERC-20 Transfer logs: official USDT contract, recipient = owner wallet, sender match
        logs = receipt.get("logs") or []
        any_transfer_log = False
        usdt_transfer_logs: list[tuple[str, str, Decimal]] = []

        for lg in logs:
            if not isinstance(lg, dict):
                continue
            topics = lg.get("topics") or []
            if len(topics) < 3 or str(topics[0]).lower() != ERC20_TRANSFER_TOPIC:
                continue
            any_transfer_log = True
            contract_addr = str(lg.get("address") or "").strip().lower()
            if contract_addr != BSC_USDT_CONTRACT:
                continue
            frm = self._decode_topic_address(str(topics[1]))
            to = self._decode_topic_address(str(topics[2]))
            raw_data = str(lg.get("data") or "0x0").strip()
            try:
                raw_int = int(raw_data, 16)
            except ValueError:
                continue
            amt_usdt = Decimal(raw_int) / (Decimal(10) ** BSC_USDT_DECIMALS)
            if frm and to:
                usdt_transfer_logs.append((frm, to, amt_usdt))

        if not usdt_transfer_logs:
            if any_transfer_log:
                return PaymentVerifyOutcome(
                    ok=False,
                    code="wrong_contract",
                    message_en="Wrong token contract. Only official USDT (BEP-20 BSC) is accepted.",
                    message_bn="ভুল টোকেন কন্ট্রাক্ট। শুধুমাত্র অফিসিয়াল USDT (BEP-20 BSC) গ্রহণযোগ্য।",
                    tx_hash=norm_tx,
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="no_usdt_transfer",
                message_en="No USDT (BSC) transfer found in this transaction.",
                message_bn="এই Transaction-এ কোনো USDT (BSC) ট্রান্সফার পাওয়া যায়নি।",
                tx_hash=norm_tx,
            )

        to_owner_logs = [(f, t_addr, amt) for (f, t_addr, amt) in usdt_transfer_logs if t_addr == owner_wallet]
        if not to_owner_logs:
            return PaymentVerifyOutcome(
                ok=False,
                code="wrong_recipient",
                message_en="USDT was not sent to the official BME receiving wallet address.",
                message_bn="USDT অফিসিয়াল BME রিসিভিং ওয়ালেট অ্যাড্রেসে পাঠানো হয়নি।",
                tx_hash=norm_tx,
            )

        matching_logs = [(f, t_addr, amt) for (f, t_addr, amt) in to_owner_logs if f == norm_sender]
        if not matching_logs:
            return PaymentVerifyOutcome(
                ok=False,
                code="wrong_sender",
                message_en="Sender wallet address does not match the on-chain USDT transfer sender.",
                message_bn="আপনার দেওয়া Sender ওয়ালেট অ্যাড্রেস ব্লকচেইনের ট্রান্সফারের সাথে মেলেনি।",
                tx_hash=norm_tx,
            )

        received_amount = sum((amt for _, _, amt in matching_logs), Decimal("0"))

        # 4. Exact Decimal amount check with 0.02 USDT tolerance (received >= required - 0.02)
        min_acceptable = required_amount - PAYMENT_AMOUNT_TOLERANCE_USDT
        if received_amount < min_acceptable:
            short_by = (required_amount - received_amount).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            req_s = format_usdt_precise(required_amount)
            rec_s = format_usdt_precise(received_amount)
            sh_s = format_usdt_precise(short_by)
            return PaymentVerifyOutcome(
                ok=False,
                code="underpaid",
                message_en=f"Amount too low: received {rec_s} USDT, required {req_s} USDT (short by {sh_s} USDT).",
                message_bn=f"টাকার পরিমাণ কম হয়েছে: পেয়েছি {rec_s} USDT, প্রয়োজন {req_s} USDT (কম আছে {sh_s} USDT)।",
                required_amount=required_amount,
                received_amount=received_amount,
                short_by=short_by,
                tx_hash=norm_tx,
            )

        # 5. Best-effort block number & timestamp metadata (NO age limit — any unused valid tx is approved!)
        block_num_hex = receipt.get("blockNumber")
        block_num: int | None = None
        tx_timestamp: datetime | None = None
        if block_num_hex:
            try:
                block_num = int(str(block_num_hex), 16)
            except ValueError:
                block_num = None
            try:
                block = await self._rpc("eth_getBlockByNumber", [str(block_num_hex), False])
                if isinstance(block, dict) and block.get("timestamp"):
                    ts_int = int(str(block["timestamp"]), 16)
                    tx_timestamp = datetime.fromtimestamp(ts_int, tz=timezone.utc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Optional BSC block timestamp metadata unavailable for tx=%s: %s", norm_tx[:14], exc)

        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

        # 6. Atomic DB insert (unique tx_hash) + subscription activation/renewal
        overpaid_by = (
            (received_amount - required_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if received_amount > required_amount
            else Decimal("0")
        )
        pay_status = "overpaid" if overpaid_by > 0 else "verified"
        existing_sub = await self.subs.get_subscription(uid, bypass_cache=True)
        starts_at, expires_at, _ = self.subs.compute_new_window(
            existing_sub, days=quote["days"], now_utc=now_dt
        )

        try:
            pay_row, sub_row = await self.db.record_payment_and_activate_subscription(
                tx_hash=norm_tx,
                user_id=uid,
                plan=quote["plan"],
                plan_months=quote["months"],
                days_granted=quote["days"],
                required_amount=required_amount,
                amount=received_amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                sender=norm_sender,
                recipient=owner_wallet,
                token_contract=BSC_USDT_CONTRACT,
                block_number=block_num,
                tx_timestamp=tx_timestamp,
                payment_status=pay_status,
                starts_at=starts_at,
                expires_at=expires_at,
            )
        except ValueError as exc:
            if "tx_already_used" in str(exc):
                return PaymentVerifyOutcome(
                    ok=False,
                    code="tx_already_used",
                    message_en="This transaction ID has already been used.",
                    message_bn="এই Transaction ID আগেই ব্যবহার করা হয়েছে।",
                    tx_hash=norm_tx,
                )
            raise

        self.subs.invalidate_user(uid)
        await self.subs.notify_payment_activated(
            uid,
            days_granted=quote["days"],
            expires_at=expires_at,
            overpaid_by=overpaid_by if overpaid_by > 0 else None,
        )

        exp_en = format_dhaka_event_datetime(expires_at, "en")
        exp_bn = format_dhaka_event_datetime(expires_at, "bn")
        over_en = (
            f" Note: extra {format_usdt_decimal(overpaid_by)} USDT is not automatically refunded (contact Support)."
            if overpaid_by > 0
            else ""
        )
        over_bn = (
            f" নোট: অতিরিক্ত {format_usdt_decimal(overpaid_by)} USDT স্বয়ংক্রিয়ভাবে রিফান্ড হয় না (সাপোর্টে যোগাযোগ করুন)।"
            if overpaid_by > 0
            else ""
        )
        return PaymentVerifyOutcome(
            ok=True,
            code="activated",
            message_en=f"Payment verified! Premium active for {quote['days']} days (expires {exp_en} Dhaka).{over_en}",
            message_bn=f"পেমেন্ট সফলভাবে যাচাই হয়েছে! {quote['days']} দিনের প্রিমিয়াম চালু হয়েছে (মেয়াদ {exp_bn} Dhaka)।{over_bn}",
            required_amount=required_amount,
            received_amount=received_amount,
            overpaid_by=overpaid_by if overpaid_by > 0 else None,
            days_granted=quote["days"],
            expires_at=expires_at,
            tx_hash=norm_tx,
            payment=pay_row,
            subscription=sub_row,
        )
