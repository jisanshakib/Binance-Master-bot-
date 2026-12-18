"""Configuration loader and validator (fail-fast) + log secret redaction."""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

BOT_VERSION = "2.2.2"
WEBAPP_BUILD_DATE = "2026-12-18"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_LEADERBOARD_PROBE_SECONDS = 300
MIN_LEADERBOARD_PROBE_SECONDS = 120
EVENT_RETENTION_DAYS = 20

# Explicit Telegram HTTPXRequest timeouts & pool sizing (v2.1.5): avoid PTB 5s timeout failures under load
TELEGRAM_CONNECT_TIMEOUT = 8.0
TELEGRAM_READ_TIMEOUT = 10.0
TELEGRAM_WRITE_TIMEOUT = 10.0
TELEGRAM_POOL_TIMEOUT = 5.0
TELEGRAM_CONNECTION_POOL_SIZE = 32
TELEGRAM_GET_UPDATES_READ_TIMEOUT = 20.0
TELEGRAM_GET_UPDATES_POOL_SIZE = 4
CONCURRENT_UPDATES_WORKER_LIMIT = 10

# Telegram bootstrap retry backoff schedule (seconds) & prolonged failure threshold.
TELEGRAM_BOOTSTRAP_BACKOFF_STEPS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0, 120.0)
TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS = 120.0
TELEGRAM_BOOTSTRAP_BACKOFF_JITTER_RATIO = 0.20
TELEGRAM_BOOTSTRAP_PROLONGED_FAILURE_SECONDS = 300.0  # >5 min triggers error_log + owner alert once connected


