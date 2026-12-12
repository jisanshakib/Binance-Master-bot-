"""Configuration loader and validator (fail-fast) + log secret redaction."""

from __future__ import annotations

import logging
import os
import re
from typing import Iterable
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    """Validated application settings loaded from environment variables."""

    bot_token: str = Field(..., min_length=10)
    owner_telegram_id: int = Field(..., gt=0)
    database_url: str = Field(..., min_length=10)
    eth_rpc_url: str = Field(default="")
    bsc_rpc_url: str = Field(default="")
    tz: str = Field(default="Asia/Dhaka")
    log_level: str = Field(default="INFO")

    # Polling intervals (seconds) — §5.2
    announcement_poll_seconds: int = Field(default=60, ge=15)
    alpha_poll_seconds: int = Field(default=60, ge=15)
    leaderboard_poll_seconds: int = Field(default=300, ge=30)
    defi_onchain_poll_seconds: int = Field(default=900, ge=60)
    web3_poll_seconds: int = Field(default=600, ge=60)
    heartbeat_seconds: int = Field(default=300, ge=30)

    # DB pool sizing — §8 (small direct pool for single long-running worker)
    db_pool_min: int = Field(default=1, ge=1, le=5)
    db_pool_max: int = Field(default=5, ge=1, le=10)
    db_statement_timeout_ms: int = Field(default=30_000, ge=1000)

    @field_validator("database_url")
    @classmethod
    def validate_direct_supabase_url(cls, value: str) -> str:
        parsed = urlparse(value.strip())
        if parsed.scheme not in ("postgres", "postgresql"):
            raise ValueError(
                "DATABASE_URL must start with postgres:// or postgresql://"
            )
        host = (parsed.hostname or "").lower()
        port = parsed.port or 5432

        if "pooler.supabase.com" in host or port == 6543:
            raise ValueError(
                "DATABASE_URL must be a Supabase DIRECT connection "
                "(db.<project-ref>.supabase.co, port 5432, sslmode=require). "
                "Pooler URLs (*.pooler.supabase.com) and port 6543 are forbidden."
            )

        if host.endswith(".supabase.co"):
            qs = parse_qs(parsed.query)
            sslmode = (qs.get("sslmode") or [""])[0].lower()
            if sslmode != "require":
                raise ValueError(
                    "Supabase DIRECT DATABASE_URL must include sslmode=require "
                    "(e.g., postgres://postgres:<pw>@db.<ref>.supabase.co:5432/postgres?sslmode=require)."
                )
        return value.strip()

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

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        lvl = (value or "INFO").strip().upper()
        if lvl not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError(f"Unsupported LOG_LEVEL: {value}")
        return lvl

    def secrets_for_redaction(self) -> list[str]:
        """Return raw secret strings that must never appear in logs."""
        items: list[str] = [self.bot_token, self.database_url]
        for url in (self.eth_rpc_url, self.bsc_rpc_url):
            if url:
                items.append(url)
                parsed = urlparse(url)
                # Also redact the API key path segment (e.g. /v2/<key>)
                for part in parsed.path.split("/"):
                    if len(part) >= 16:
                        items.append(part)
        # Also redact DB password component if present
        parsed_db = urlparse(self.database_url)
        if parsed_db.password:
            items.append(parsed_db.password)
        return [s for s in items if s]


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips BOT_TOKEN, DATABASE_URL, and RPC keys."""

    _TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{25,}\b")

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def _redact(self, text: str) -> str:
        out = text
        for secret in self._secrets:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        out = self._TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", out)
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redact(str(v)) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(str(a)) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


def configure_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure structured logging with secret redaction across all handlers."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    redactor = SecretRedactingFilter(secrets)

    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            handler.setFormatter(formatter)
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

    return Settings(
        bot_token=os.environ["BOT_TOKEN"].strip(),
        owner_telegram_id=int(os.environ["OWNER_TELEGRAM_ID"].strip()),
        database_url=os.environ["DATABASE_URL"].strip(),
        eth_rpc_url=os.getenv("ETH_RPC_URL", "").strip(),
        bsc_rpc_url=os.getenv("BSC_RPC_URL", "").strip(),
        tz=os.getenv("TZ", "Asia/Dhaka").strip() or "Asia/Dhaka",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip() or "INFO",
    )
