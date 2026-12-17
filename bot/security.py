"""Security utilities: rate limiting, input sanitization, and official Binance URL allowlisting."""

from __future__ import annotations

import ipaddress
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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
    raw = hostname.strip().lower()
    host = raw[:-1] if raw.endswith(".") else raw
    if not host or host.endswith(".") or len(host) > 253:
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
    raw = hostname.strip().lower()
    host = raw[:-1] if raw.endswith(".") else raw
    if not host or host.endswith("."):
        return False
    return host in OFFICIAL_BINANCE_MARKET_DATA_HOSTS


def is_safe_official_binance_url(url: str | None) -> bool:
    """Strict HTTPS-only official Binance URL check (blocks SSRF, userinfo, non-Binance hosts)."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if (
        len(cleaned) > 1024
        or any(c.isspace() for c in cleaned)
        or _CONTROL_CHARS_RE.search(cleaned) is not None
    ):
        return False
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    # Reject user:pass@host tricks
    if parsed.username is not None or parsed.password is not None:
        return False
    if port not in (None, 443):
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


DEFAULT_RATE_LIMIT_MAX_ACTIONS = 20
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
PENALTY_LADDER_SECONDS: tuple[int, ...] = (60, 300, 1800, 86400)  # 1m, 5m, 30m, 24h
VIOLATION_DECAY_SECONDS = 86400.0  # 24h clean resets escalation level


def format_penalty_duration(seconds: int, lang: str = "en") -> str:
    """Human-friendly BN/EN duration label for rate-limit pause notices."""
    sec = max(1, int(seconds))
    is_bn = str(lang or "en").strip().lower() == "bn"
    if sec >= 86400:
        hrs = sec // 3600
        return f"২৪ ঘণ্টা" if (is_bn and hrs == 24) else (f"{hrs} ঘণ্টা" if is_bn else f"{hrs} hours")
    if sec >= 60:
        mins = sec // 60
        if is_bn:
            bn_map = {1: "১ মিনিট", 5: "৫ মিনিট", 30: "৩০ মিনিট"}
            return bn_map.get(mins, f"{mins} মিনিট")
        return "1 minute" if mins == 1 else f"{mins} minutes"
    if is_bn:
        return f"{sec} সেকেন্ড"
    return "1 second" if sec == 1 else f"{sec} seconds"


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a single user action against the escalating sliding-window rate limiter."""

    allowed: bool
    should_notify_user: bool = False
    penalty_seconds: int = 0
    violation_count: int = 0
    paused_until: datetime | None = None
    trigger_owner_alert: bool = False
    persist_state: dict[str, Any] | None = None


@dataclass
class _PenaltyState:
    violation_count: int = 0
    paused_until: datetime | None = None
    last_violation_at: datetime | None = None
    penalties_today: int = 0
    penalties_today_date: date | None = None
    notice_sent_for_pause: datetime | None = None