def parse_bool_env(raw: Any, *, default: bool = True) -> bool:
    """Parse common boolean env var strings ('true'/'1'/'yes'/'on' vs 'false'/'0'/'no'/'off')."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if not s:
        return default
    if s in ("0", "false", "no", "off", "n"):
        return False
    if s in ("1", "true", "yes", "on", "y"):
        return True
    return default


def parse_owner_telegram_id(raw: Any) -> int:
    """Parse OWNER_TELEGRAM_ID safely (strips whitespace & quotes, rejects non-numeric/<=0, never leaks ID)."""
    if isinstance(raw, bool):
        raise ValueError("OWNER_TELEGRAM_ID must be a positive integer.")
    if isinstance(raw, int):
        if raw <= 0:
            raise ValueError("OWNER_TELEGRAM_ID must be a positive integer.")
        return raw
    if raw is None:
        raise ValueError("OWNER_TELEGRAM_ID is required and must be a positive integer.")
    cleaned = str(raw).strip().strip('"').strip("'").strip()
    if not cleaned or not cleaned.isdigit():
        raise ValueError(
            "OWNER_TELEGRAM_ID must be a numeric Telegram user ID (digits only, no letters or symbols)."
        )
    val = int(cleaned)
    if val <= 0:
        raise ValueError("OWNER_TELEGRAM_ID must be a positive integer.")
    return val


class Settings(BaseModel):
    """Validated application settings loaded from environment variables."""

    bot_token: str = Field(..., min_length=10)
    owner_telegram_id: int = Field(..., gt=0)
    database_url: str = Field(..., min_length=10)
    eth_rpc_url: str = Field(default="")
    bsc_rpc_url: str = Field(default="")
    gemini_api_key: str = Field(default="")
    gemini_api_key_1: str = Field(default="")
    gemini_api_key_2: str = Field(default="")
    gemini_api_key_3: str = Field(default="")
    gemini_api_key_4: str = Field(default="")
    gemini_api_key_5: str = Field(default="")
    gemini_model: str = Field(default=DEFAULT_GEMINI_MODEL)
    coingecko_api_key: str = Field(default="")
    coingecko_api_key_1: str = Field(default="")
    coingecko_api_key_2: str = Field(default="")
    coingecko_api_key_3: str = Field(default="")
    backers_provider_api_key: str = Field(default="")
    unlocks_provider_api_key: str = Field(default="")
    upcoming_provider_api_key: str = Field(default="")
    tz: str = Field(default="Asia/Dhaka")
    log_level: str = Field(default="INFO")
    single_screen_enabled: bool = Field(default=True)
    premium_enabled: bool = Field(default=False)
    webapp_url: str = Field(default="")

    @field_validator("owner_telegram_id", mode="before")
    @classmethod
    def validate_owner_id(cls, value: Any) -> int:
        return parse_owner_telegram_id(value)

    # Polling intervals (seconds) — 5-minute light probe (pageSize=10), full fetch only on signal
    announcement_poll_seconds: int = Field(default=60, ge=15)
    alpha_poll_seconds: int = Field(default=60, ge=15)
    leaderboard_probe_seconds: int = Field(
        default=DEFAULT_LEADERBOARD_PROBE_SECONDS, ge=MIN_LEADERBOARD_PROBE_SECONDS
    )
    legacy_leaderboard_poll_env_value: str | None = Field(default=None)
    defi_onchain_poll_seconds: int = Field(default=900, ge=60)
    web3_poll_seconds: int = Field(default=600, ge=60)
    alerts_poll_seconds: int = Field(default=60, ge=15)
    whale_poll_seconds: int = Field(default=30, ge=15)
    heartbeat_seconds: int = Field(default=300, ge=30)

    @field_validator("leaderboard_probe_seconds", mode="before")
    @classmethod
    def enforce_min_leaderboard_probe_seconds(cls, value: Any) -> int:
        """Enforce sane minimum (>=120s) so nobody configures hammering by accident."""
        if value is None or value == "":
            return DEFAULT_LEADERBOARD_PROBE_SECONDS
        try:
            parsed = int(str(value).strip())
        except (TypeError, ValueError):
            return DEFAULT_LEADERBOARD_PROBE_SECONDS
        if parsed < MIN_LEADERBOARD_PROBE_SECONDS:
            logging.getLogger(__name__).warning(
                "LEADERBOARD_PROBE_SECONDS=%d is below minimum %ds; clamping to %ds",
                parsed,
                MIN_LEADERBOARD_PROBE_SECONDS,
                MIN_LEADERBOARD_PROBE_SECONDS,
            )
            return MIN_LEADERBOARD_PROBE_SECONDS
        return parsed

    # DB pool sizing — single Render/Railway worker behind Supabase Transaction Pooler:
    # min=1 keeps 1 warm client slot; max=5 bounds concurrent queries (3 bounded
    # background checkers + Telegram update handlers + health probe) well under
    # Supabase pooler limits while keeping memory/socket overhead tiny.
    db_pool_min: int = Field(default=1, ge=1, le=5)
    db_pool_max: int = Field(default=5, ge=1, le=10)
    db_statement_timeout_ms: int = Field(default=30_000, ge=1000)

    @field_validator("database_url")
    @classmethod
    def validate_supabase_database_url(cls, value: str) -> str:
        """Accept Supabase Transaction Pooler (recommended on Render), plus Session Pooler and Direct fallbacks.

        Never includes passwords or the full URL in error messages.
        """
        cleaned = (value or "").strip()
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("postgres", "postgresql"):
            raise ValueError(
                "DATABASE_URL must start with postgres:// or postgresql://"
            )

        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(
                "DATABASE_URL has an invalid port or unencoded special characters in credentials."
            ) from exc

        host = (parsed.hostname or "").lower()
        username = parsed.username or ""
        effective_port = port if port is not None else 5432

        qs = parse_qs(parsed.query)
        sslmode = (qs.get("sslmode") or [""])[0].lower()
        if sslmode not in ("require", "verify-ca", "verify-full"):
            raise ValueError(
                "DATABASE_URL must include ?sslmode=require for encrypted Supabase connections."
            )

        # 1. Supabase Pooler host: Transaction Pooler (:6543, recommended) or Session Pooler (:5432, fallback)
        if host.endswith(".pooler.supabase.com") and len(host) > len(".pooler.supabase.com"):
            if effective_port not in (6543, 5432):
                raise ValueError(
                    "Supabase pooler DATABASE_URL must use port 6543 (transaction pooler, recommended) "
                    "or port 5432 (session pooler fallback)."
                )
            if not re.match(r"^postgres\.[A-Za-z0-9_-]+$", username):
                raise ValueError(
                    "Supabase pooler DATABASE_URL username must be 'postgres.<project-ref>' (containing a dot)."
                )
            return cleaned

        # 2. Supabase Direct host fallback (IPv6-only on Supabase, port 5432)
        if host.startswith("db.") and host.endswith(".supabase.co") and len(host) > len("db..supabase.co"):
            if effective_port != 5432:
                raise ValueError(
                    "Supabase direct DATABASE_URL (db.<project-ref>.supabase.co) must use port 5432."
                )
            if not username or "." in username:
                raise ValueError(
                    "Supabase direct DATABASE_URL username must be 'postgres' (without a dot)."
                )
            return cleaned

        raise ValueError(
            "DATABASE_URL must use a supported Supabase host: "
            "Transaction pooler (*.pooler.supabase.com:6543, recommended on Render), "
            "Session pooler (*.pooler.supabase.com:5432), or "
            "Direct (db.<project-ref>.supabase.co:5432), with ?sslmode=require."
        )

    @property
    def db_connection_mode(self) -> str:
        parsed = urlparse(self.database_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port or 5432
        if host.endswith(".pooler.supabase.com"):
            return "transaction_pooler" if port == 6543 else "session_pooler"
        return "direct"

    def safe_db_target(self) -> str:
        """Secret-free description of the DB host, port, and pooling mode for logs."""
        parsed = urlparse(self.database_url)
        host = (parsed.hostname or "unknown").lower()
        port = parsed.port or 5432
        return f"{host}:{port} ({self.db_connection_mode})"

    @field_validator("eth_rpc_url", "bsc_rpc_url")
    @classmethod
    def validate_rpc_url(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            return ""
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("RPC URL must be a valid http(s) URL")
        return cleaned

    @field_validator("webapp_url")
    @classmethod
    def validate_webapp_url(cls, value: str) -> str:
        cleaned = (value or "").strip().rstrip("/")
        if not cleaned:
            return ""
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError("WEBAPP_URL must be a valid https:// URL")
        return cleaned

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        lvl = (value or "INFO").strip().upper()
        if lvl not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError(f"Unsupported LOG_LEVEL: {value}")
        return lvl

    @model_validator(mode="after")
    def validate_pool_bounds(self) -> Settings:
        if self.db_pool_min > self.db_pool_max:
            raise ValueError("db_pool_min must be <= db_pool_max")
        return self

    def coingecko_key_slots(self) -> dict[int, str]:
        """Return configured CoinGecko key slots {1..3} without exposing keys in logs."""
        slots: dict[int, str] = {}
        k1 = (self.coingecko_api_key_1 or self.coingecko_api_key or "").strip()
        k2 = (self.coingecko_api_key_2 or "").strip()
        k3 = (self.coingecko_api_key_3 or "").strip()
        if k1:
            slots[1] = k1
        if k2:
            slots[2] = k2
        if k3:
            slots[3] = k3
        return slots

    def gemini_api_key_slots(self) -> dict[int, str]:
        """Return configured Gemini Flash-Lite key slots {1..5} without exposing keys in logs.

        Precedence per Section 9.2: GEMINI_API_KEY_1 overrides legacy GEMINI_API_KEY in slot 1;
        if GEMINI_API_KEY_1 is unset, GEMINI_API_KEY acts as slot 1 so existing deploys stay unbroken.
        Quota note (Section 9.3): Gemini limits apply per Google Cloud PROJECT, not per key string.
        """
        slots: dict[int, str] = {}
        k1 = (self.gemini_api_key_1 or self.gemini_api_key or "").strip()
        if k1:
            slots[1] = k1
        for idx, val in (
            (2, self.gemini_api_key_2),
            (3, self.gemini_api_key_3),
            (4, self.gemini_api_key_4),
            (5, self.gemini_api_key_5),
        ):
            cleaned = (val or "").strip()
            if cleaned:
                slots[idx] = cleaned
        return slots

    def secrets_for_redaction(self) -> list[str]:
        """Return raw secret strings that must never appear in logs or exports."""
        items: list[str] = [self.bot_token, self.database_url]
        for secret_val in (
            self.gemini_api_key,
            self.gemini_api_key_1,
            self.gemini_api_key_2,
            self.gemini_api_key_3,
            self.gemini_api_key_4,
            self.gemini_api_key_5,
            self.coingecko_api_key,
            self.coingecko_api_key_1,
            self.coingecko_api_key_2,
            self.coingecko_api_key_3,
            self.backers_provider_api_key,
            self.unlocks_provider_api_key,
            self.upcoming_provider_api_key,
        ):
            if secret_val:
                items.append(secret_val)
        for url in (self.eth_rpc_url, self.bsc_rpc_url):
            if url:
                items.append(url)
                parsed = urlparse(url)
                # Redact API key path segments (e.g. /v2/<key>) and query param values (?apikey=...)
                for part in parsed.path.split("/"):
                    if len(part) >= 12:
                        items.append(part)
                for vals in parse_qs(parsed.query).values():
                    for val in vals:
                        if len(val) >= 8:
                            items.append(val)
        # Redact both raw (percent-encoded) and decoded DB password components
        parsed_db = urlparse(self.database_url)
        if parsed_db.password:
            items.append(parsed_db.password)
            decoded_pw = unquote(parsed_db.password)
            if decoded_pw and decoded_pw != parsed_db.password:
                items.append(decoded_pw)
        return [s for s in items if s]


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips BOT_TOKEN, DATABASE_URL, RPC keys, API keys, and tracebacks."""

    _TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{25,}\b")
    _DB_URI_RE = re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s/]+)(@)")
    _GEMINI_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
    _COINGECKO_KEY_RE = re.compile(r"\bCG-[0-9A-Za-z_-]{16,}\b")
    _BEARER_RE = re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9._~+/-]{12,}=*)")
    _KV_SECRET_RE = re.compile(
        r"""(?i)(["']?\b(?:password|passwd|pwd|secret|api[_-]?key|x-cg-demo-api-key|access[_-]?token|bot[_-]?token|gemini[_-]?api[_-]?key|private[_-]?key|seed[_-]?phrase|token)\b["']?\s*[=:]\s*["']?)([^\s,;\"'&}\]]+)"""
    )

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def _redact(self, text: str) -> str:
        out = text
        for secret in self._secrets:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        out = self._TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", out)
        out = self._DB_URI_RE.sub(r"\1[REDACTED]\3", out)
        out = self._GEMINI_KEY_RE.sub("[REDACTED_API_KEY]", out)
        out = self._COINGECKO_KEY_RE.sub("[REDACTED_CG_KEY]", out)
        out = self._BEARER_RE.sub(r"\1[REDACTED]", out)
        out = self._KV_SECRET_RE.sub(r"\1[REDACTED]", out)
        return out

    def _redact_arg(self, arg: Any) -> Any:
        if isinstance(arg, str):
            return self._redact(arg)
        if isinstance(arg, BaseException):
            return self._redact(str(arg))
        if isinstance(arg, (int, float, bool)) or arg is None:
            return arg
        return self._redact(str(arg))

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        else:
            record.msg = self._redact(str(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._redact_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._redact_arg(a) for a in record.args)
            else:
                record.args = self._redact_arg(record.args)
        if record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        return True


class _RedactingUTCFormatter(logging.Formatter):
    """UTC formatter (`Z` suffix = real UTC via time.gmtime) that redacts final lines including tracebacks."""

    converter = time.gmtime  # type: ignore[assignment]

    def __init__(self, fmt: str, datefmt: str, redactor: SecretRedactingFilter) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor._redact(super().format(record))


def configure_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure structured UTC logging with secret redaction across all handlers."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    redactor = SecretRedactingFilter(secrets)
    formatter = _RedactingUTCFormatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
        redactor=redactor,
    )

    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            handler.setFormatter(formatter)
            # Deduplicate any previously attached SecretRedactingFilter
            handler.filters = [
                f for f in handler.filters if not isinstance(f, SecretRedactingFilter)
            ]
            handler.addFilter(redactor)

    # Silence noisy httpx/httpcore URL logging that could contain bot token or RPC keys
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def load_settings(env_file: str | None = ".env") -> Settings:
    """Load and validate required environment variables; fail fast if invalid."""
    if env_file and os.path.exists(env_file):
        load_dotenv(env_file, override=False)

    missing: list[str] = []
    for key in ("BOT_TOKEN", "OWNER_TELEGRAM_ID", "DATABASE_URL"):
        if not os.getenv(key, "").strip():
            missing.append(key)
    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Set them in .env or your Render/Railway service environment."
        )

    try:
        owner_id = parse_owner_telegram_id(os.environ["OWNER_TELEGRAM_ID"])
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    lb_probe_raw = os.getenv("LEADERBOARD_PROBE_SECONDS", "").strip()
    legacy_poll_raw = os.getenv("LEADERBOARD_POLL_SECONDS", "").strip() or None
    if lb_probe_raw:
        try:
            lb_probe = int(lb_probe_raw)
        except ValueError:
            lb_probe = DEFAULT_LEADERBOARD_PROBE_SECONDS
    else:
        lb_probe = DEFAULT_LEADERBOARD_PROBE_SECONDS
    if legacy_poll_raw:
        logging.getLogger(__name__).warning(
            "Legacy env var LEADERBOARD_POLL_SECONDS=%s is deprecated and IGNORED; "
            "remove it from your environment. Effective light probe interval: %ds "
            "(override with LEADERBOARD_PROBE_SECONDS).",
            legacy_poll_raw,
            max(lb_probe, MIN_LEADERBOARD_PROBE_SECONDS),
        )
    if lb_probe < MIN_LEADERBOARD_PROBE_SECONDS:
        logging.getLogger(__name__).warning(
            "LEADERBOARD_PROBE_SECONDS=%d is below minimum %ds; clamping to %ds",
            lb_probe,
            MIN_LEADERBOARD_PROBE_SECONDS,
            MIN_LEADERBOARD_PROBE_SECONDS,
        )
        lb_probe = MIN_LEADERBOARD_PROBE_SECONDS

    return Settings(
        bot_token=os.environ["BOT_TOKEN"].strip(),
        owner_telegram_id=owner_id,
        database_url=os.environ["DATABASE_URL"].strip(),
        eth_rpc_url=os.getenv("ETH_RPC_URL", "").strip(),
        bsc_rpc_url=os.getenv("BSC_RPC_URL", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_api_key_1=os.getenv("GEMINI_API_KEY_1", "").strip(),
        gemini_api_key_2=os.getenv("GEMINI_API_KEY_2", "").strip(),
        gemini_api_key_3=os.getenv("GEMINI_API_KEY_3", "").strip(),
        gemini_api_key_4=os.getenv("GEMINI_API_KEY_4", "").strip(),
        gemini_api_key_5=os.getenv("GEMINI_API_KEY_5", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL,
        coingecko_api_key=os.getenv("COINGECKO_API_KEY", "").strip(),
        coingecko_api_key_1=os.getenv("COINGECKO_API_KEY_1", "").strip(),
        coingecko_api_key_2=os.getenv("COINGECKO_API_KEY_2", "").strip(),
        coingecko_api_key_3=os.getenv("COINGECKO_API_KEY_3", "").strip(),
        backers_provider_api_key=os.getenv("BACKERS_PROVIDER_API_KEY", "").strip(),
        unlocks_provider_api_key=os.getenv("UNLOCKS_PROVIDER_API_KEY", "").strip(),
        upcoming_provider_api_key=os.getenv("UPCOMING_PROVIDER_API_KEY", "").strip(),
        leaderboard_probe_seconds=lb_probe,
        legacy_leaderboard_poll_env_value=legacy_poll_raw,
        tz=os.getenv("TZ", "Asia/Dhaka").strip() or "Asia/Dhaka",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip() or "INFO",
        single_screen_enabled=parse_bool_env(os.getenv("SINGLE_SCREEN_ENABLED"), default=True),
        premium_enabled=parse_bool_env(os.getenv("PREMIUM_ENABLED"), default=False),
        webapp_url=os.getenv("WEBAPP_URL", "").strip(),
    )
