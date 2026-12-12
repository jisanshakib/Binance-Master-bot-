"""Security utilities: rate limiting, input sanitization, and official Binance URL allowlisting."""

from __future__ import annotations

import ipaddress
import re
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

# Control characters except newline (\n) and tab (\t)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Allowed official Binance domains (apex + official subdomains only)
OFFICIAL_BINANCE_APEX = "binance.com"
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

        # Prevent unbounded memory growth on long-running workers
        if len(self._buckets) > self.max_tracked_users and user_id not in self._buckets:
            self._prune(cutoff)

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
