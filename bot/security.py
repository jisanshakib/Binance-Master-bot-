"""Security utilities: rate limiting, input sanitization, and official Binance URL allowlisting."""

from __future__ import annotations

import ipaddress
import logging
import re
import time
from collections import defaultdict, deque
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Control characters except newline (\n) and tab (\t)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Allowed official Binance domains (apex + official subdomains only)
OFFICIAL_BINANCE_APEX = "binance.com"
# Official Binance public market-data mirror (read-only Spot ticker only, no API key)
OFFICIAL_BINANCE_MARKET_DATA_HOSTS = frozenset({"data-api.binance.vision"})
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def is_official_binance_host(hostname: str | None) -> bool:
    """Allow binance.com, www.binance.com, web3.binance.com, and official *.binance.com subdomains."""
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    if not host or len(host) > 253:
        return False
    # Reject raw IP literals
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host != OFFICIAL_BINANCE_APEX and not host.endswith("." + OFFICIAL_BINANCE_APEX):
        return False
    labels = host.split(".")
    return all(_HOSTNAME_LABEL_RE.match(lbl) is not None for lbl in labels)


def is_official_binance_fetch_host(hostname: str | None) -> bool:
    """Allow *.binance.com plus official Binance public market-data mirror (data-api.binance.vision)."""
    if is_official_binance_host(hostname):
        return True
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    return host in OFFICIAL_BINANCE_MARKET_DATA_HOSTS


def is_safe_official_binance_url(url: str | None) -> bool:
    """Strict HTTPS-only official Binance URL check (blocks SSRF, userinfo, non-Binance hosts)."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if len(cleaned) > 1024 or any(c.isspace() for c in cleaned):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        return False
    # Reject user:pass@host tricks
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.port not in (None, 443):
        return False
    if not is_official_binance_host(parsed.hostname):
        return False
    return bool(parsed.path and parsed.path != "/")


def sanitize_text(
    text: str | None,
    *,
    max_length: int = 1000,
    allow_newlines: bool = True,
) -> str:
    """Strip control characters and enforce maximum length on user/admin text inputs."""
    if not text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", str(text))
    if not allow_newlines:
        cleaned = cleaned.replace("\r", " ").replace("\n", " ")
    else:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


class RateLimiter:
    """Lightweight per-user sliding-window flood limiter for button taps & messages."""

    def __init__(
        self,
        max_actions: int = 10,
        window_seconds: float = 10.0,
        max_tracked_users: int = 10_000,
    ) -> None:
        self.max_actions = max_actions
        self.window_seconds = window_seconds
        self.max_tracked_users = max_tracked_users
        self._buckets: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int, now: float | None = None) -> bool:
        """Return True if action is permitted; False if user exceeded rate limit."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds

        # Prevent unbounded memory growth on long-running workers (hard upper bound)
        if len(self._buckets) >= self.max_tracked_users and user_id not in self._buckets:
            self._prune(cutoff)
            if len(self._buckets) >= self.max_tracked_users:
                # All entries are currently active within window: evict oldest tracked keys
                drop_count = max(1, len(self._buckets) - self.max_tracked_users + 1)
                for old_uid in list(self._buckets.keys())[:drop_count]:
                    self._buckets.pop(old_uid, None)

        q = self._buckets[user_id]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.max_actions:
            return False
        q.append(ts)
        return True

    def _prune(self, cutoff: float) -> None:
        stale = [uid for uid, q in self._buckets.items() if not q or q[-1] <= cutoff]
        for uid in stale:
            del self._buckets[uid]


def get_configured_owner_id(context: Any) -> int | None:
    """Return configured OWNER_TELEGRAM_ID as int from settings (source of truth), or None if unset."""
    bot_data = getattr(context, "bot_data", None)
    if not isinstance(bot_data, dict):
        return None
    settings = bot_data.get("settings")
    if settings is not None and getattr(settings, "owner_telegram_id", None) is not None:
        try:
            oid = int(settings.owner_telegram_id)
            return oid if oid > 0 else None
        except (TypeError, ValueError):
            return None
    raw_override = bot_data.get("owner_telegram_id")
    if raw_override is not None:
        try:
            oid = int(raw_override)
            return oid if oid > 0 else None
        except (TypeError, ValueError):
            return None
    return None


async def resolve_user_role(context: Any, user_id: int | str) -> str:
    """Resolve user role server-side on every request: 'owner' | 'admin' | 'public'.

    Strict order:
    1. Configured env OWNER_TELEGRAM_ID (compared strictly as int) ALWAYS resolves to 'owner'
       first — never depends on a DB row in `admins` existing.
    2. Live DB `admins` lookup (never cached) resolves appointed 'admin' (or DB-seeded 'owner'
       when settings is not injected in tests).
    3. Everyone else resolves to 'public'.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return "public"

    bot_data = getattr(context, "bot_data", None) or {}
    db = bot_data.get("db")
    error_log = bot_data.get("error_log")

    # 1. Owner env ID is ALWAYS authoritative (checked first as int)
    configured_owner = get_configured_owner_id(context)
    if configured_owner is not None and uid == configured_owner:
        # Best-effort heal of DB admins row if missing (never blocks owner access!)
        if db is not None:
            try:
                adm = await db.get_admin(uid)
                if not adm or adm.get("role") != "owner":
                    await db.ensure_owner(uid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Owner DB row verification failed (env owner still honored): %s", type(exc).__name__)
                if error_log is not None:
                    try:
                        await error_log.log(
                            severity="ERROR",
                            component="admin",
                            error_type="OwnerRoleDbSyncError",
                            message=f"Failed verifying owner row in DB ({type(exc).__name__}); env owner ID still honored.",
                            exc=exc,
                            bot_action="granted owner role from env owner ID",
                        )
                    except Exception:  # noqa: BLE001
                        pass
        return "owner"

    # 2. Live DB check for appointed admins (or test-only DB owner when settings not injected)
    if db is not None:
        try:
            adm = await db.get_admin(uid)
            if adm:
                role = str(adm.get("role") or "").lower()
                if role == "owner":
                    # Only trust DB 'owner' if no conflicting env owner ID is configured
                    if configured_owner is None:
                        return "owner"
                    return "admin"
                if role == "admin":
                    return "admin"
        except Exception as exc:  # noqa: BLE001
            logger.warning("Admin role DB lookup failed: %s", type(exc).__name__)
            if error_log is not None:
                try:
                    await error_log.log(
                        severity="ERROR",
                        component="admin",
                        error_type="RoleResolutionDbError",
                        message=f"DB role lookup failed ({type(exc).__name__}).",
                        exc=exc,
                        bot_action="defaulted non-owner lookup to public",
                    )
                except Exception:  # noqa: BLE001
                    pass

    return "public"


async def invalidate_role_session(db: Any, cache: Any | None, user_id: int) -> None:
    """Clear a user's stored ReplyKeyboard session when their role changes (appoint/remove)."""
    if cache is not None:
        cache.invalidate_session(int(user_id))
    if db is not None and hasattr(db, "delete_user_session"):
        try:
            await db.delete_user_session(int(user_id))
        except Exception:  # noqa: BLE001
            pass