class RateLimiter:
    """Per-user sliding-window rate limiter (20/min default) with escalating DB-persisted penalties.

    Restart behaviour:
      - In-memory sliding window (last 60s of taps/messages) resets cleanly on worker restart
        and evicts idle users to stay strictly memory-bounded (`<= max_tracked_users`).
      - Active pauses and escalation violation counts are persisted in `user_rate_penalties`
        and hydrated at startup via `hydrate_penalties()`, so 1m/5m/30m/24h penalties survive restarts.
    """

    def __init__(
        self,
        max_actions: int = DEFAULT_RATE_LIMIT_MAX_ACTIONS,
        window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        max_tracked_users: int = 10_000,
        penalty_ladder_seconds: tuple[int, ...] = PENALTY_LADDER_SECONDS,
        decay_seconds: float = VIOLATION_DECAY_SECONDS,
    ) -> None:
        self.max_actions = max(1, int(max_actions))
        self.window_seconds = max(1.0, float(window_seconds))
        self.max_tracked_users = max(16, int(max_tracked_users))
        self.penalty_ladder_seconds = tuple(int(x) for x in penalty_ladder_seconds) or PENALTY_LADDER_SECONDS
        self.decay_seconds = max(60.0, float(decay_seconds))
        self._buckets: dict[int, deque[float]] = defaultdict(deque)
        self._allow_buckets: dict[int, deque[float]] = defaultdict(deque)
        self._penalties: dict[int, _PenaltyState] = {}

    @staticmethod
    def _ensure_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def hydrate_penalties(
        self, rows: list[dict[str, Any]], *, now_utc: datetime | None = None
    ) -> int:
        """Restore persisted penalty rows from DB after worker startup."""
        now_dt = self._ensure_utc(now_utc)
        loaded = 0
        for row in rows or []:
            try:
                uid = int(row["user_id"])
            except (KeyError, TypeError, ValueError):
                continue
            pu = row.get("paused_until")
            lv = row.get("last_violation_at")
            if isinstance(pu, datetime):
                pu = self._ensure_utc(pu)
            else:
                pu = None
            if isinstance(lv, datetime):
                lv = self._ensure_utc(lv)
            else:
                lv = None
            pd = row.get("penalties_today_date")
            if isinstance(pd, datetime):
                pd = pd.date()
            elif isinstance(pd, str) and pd:
                try:
                    pd = date.fromisoformat(pd[:10])
                except ValueError:
                    pd = None
            st = _PenaltyState(
                violation_count=max(0, int(row.get("violation_count") or 0)),
                paused_until=pu,
                last_violation_at=lv,
                penalties_today=max(0, int(row.get("penalties_today") or 0)),
                penalties_today_date=pd if isinstance(pd, date) else None,
                # Mark notice already sent for an active hydrated pause so restarts don't re-spam
                notice_sent_for_pause=pu if (pu is not None and pu > now_dt) else None,
            )
            self._penalties[uid] = st
            loaded += 1
        self._prune_penalties(now_dt)
        self._enforce_penalties_cap(now_dt)
        return loaded

    def is_silently_paused(self, user_id: int, *, now_utc: datetime | None = None) -> bool:
        """Fast O(1) memory check: True if user is mid-pause and already received their single notice."""
        st = self._penalties.get(int(user_id))
        if st is None or st.paused_until is None:
            return False
        now_dt = self._ensure_utc(now_utc)
        return now_dt < st.paused_until and st.notice_sent_for_pause == st.paused_until

    def clear_user(self, user_id: int) -> None:
        """Clear any rate-limit buckets/penalties for a user (e.g., upon admin promotion)."""
        uid = int(user_id)
        self._buckets.pop(uid, None)
        self._allow_buckets.pop(uid, None)
        self._penalties.pop(uid, None)

    def _enforce_penalties_cap(self, now_dt: datetime, reserve: int = 0) -> None:
        """Bound _penalties strictly to max_tracked_users, evicting non-paused/shortest pauses first."""
        limit = max(1, self.max_tracked_users - max(0, reserve))
        if len(self._penalties) <= limit:
            return
        self._prune_penalties(now_dt)
        if len(self._penalties) <= limit:
            return
        drop_n = len(self._penalties) - limit
        # Sort so non-paused / earliest-expiring penalties are evicted before active long (24h) bans
        min_dt = datetime.min.replace(tzinfo=timezone.utc)
        ranked = sorted(
            self._penalties.items(),
            key=lambda kv: (
                1 if (kv[1].paused_until is not None and kv[1].paused_until > now_dt) else 0,
                kv[1].paused_until or min_dt,
                kv[1].last_violation_at or min_dt,
            ),
        )
        for old_uid, _ in ranked[:drop_n]:
            self._penalties.pop(old_uid, None)

    def check(
        self,
        user_id: int,
        *,
        now_utc: datetime | None = None,
        username: str | None = None,
    ) -> RateLimitDecision:
        """Evaluate one public-user action with 20/min sliding window, escalating penalties & 24h decay."""
        uid = int(user_id)
        now_dt = self._ensure_utc(now_utc)
        now_ts = now_dt.timestamp()
        cutoff = now_ts - self.window_seconds

        # 1. Enforce bounded memory on sliding buckets
        if len(self._buckets) >= self.max_tracked_users and uid not in self._buckets:
            self._prune(cutoff)
            if len(self._buckets) >= self.max_tracked_users:
                drop_count = max(1, len(self._buckets) - self.max_tracked_users + 1)
                for old_uid in list(self._buckets.keys())[:drop_count]:
                    self._buckets.pop(old_uid, None)

        st = self._penalties.get(uid)

        # 2. Currently paused -> ignore silently (ZERO spam replies after the single notice!)
        if st is not None and st.paused_until is not None and now_dt < st.paused_until:
            should_notify = st.notice_sent_for_pause != st.paused_until
            if should_notify:
                st.notice_sent_for_pause = st.paused_until
            rem_s = max(1, int((st.paused_until - now_dt).total_seconds()))
            return RateLimitDecision(
                allowed=False,
                should_notify_user=should_notify,
                penalty_seconds=rem_s,
                violation_count=st.violation_count,
                paused_until=st.paused_until,
                trigger_owner_alert=False,
                persist_state=None,
            )

        # 3. Violation count decay after clean 24h period since previous penalty/violation ended
        if st is not None and st.violation_count > 0:
            ref_dt = st.paused_until if (
                st.paused_until is not None
                and (st.last_violation_at is None or st.paused_until >= st.last_violation_at)
            ) else st.last_violation_at
            if ref_dt is not None and (now_dt - ref_dt).total_seconds() >= self.decay_seconds:
                st.violation_count = 0
                st.paused_until = None
                st.notice_sent_for_pause = None

        # 4. Sliding-window check (strictly <= max_actions allowed without any warning)
        q = self._buckets[uid]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) < self.max_actions:
            q.append(now_ts)
            return RateLimitDecision(allowed=True)

        # 5. Exceeded limit (e.g. 21st action within 60s) -> apply escalating penalty
        if st is None:
            self._enforce_penalties_cap(now_dt, reserve=1)
            st = _PenaltyState()
            self._penalties[uid] = st

        st.violation_count += 1
        idx = min(st.violation_count - 1, len(self.penalty_ladder_seconds) - 1)
        penalty_s = self.penalty_ladder_seconds[idx]
        paused_until = now_dt + timedelta(seconds=penalty_s)
        st.paused_until = paused_until
        st.last_violation_at = now_dt
        st.notice_sent_for_pause = paused_until

        today_d = now_dt.date()
        if st.penalties_today_date == today_d:
            st.penalties_today += 1
        else:
            st.penalties_today_date = today_d
            st.penalties_today = 1

        # Clear sliding window so once the pause finishes, user starts with a clean window
        q.clear()

        persist_payload = {
            "user_id": uid,
            "username": username.lstrip("@") if username else None,
            "violation_count": st.violation_count,
            "paused_until": paused_until,
            "last_violation_at": now_dt,
            "penalties_today": st.penalties_today,
            "penalties_today_date": today_d,
        }
        return RateLimitDecision(
            allowed=False,
            should_notify_user=True,
            penalty_seconds=penalty_s,
            violation_count=st.violation_count,
            paused_until=paused_until,
            trigger_owner_alert=(penalty_s >= 86400),
            persist_state=persist_payload,
        )

    def allow(self, user_id: int, now: float | None = None) -> bool:
        """Pure sliding-window boolean check (backwards-compatible helper for unit tests)."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds

        # Separate bucket store from UTC-epoch `check()` so monotonic and epoch timestamps never collide
        if len(self._allow_buckets) >= self.max_tracked_users and user_id not in self._allow_buckets:
            stale = [uid for uid, dq in self._allow_buckets.items() if not dq or dq[-1] <= cutoff]
            for uid in stale:
                del self._allow_buckets[uid]
            if len(self._allow_buckets) >= self.max_tracked_users:
                drop_count = max(1, len(self._allow_buckets) - self.max_tracked_users + 1)
                for old_uid in list(self._allow_buckets.keys())[:drop_count]:
                    self._allow_buckets.pop(old_uid, None)

        q = self._allow_buckets[user_id]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.max_actions:
            return False
        q.append(ts)
        return True

    def stats(self, now_utc: datetime | None = None) -> dict[str, int]:
        """Return currently paused count, total penalties today, and tracked-user counts."""
        now_dt = self._ensure_utc(now_utc)
        today_d = now_dt.date()
        paused = 0
        today_total = 0
        for st in self._penalties.values():
            if st.paused_until is not None and st.paused_until > now_dt:
                paused += 1
            if st.penalties_today_date == today_d:
                today_total += int(st.penalties_today)
        return {
            "currently_paused": paused,
            "penalties_today": today_total,
            "tracked_buckets": len(self._buckets),
            "tracked_penalties": len(self._penalties),
        }

    def _prune(self, cutoff: float) -> None:
        stale = [uid for uid, q in self._buckets.items() if not q or q[-1] <= cutoff]
        for uid in stale:
            del self._buckets[uid]

    def _prune_penalties(self, now_dt: datetime) -> None:
        today_d = now_dt.date()
        stale: list[int] = []
        for uid, st in self._penalties.items():
            if st.paused_until is not None and st.paused_until > now_dt:
                continue
            if st.penalties_today_date == today_d and st.penalties_today > 0:
                continue
            ref_dt = st.paused_until if (
                st.paused_until is not None
                and (st.last_violation_at is None or st.paused_until >= st.last_violation_at)
            ) else st.last_violation_at
            if ref_dt is None or (now_dt - ref_dt).total_seconds() >= self.decay_seconds:
                stale.append(uid)
        for uid in stale:
            del self._penalties[uid]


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


async def resolve_user_role(
    context: Any,
    user_id: int | str,
    *,
    update: Any | None = None,
) -> str:
    """Resolve user role server-side on every request: 'owner' | 'admin' | 'public'.

    Strict order:
    1. Configured env OWNER_TELEGRAM_ID (compared strictly as int) ALWAYS resolves to 'owner'
       first — never depends on a DB row in `admins` existing.
    2. Live DB `admins` lookup (never cached across updates; optionally memoized strictly within
       a single Telegram Update instance) resolves appointed 'admin' (or DB-seeded 'owner'
       when settings is not injected in tests).
    3. Everyone else resolves to 'public'.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return "public"

    # Per-update memoization ONLY (never crosses Telegram Update boundaries -> live DB auth per request!)
    update_cache: dict[int, str] | None = None
    if update is not None:
        update_cache = getattr(update, "_resolved_roles", None)
        if isinstance(update_cache, dict) and uid in update_cache:
            return update_cache[uid]

    def _remember(role: str) -> str:
        if update is not None:
            try:
                uc = getattr(update, "_resolved_roles", None)
                if not isinstance(uc, dict):
                    uc = {}
                    setattr(update, "_resolved_roles", uc)
                uc[uid] = role
            except Exception:  # noqa: BLE001
                pass
        return role

    bot_data = getattr(context, "bot_data", None) or {}
    db = bot_data.get("db")
    error_log = bot_data.get("error_log")

    # 1. Owner env ID is ALWAYS authoritative (checked first as int, 0 DB blocking RTT)
    configured_owner = get_configured_owner_id(context)
    if configured_owner is not None and uid == configured_owner:
        # Schedule best-effort DB admins row heal asynchronously so cold taps never pay 2 DB RTTs
        if db is not None:
            verified_set = bot_data.get("_owner_db_verified_ids")
            verify_key = (id(db), uid)
            if not isinstance(verified_set, set) or verify_key not in verified_set:
                if isinstance(bot_data, dict):
                    bot_data.setdefault("_owner_db_verified_ids", set()).add(verify_key)

                async def _bg_sync_owner_row() -> None:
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

                try:
                    import asyncio as _asyncio
                    _asyncio.create_task(_bg_sync_owner_row())
                except Exception:  # noqa: BLE001
                    pass
        return _remember("owner")

    # 2. Live/epoch-cached DB check for appointed admins (0 RTT on repeat taps, 0ms stale on mutation)
    if db is not None:
        cache = bot_data.get("cache")
        admin_epoch = int(getattr(db, "_admin_cache_epoch", 0) or 0)
        if cache is not None and hasattr(cache, "get_admin_role"):
            c_hit, c_role = cache.get_admin_role(uid, epoch=admin_epoch)
            if c_hit and c_role in ("owner", "admin", "public"):
                return _remember(c_role)
        try:
            adm = await db.get_admin(uid)
            resolved_role = "public"
            if adm:
                role = str(adm.get("role") or "").lower()
                if role == "owner":
                    resolved_role = "owner" if configured_owner is None else "admin"
                elif role == "admin":
                    resolved_role = "admin"
            if cache is not None and hasattr(cache, "set_admin_role"):
                cache.set_admin_role(uid, resolved_role, epoch=admin_epoch)
            return _remember(resolved_role)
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

    return _remember("public")


async def invalidate_role_session(db: Any, cache: Any | None, user_id: int) -> None:
    """Clear a user's stored ReplyKeyboard session & admin cache when their role changes."""
    if cache is not None:
        cache.invalidate_session(int(user_id))
        if hasattr(cache, "invalidate_admins"):
            cache.invalidate_admins()
    if db is not None and hasattr(db, "delete_user_session"):
        try:
            await db.delete_user_session(int(user_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed deleting user_session on role change for %s: %s", user_id, type(exc).__name__)
