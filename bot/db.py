"""Supabase PostgreSQL async database pool and data access layer (psycopg v3).

Designed for Supabase Transaction Pooler (Supavisor/PgBouncer, port 6543) as well as
Session Pooler (5432) and Direct (5432) connections:
  - Disables psycopg prepared statements (`prepare_threshold=None`) so pooled backend
    switches never trigger prepared-statement errors.
  - Keeps zero session-level state (no startup `-c` options, no `SET` outside a
    transaction, no `LISTEN`/`NOTIFY`, no cross-transaction advisory locks, no temp tables).
  - Runs every read/write unit inside one explicit transaction (`_tx()`) on one
    checked-out connection with transaction-scoped `SET LOCAL statement_timeout`.
  - Validates pooled connections on checkout (`check=AsyncConnectionPool.check_connection`)
    so recycled Supavisor sockets reconnect cleanly without crashing handlers.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Iterable
from urllib.parse import urlparse
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from bot.config import EVENT_RETENTION_DAYS
from bot.formatting import ensure_utc
from bot.perf import GLOBAL_LAG_WATCHDOG, GLOBAL_PERF, get_current_tap, is_in_background_job

INTERACTIVE_STATEMENT_TIMEOUT_MS = 8_000
JOB_STATEMENT_TIMEOUT_MS = 12_000
CHECKOUT_HOLD_WARN_SECONDS = 2.0
IDLE_CHECK_SKIP_SECONDS = 120.0

VALID_DB_LANES = ("health_probe", "interactive", "notifications", "checkers", "backfills")
_DB_LANE: contextvars.ContextVar[str] = contextvars.ContextVar("bme_db_lane", default="auto")
_DB_OWNER: contextvars.ContextVar[str] = contextvars.ContextVar("bme_db_owner", default="")


@asynccontextmanager
async def use_db_lane(lane: str, *, owner: str | None = None) -> AsyncIterator[None]:
    """Bind priority DB checkout lane (and optional owner label) inside an async call tree."""
    norm = lane if lane in VALID_DB_LANES else "interactive"
    tok = _DB_LANE.set(norm)
    tok_own = _DB_OWNER.set(str(owner)) if owner else None
    try:
        yield
    finally:
        if tok_own is not None:
            try:
                _DB_OWNER.reset(tok_own)
            except ValueError:
                pass
        try:
            _DB_LANE.reset(tok)
        except ValueError:
            pass


def classify_db_error(exc: BaseException) -> str:
    """Classify DB failure into specific degraded_* cause (never bare 'error')."""
    if isinstance(exc, PoolTimeout):
        return "degraded_pool_exhausted"
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if "pooltimeout" in cls_name or "pool exhausted" in msg or "couldn't get a connection" in msg:
        return "degraded_pool_exhausted"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "querycanceled" in cls_name or "statement timeout" in msg or "timed out" in msg:
        return "degraded_timeout"
    if "password authentication" in msg or "authentication failed" in msg or "invalidauthorization" in cls_name or "permission denied" in msg:
        return "degraded_auth"
    if "undefinedtable" in cls_name or ("relation" in msg and "does not exist" in msg):
        return "degraded_missing_table"
    if (
        isinstance(exc, (ConnectionError, OSError))
        or "operationalerror" in cls_name
        or "interfaceerror" in cls_name
        or "connection" in msg
        or "network" in msg
        or "ssl" in msg
        or "eof" in msg
        or "unreachable" in msg
        or "name resolution" in msg
    ):
        return "degraded_network"
    return "degraded_error"

logger = logging.getLogger(__name__)

REQUIRED_TABLES: tuple[str, ...] = (
    "users",
    "admins",
    "categories",
    "subcategories",
    "events",
    "event_details",
    "leaderboard_snapshots",
    "defi_vaults",
    "defi_mints",
    "notifications_log",
    "audit_log",
    "checker_state",
    "error_logs",
    "user_sessions",
)

ADVISOR_TABLES: tuple[str, ...] = (
    "advisor_profiles",
    "advisor_daily_usage",
    "advisor_context",
    "advisor_session_messages",
    "advisor_pending_actions",
    "advisor_watches",
    "advisor_my_events",
    "advisor_action_log",
    "advisor_settings",
    "advisor_trending_counts",
    "advisor_recommended_pins",
)

REQUIRED_COLUMNS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "users": (
        "id", "username", "language", "notifications_on",
        "sub_binance_internal", "sub_binance_web3", "sub_binance_alpha",
        "sub_alpha_claim",
        "is_blocked", "created_at", "last_seen_at",
    ),
    "admins": ("user_id", "username", "role", "appointed_by", "appointed_at"),
    "categories": ("id", "key", "name_bn", "name_en", "sort_order", "is_visible"),
    "subcategories": ("id", "category_id", "key", "name_bn", "name_en", "sort_order"),
    "events": (
        "id", "source", "source_event_id", "subcategory_id", "event_type", "status",
        "is_hidden", "is_manual", "start_at", "end_at", "prize_pool_text",
        "prize_pool_amount", "prize_token", "official_url", "source_hash",
        "locked_fields", "needs_review", "review_reason", "notify_on_change",
        "leaderboard_url", "created_at", "updated_at",
    ),
    "event_details": (
        "event_id", "language", "title", "short_title", "how_to_join",
        "reward_text", "rank_table_json", "extra_json",
    ),
    "leaderboard_snapshots": (
        "id", "event_id", "snapshot_hash", "top_10_json",
        "total_participants", "total_volume", "fetched_at",
    ),
    "defi_vaults": (
        "event_id", "chain_id", "receipt_token", "receipt_decimals",
        "deposit_token", "min_deposit", "start_block", "last_scanned_block",
        "prize_pool_usd", "share_rule",
    ),
    "defi_mints": (
        "event_id", "tx_hash", "log_index", "block_number",
        "recipient", "amount_raw", "first_seen_at",
    ),
    "notifications_log": (
        "id", "event_id", "kind", "dedupe_key", "sent_at", "sent_count", "failed_count",
        "suppressed", "suppressed_reason",
    ),
    "audit_log": ("id", "admin_id", "action", "event_id", "details", "created_at"),
    "checker_state": (
        "checker_name", "last_run_at", "last_success_at", "last_error", "consecutive_failures",
    ),
    "error_logs": (
        "id", "log_id", "dedupe_hash", "severity", "component", "event_id",
        "event_name", "error_type", "error_message", "traceback_short",
        "bot_action", "retry_count", "occurrence_count", "first_seen_at", "last_seen_at",
    ),
    "user_sessions": (
        "user_id", "screen", "language", "button_map", "keyboard_rows",
        "state_json", "screen_message_id", "screen_message_sent_at",
        "updated_at", "expires_at",
    ),
    "user_rate_penalties": (
        "user_id", "username", "violation_count", "paused_until",
        "last_violation_at", "penalties_today", "penalties_today_date", "updated_at",
    ),
    "event_retention_tombstones": (
        "source", "source_event_id", "official_url", "event_type",
        "ended_at", "deleted_at",
    ),
    "ended_first_seen_markers": (
        "source", "source_event_id", "official_url",
        "seen_end_at", "first_seen_at", "last_seen_at",
    ),
}

_UNSET: Any = object()


def find_missing_columns(
    existing_by_table: dict[str, set[str]],
    required_by_table: dict[str, tuple[str, ...]] = REQUIRED_COLUMNS_BY_TABLE,
) -> list[str]:
    """Return sorted list of 'table.column' names missing from existing DB columns."""
    missing: list[str] = []
    for table, cols in required_by_table.items():
        present = existing_by_table.get(table, set())
        for col in cols:
            if col not in present:
                missing.append(f"{table}.{col}")
    return missing


def _to_uuid_str(value: str | UUID | None) -> str | None:
    if value is None:
        return None
    return str(value)


def _safe_db_endpoint(database_url: str) -> str:
    """Return host:port only — never includes username, password, or full URL."""
    parsed = urlparse(database_url)
    host = (parsed.hostname or "unknown").lower()
    try:
        port = parsed.port or 5432
    except ValueError:
        port = 5432
    return f"{host}:{port}"


def check_error_log_constraint_components(
    constraint_def: str,
    expected_components: Iterable[str],
) -> list[str]:
    """Return expected component names missing from a PostgreSQL CHECK constraint definition."""
    found = {m.lower() for m in re.findall(r"'([a-z0-9_]+)'", constraint_def or "", re.IGNORECASE)}
    if not found:
        return []
    return [c for c in expected_components if str(c).lower() not in found]


class _MeasuredConn:
    """Tiny proxy around psycopg AsyncConnection counting SQL statements and execution ms."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.queries = 0
        self.exec_ms = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        t0 = time.monotonic()
        try:
            return await self._conn.execute(*args, **kwargs)
        finally:
            self.queries += 1
            self.exec_ms += max(0.0, (time.monotonic() - t0) * 1000.0)

    async def executemany(self, *args: Any, **kwargs: Any) -> Any:
        t0 = time.monotonic()
        try:
            return await self._conn.executemany(*args, **kwargs)
        finally:
            self.queries += 1
            self.exec_ms += max(0.0, (time.monotonic() - t0) * 1000.0)


class Database:
    """Single-process priority-laned async connection pool compatible with Supabase Pooler & Direct."""

    _conn_last_used: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()

    def __init__(
        self,
        database_url: str,
        min_size: int = 1,
        max_size: int = 5,
        statement_timeout_ms: int = 30_000,
    ) -> None:
        self._database_url = database_url
        self._min_size = min_size
        self._max_size = max(1, int(max_size))
        self._statement_timeout_ms = int(statement_timeout_ms)
        self._pool: AsyncConnectionPool | None = None
        self.missing_columns: list[str] = []
        self.missing_tables: list[str] = []
        self.missing_error_log_components: list[str] = []
        self.schema_warnings: list[str] = []
        # Priority gates: reserve >=2 slots for interactive taps + health probes when pool max >= 4
        bg_cap = max(1, self._max_size - 2) if self._max_size >= 4 else max(1, self._max_size - 1)
        self._bg_sem = asyncio.Semaphore(bg_cap)
        self._backfill_sem = asyncio.Semaphore(1)
        self._waiters_by_lane: dict[str, int] = {k: 0 for k in VALID_DB_LANES}
        self._active_checkouts: dict[int, tuple[float, str, str]] = {}
        self._next_checkout_id: int = 0
        self._active_interactive: int = 0
        self._admin_cache_epoch: int = 0
        self._pending_last_seen: dict[int, datetime] = {}
        self._last_seen_flushed_at: dict[int, float] = {}
        self._last_snapshot_hashes: dict[str, str] = {}
        self._last_hold_warn_mono: dict[str, float] = {}

    @staticmethod
    async def check_connection_if_stale(conn: Any) -> None:
        """Skip pre-checkout SELECT ping on recently used pooled sockets (saves 1 RTT/tap)."""
        now_m = time.monotonic()
        try:
            last_used = Database._conn_last_used.get(conn)
        except TypeError:
            last_used = None
        if last_used is not None and (now_m - last_used) < IDLE_CHECK_SKIP_SECONDS and not getattr(conn, "closed", False) and not getattr(conn, "broken", False):
            return
        await AsyncConnectionPool.check_connection(conn)
        try:
            Database._conn_last_used[conn] = time.monotonic()
        except TypeError:
            pass

    @classmethod
    def _stamp_conn_used(cls, conn: Any) -> None:
        try:
            cls._conn_last_used[conn] = time.monotonic()
        except TypeError:
            pass

    def _has_column(self, table: str, column: str) -> bool:
        return f"{table}.{column}" not in self.missing_columns

    def _record_missing_column(self, table: str, column: str) -> None:
        key = f"{table}.{column}"
        if key not in self.missing_columns:
            self.missing_columns.append(key)
            warn = (
                f"Database column {key} is missing; using graceful fallback. "
                "Re-run db/schema.sql in Supabase SQL Editor (safe, no data loss)."
            )
            if warn not in self.schema_warnings:
                self.schema_warnings.append(warn)
            logger.warning(warn)

    def _record_missing_table(self, table: str) -> None:
        key = str(table).strip()
        if key and key not in self.missing_tables:
            self.missing_tables.append(key)
            warn = (
                f"Database table {key} is missing; degrading gracefully without crashing. "
                "Re-run db/schema.sql in Supabase SQL Editor (safe, no data loss)."
            )
            if warn not in self.schema_warnings:
                self.schema_warnings.append(warn)
            logger.warning(warn)

    @staticmethod
    def _is_undefined_column_error(exc: Exception) -> bool:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        return "undefinedcolumn" in name or (
            "column" in msg and "does not exist" in msg
        )

    @staticmethod
    def _is_undefined_table_error(exc: Exception) -> bool:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        return "undefinedtable" in name or (
            "relation" in msg and "does not exist" in msg
        )

    def build_connection_kwargs(self) -> dict[str, Any]:
        """Return psycopg v3 connection kwargs safe behind a transaction pooler."""
        return {
            "row_factory": dict_row,
            "prepare_threshold": None,
            "connect_timeout": 15,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        }

    def build_pool_kwargs(self) -> dict[str, Any]:
        """Return AsyncConnectionPool kwargs with age-gated check & Supavisor-safe recycling."""
        return {
            "min_size": self._min_size,
            "max_size": self._max_size,
            "kwargs": self.build_connection_kwargs(),
            "check": Database.check_connection_if_stale,
            "timeout": 10.0,
            "max_idle": 180.0,
            "max_lifetime": 900.0,
            "reconnect_timeout": 15.0,
            "open": False,
        }

    async def open(self) -> None:
        if self._pool is not None:
            return
        pool = AsyncConnectionPool(
            conninfo=self._database_url,
            **self.build_pool_kwargs(),
        )
        try:
            await pool.open(wait=True, timeout=30.0)
        except Exception as exc:  # noqa: BLE001
            try:
                await pool.close()
            except Exception:  # noqa: BLE001
                pass
            endpoint = _safe_db_endpoint(self._database_url)
            raise RuntimeError(
                f"Failed to connect to Supabase PostgreSQL at {endpoint} "
                f"({type(exc).__name__}). Verify DATABASE_URL in Render/Railway environment "
                "variables uses the IPv4 Supabase Transaction Pooler "
                "(*.pooler.supabase.com:6543, username postgres.<project-ref>, ?sslmode=require)."
            ) from exc
        self._pool = pool
        logger.info(
            "Database pool opened at %s (min=%d, max=%d, prepare_threshold=None, statement_timeout=%dms)",
            _safe_db_endpoint(self._database_url),
            self._min_size,
            self._max_size,
            self._statement_timeout_ms,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("Database pool closed")

    @property
    def pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("Database pool is not open")
        return self._pool

    def _resolve_lane(self) -> str:
        explicit = _DB_LANE.get()
        if explicit != "auto" and explicit in VALID_DB_LANES:
            return explicit
        if get_current_tap() is not None:
            return "interactive"
        if is_in_background_job():
            return "checkers"
        return "interactive"

    def has_interactive_pressure(self) -> bool:
        """True when user taps are waiting/running or asyncio event loop lag is elevated."""
        if self._waiters_by_lane.get("interactive", 0) > 0 or self._active_interactive > 0:
            return True
        snap = GLOBAL_LAG_WATCHDOG.snapshot()
        return float(snap.get("p95_lag_ms", 0.0) or 0.0) >= 50.0

    def longest_checkout_age_seconds(self) -> float:
        if not self._active_checkouts:
            return 0.0
        now_m = time.monotonic()
        return round(max((now_m - ts for ts, _, _ in self._active_checkouts.values()), default=0.0), 3)

    def longest_checkout_owner(self) -> str:
        if not self._active_checkouts:
            return ""
        oldest = min(self._active_checkouts.values(), key=lambda item: item[0])
        return str(oldest[2] or oldest[1] or "")

    def _resolve_owner(self, lane: str) -> str:
        explicit = _DB_OWNER.get()
        if explicit:
            return explicit
        tm = get_current_tap()
        if tm is not None and tm.feature:
            return f"tap:{tm.feature}"
        return f"lane:{lane}"

    def pool_metrics(self) -> dict[str, Any]:
        stats: dict[str, Any] = {}
        if self._pool is not None:
            try:
                stats = self._pool.get_stats()
            except Exception:  # noqa: BLE001
                stats = {}
        cur_size = int(stats.get("pool_size", 0) or 0)
        avail = int(stats.get("pool_available", 0) or 0)
        in_use = max(len(self._active_checkouts), max(0, cur_size - avail))
        return {
            "pool_size": cur_size,
            "max_size": self._max_size,
            "min_size": self._min_size,
            "in_use": in_use,
            "idle": avail,
            "waiters": sum(self._waiters_by_lane.values()),
            "waiters_by_lane": dict(self._waiters_by_lane),
            "longest_checkout_age_seconds": self.longest_checkout_age_seconds(),
            "longest_checkout_owner": self.longest_checkout_owner() or None,
        }

    @asynccontextmanager
    async def _checkout_connection(
        self,
        *,
        lane: str,
        owner: str | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[Any]:
        """Priority-laned pool checkout with owner attribution, hold-age tracking & leak-proof release."""
        eff_owner = str(owner or self._resolve_owner(lane))
        sem_ctx = None
        bf_ctx = None
        self._waiters_by_lane[lane] = self._waiters_by_lane.get(lane, 0) + 1
        if lane == "interactive":
            self._active_interactive += 1
        t_wait0 = time.monotonic()
        conn_cm = None
        conn = None
        cid = 0
        try:
            if lane == "backfills":
                for _ in range(4):
                    if not (self._waiters_by_lane.get("interactive", 0) > 0 or self._active_interactive > 0):
                        break
                    await asyncio.sleep(0.05)
                await self._backfill_sem.acquire()
                bf_ctx = self._backfill_sem
            if lane in ("checkers", "backfills"):
                # Yield politely to waiting/active P0 interactive taps before entering background pool gate
                for _ in range(4):
                    if not (self._waiters_by_lane.get("interactive", 0) > 0 or self._active_interactive > 0):
                        break
                    await asyncio.sleep(0.025)
                await self._bg_sem.acquire()
                sem_ctx = self._bg_sem

            conn_cm = self.pool.connection(timeout=float(timeout)) if timeout is not None else self.pool.connection()
            conn = await conn_cm.__aenter__()
            self._waiters_by_lane[lane] = max(0, self._waiters_by_lane.get(lane, 1) - 1)
            self._next_checkout_id += 1
            cid = self._next_checkout_id
            hold_started = time.monotonic()
            self._active_checkouts[cid] = (hold_started, lane, eff_owner)
            try:
                yield conn, max(0.0, (hold_started - t_wait0) * 1000.0)
            finally:
                hold_s = max(0.0, time.monotonic() - hold_started)
                self._active_checkouts.pop(cid, None)
                self._stamp_conn_used(conn)
                if hold_s > CHECKOUT_HOLD_WARN_SECONDS:
                    now_m = time.monotonic()
                    last_w = self._last_hold_warn_mono.get(eff_owner, 0.0)
                    if (now_m - last_w) >= 2.0:
                        self._last_hold_warn_mono[eff_owner] = now_m
                        import traceback as _tb

                        stack_hint = " -> ".join(
                            f"{fr.filename.rsplit('/', 1)[-1].rsplit('\\', 1)[-1]}:{fr.lineno}:{fr.name}"
                            for fr in _tb.extract_stack(limit=6)[:-1]
                        )
                        logger.warning(
                            "DB connection held %.2fs (>%.1fs) by owner=%s lane=%s stack=%s",
                            hold_s,
                            CHECKOUT_HOLD_WARN_SECONDS,
                            eff_owner,
                            lane,
                            stack_hint,
                        )
        except BaseException:
            if cid == 0:
                self._waiters_by_lane[lane] = max(0, self._waiters_by_lane.get(lane, 1) - 1)
            if conn_cm is not None and conn is not None:
                import sys

                await conn_cm.__aexit__(*sys.exc_info())
                conn = None
            raise
        finally:
            if conn_cm is not None and conn is not None:
                await conn_cm.__aexit__(None, None, None)
            if sem_ctx is not None:
                sem_ctx.release()
            if bf_ctx is not None:
                bf_ctx.release()
            if lane == "interactive":
                self._active_interactive = max(0, self._active_interactive - 1)

    @asynccontextmanager
    async def _tx(
        self,
        *,
        timeout_ms: int | None = None,
        lane: str | None = None,
        owner: str | None = None,
    ) -> AsyncIterator[Any]:
        """Check out one priority-laned connection and execute inside one explicit transaction."""
        eff_lane = lane if (lane in VALID_DB_LANES) else self._resolve_lane()
        eff_timeout = self._statement_timeout_ms
        if timeout_ms is not None:
            eff_timeout = min(eff_timeout, max(500, int(timeout_ms)))
        elif eff_lane == "interactive" and get_current_tap() is not None:
            eff_timeout = min(eff_timeout, INTERACTIVE_STATEMENT_TIMEOUT_MS)
        elif eff_lane in ("checkers", "backfills") or is_in_background_job():
            eff_timeout = min(eff_timeout, JOB_STATEMENT_TIMEOUT_MS)

        async with self._checkout_connection(lane=eff_lane, owner=owner) as (conn, wait_ms):
            mconn = _MeasuredConn(conn)
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"SET LOCAL statement_timeout = {eff_timeout}"
                    )
                    yield mconn
            finally:
                GLOBAL_PERF.record_db(
                    pool_wait_ms=wait_ms,
                    db_ms=mconn.exec_ms,
                    queries=max(1, mconn.queries),
                )

    async def health_ping(self, *, timeout_seconds: float = 1.0) -> tuple[str, str | None]:
        """Fast isolated SELECT 1 probe for /healthz (autocommit single-RTT, never stalls rollback)."""
        if self._pool is None:
            return "degraded_network", "RuntimeError: DB pool not open"
        cap = max(0.2, float(timeout_seconds))
        try:
            async def _run() -> None:
                async with self._checkout_connection(
                    lane="health_probe", owner="health_probe", timeout=min(0.6, cap)
                ) as (conn, _wait):
                    cur = await conn.execute("SELECT 1 AS ok")
                    row = await cur.fetchone()
                    if not row or row.get("ok") != 1:
                        raise RuntimeError("SELECT 1 unexpected result")

            await asyncio.wait_for(_run(), timeout=cap)
            return "ok", None
        except Exception as exc:  # noqa: BLE001
            typed = classify_db_error(exc)
            detail = f"{type(exc).__name__}: {str(exc)[:120]}"
            return typed, detail

    async def verify_connection_and_schema(self) -> None:
        """Verify DB reachability and confirm schema tables exist (schema.sql runs in SQL Editor)."""
        async with self._tx() as conn:
            cur = await conn.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
            if not row or row.get("ok") != 1:
                raise RuntimeError("Database connectivity check returned unexpected result.")
            tcur = await conn.execute(
                "SELECT t, to_regclass('public.' || t) AS reg FROM unnest(%s::text[]) AS t",
                (list(REQUIRED_TABLES),),
            )
            reg_rows = await tcur.fetchall()
            reg_map = {str(r["t"]): r.get("reg") for r in reg_rows}
            missing = [tbl for tbl in REQUIRED_TABLES if reg_map.get(tbl) is None]
            if missing:
                raise RuntimeError(
                    f"Database schema incomplete — missing table(s): {', '.join(missing)}. "
                    "Run db/schema.sql once in the Supabase SQL Editor before starting the bot."
                )
            # Non-fatal startup checks: warn clearly if columns or constraint values are missing
            # so the owner knows to re-run db/schema.sql in Supabase SQL Editor (without crashing).
            self.missing_columns = []
            self.missing_error_log_components = []
            self.schema_warnings = []
            try:
                col_cur = await conn.execute(
                    """
                    SELECT table_name, column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                    """
                )
                col_rows = await col_cur.fetchall()
                if col_rows:
                    existing_cols: dict[str, set[str]] = {}
                    for r in col_rows:
                        tname = str(r.get("table_name") or "")
                        cname = str(r.get("column_name") or "")
                        if tname and cname:
                            existing_cols.setdefault(tname, set()).add(cname)
                    missing_cols = find_missing_columns(existing_cols, REQUIRED_COLUMNS_BY_TABLE)
                    if missing_cols:
                        self.missing_columns = missing_cols
                        col_warn = (
                            "Database schema is missing column(s): "
                            f"{', '.join(missing_cols)}. "
                            "Re-run db/schema.sql in Supabase SQL Editor (safe, no data loss)."
                        )
                        self.schema_warnings.append(col_warn)
                        logger.warning(col_warn)
            except Exception as col_exc:  # noqa: BLE001
                logger.debug("Optional column verification skipped: %s", col_exc)

            try:
                from bot.services.error_log import VALID_COMPONENTS

                ccur = await conn.execute(
                    """
                    SELECT pg_get_constraintdef(c.oid) AS def
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'public'
                      AND t.relname = 'error_logs'
                      AND c.conname = 'error_logs_component_check'
                    LIMIT 1
                    """
                )
                crow = await ccur.fetchone()
                cdef = str((crow or {}).get("def") or "")
                if cdef:
                    missing_comps = check_error_log_constraint_components(cdef, VALID_COMPONENTS)
                    if missing_comps:
                        self.missing_error_log_components = missing_comps
                        warn_msg = (
                            "Database constraint error_logs_component_check is missing component(s): "
                            f"{', '.join(missing_comps)}. Re-run db/schema.sql in Supabase SQL Editor "
                            "(safe, no data loss; until then, those logs are mapped safely to "
                            "component='main' with [component=...] prefix)."
                        )
                        self.schema_warnings.append(warn_msg)
                        logger.warning(warn_msg)
            except Exception as check_exc:  # noqa: BLE001
                logger.debug("Optional constraint verification skipped: %s", check_exc)

            try:
                adv_cur = await conn.execute(
                    "SELECT t, to_regclass('public.' || t) AS reg FROM unnest(%s::text[]) AS t",
                    (list(ADVISOR_TABLES),),
                )
                adv_rows = await adv_cur.fetchall()
                adv_map = {str(r["t"]): r.get("reg") for r in adv_rows}
                for tbl in ADVISOR_TABLES:
                    if adv_map.get(tbl) is None:
                        self._record_missing_table(tbl)
            except Exception as adv_chk_exc:  # noqa: BLE001
                logger.debug("Optional Advisor schema verification skipped: %s", adv_chk_exc)

    async def apply_schema(self, schema_path: Path | None = None) -> None:
        """Execute db/schema.sql idempotently (intended for local dev/setup, not pooler startup)."""
        path = schema_path or Path(__file__).resolve().parent.parent / "db" / "schema.sql"
        sql = path.read_text(encoding="utf-8")
        async with self._tx() as conn:
            await conn.execute(sql)

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------
    async def upsert_user(
        self,
        user_id: int,
        username: str | None,
        *,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> dict[str, Any]:
        clean_username = username.lstrip("@") if username else None
        clean_fn = (first_name or "").strip() or None
        clean_ln = (last_name or "").strip() or None
        use_names = self._has_column("users", "first_name") and self._has_column("users", "last_name")
        if use_names:
            try:
                async with self._tx() as conn:
                    cur = await conn.execute(
                        """
                        INSERT INTO users (id, username, first_name, last_name, last_seen_at)
                        VALUES (%s, %s, %s, %s, now())
                        ON CONFLICT (id) DO UPDATE
                        SET username = COALESCE(EXCLUDED.username, users.username),
                            first_name = COALESCE(EXCLUDED.first_name, users.first_name),
                            last_name = COALESCE(EXCLUDED.last_name, users.last_name),
                            last_seen_at = now(),
                            is_blocked = false
                        RETURNING *
                        """,
                        (user_id, clean_username, clean_fn, clean_ln),
                    )
                    row = await cur.fetchone()
                    return dict(row)
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("users", "first_name")
                    self._record_missing_column("users", "last_name")
                else:
                    raise
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO users (id, username, last_seen_at)
                VALUES (%s, %s, now())
                ON CONFLICT (id) DO UPDATE
                SET username = COALESCE(EXCLUDED.username, users.username),
                    last_seen_at = now(),
                    is_blocked = false
                RETURNING *
                """,
                (user_id, clean_username),
            )
            row = await cur.fetchone()
            return dict(row)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM users WHERE id = %s", (user_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        clean = username.lstrip("@").strip().lower()
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM users WHERE lower(username) = %s LIMIT 1", (clean,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def set_user_language(self, user_id: int, language: str) -> dict[str, Any]:
        if language not in ("bn", "en"):
            raise ValueError("language must be 'bn' or 'en'")
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO users (id, language, last_seen_at)
                VALUES (%s, %s, now())
                ON CONFLICT (id) DO UPDATE
                SET language = EXCLUDED.language,
                    last_seen_at = now()
                RETURNING *
                """,
                (user_id, language),
            )
            row = await cur.fetchone()
            return dict(row)

    async def set_user_notifications(self, user_id: int, enabled: bool) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO users (id, notifications_on, is_blocked, created_at, last_seen_at)
                VALUES (%s, %s, false, now(), now())
                ON CONFLICT (id) DO UPDATE
                SET notifications_on = EXCLUDED.notifications_on,
                    is_blocked = CASE WHEN EXCLUDED.notifications_on THEN false ELSE users.is_blocked END,
                    last_seen_at = now()
                RETURNING *
                """,
                (user_id, enabled),
            )
            row = await cur.fetchone()
            return dict(row)

    async def mark_user_blocked(self, user_id: int) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                UPDATE users
                SET is_blocked = true, notifications_on = false
                WHERE id = %s
                """,
                (user_id,),
            )

    CATEGORY_SUB_COLUMNS: dict[str, str] = {
        "binance_internal": "sub_binance_internal",
        "binance_web3": "sub_binance_web3",
        "binance_alpha": "sub_binance_alpha",
    }

    async def set_user_category_subscription(
        self, user_id: int, category_key: str, enabled: bool
    ) -> dict[str, Any]:
        col = self.CATEGORY_SUB_COLUMNS.get(str(category_key or "").strip().lower())
        if not col:
            raise ValueError(f"Unsupported category_key for subscription: {category_key}")
        async with self._tx() as conn:
            cur = await conn.execute(
                f"""
                INSERT INTO users (id, {col}, last_seen_at)
                VALUES (%s, %s, now())
                ON CONFLICT (id) DO UPDATE
                SET {col} = EXCLUDED.{col},
                    last_seen_at = now()
                RETURNING *
                """,
                (user_id, bool(enabled)),
            )
            row = await cur.fetchone()
            return dict(row)

    async def set_user_alpha_claim_subscription(
        self, user_id: int, enabled: bool
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO users (id, sub_alpha_claim, last_seen_at)
                VALUES (%s, %s, now())
                ON CONFLICT (id) DO UPDATE
                SET sub_alpha_claim = EXCLUDED.sub_alpha_claim,
                    last_seen_at = now()
                RETURNING *
                """,
                (user_id, bool(enabled)),
            )
            row = await cur.fetchone()
            return dict(row)

    async def get_notifiable_users(
        self,
        category_key: str | None = None,
        *,
        is_alpha_claim: bool = False,
    ) -> list[dict[str, Any]]:
        """Users who started the bot, have notifications ON, are not blocked, and subscribed.

        Falls back gracefully if newer users.sub_* columns have not yet been applied via schema.sql.
        """
        filter_col: str | None = None
        if is_alpha_claim:
            if self._has_column("users", "sub_alpha_claim"):
                filter_col = "sub_alpha_claim"
        elif category_key:
            cand_col = self.CATEGORY_SUB_COLUMNS.get(str(category_key).strip().lower())
            if cand_col and self._has_column("users", cand_col):
                filter_col = cand_col

        extra_filter = f" AND COALESCE({filter_col}, true) = true" if filter_col else ""
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    f"""
                    SELECT id, username, COALESCE(language, 'en') AS language
                    FROM users
                    WHERE notifications_on = true AND is_blocked = false{extra_filter}
                    ORDER BY id
                    """
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:
            if filter_col and self._is_undefined_column_error(exc):
                self._record_missing_column("users", filter_col)
                async with self._tx() as conn:
                    cur = await conn.execute(
                        """
                        SELECT id, username, COALESCE(language, 'en') AS language
                        FROM users
                        WHERE notifications_on = true AND is_blocked = false
                        ORDER BY id
                        """
                    )
                    return [dict(r) for r in await cur.fetchall()]
            raise

    async def get_user_stats(self) -> dict[str, int]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COUNT(*)::int AS total_users,
                    COUNT(*) FILTER (WHERE notifications_on = true AND is_blocked = false)::int AS notif_on_users,
                    COUNT(*) FILTER (WHERE is_blocked = true)::int AS blocked_users
                FROM users
                """
            )
            row = await cur.fetchone()
            return dict(row)

    # ------------------------------------------------------------------
    # Admins (§11)
    # ------------------------------------------------------------------
    async def ensure_owner(self, owner_id: int) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO admins (user_id, role, appointed_by, appointed_at)
                VALUES (%s, 'owner', %s, now())
                ON CONFLICT (user_id) DO UPDATE
                SET role = 'owner'
                """,
                (owner_id, owner_id),
            )
        self._admin_cache_epoch += 1

    async def get_admin(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM admins WHERE user_id = %s", (user_id,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def is_admin(self, user_id: int) -> bool:
        return (await self.get_admin(user_id)) is not None

    async def is_owner(self, user_id: int) -> bool:
        admin = await self.get_admin(user_id)
        return admin is not None and admin.get("role") == "owner"

    async def list_admins(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM admins ORDER BY CASE WHEN role = 'owner' THEN 0 ELSE 1 END, appointed_at"
            )
            return [dict(r) for r in await cur.fetchall()]

    async def add_admin(
        self, actor_id: int, target_user_id: int, username: str | None
    ) -> dict[str, Any]:
        clean_username = username.lstrip("@") if username else None
        async with self._tx() as conn:
            owner_cur = await conn.execute(
                "SELECT role FROM admins WHERE user_id = %s", (actor_id,)
            )
            owner_row = await owner_cur.fetchone()
            if not owner_row or owner_row.get("role") != "owner":
                raise PermissionError("Only the owner can do that.")
            cur = await conn.execute(
                """
                INSERT INTO admins (user_id, username, role, appointed_by, appointed_at)
                VALUES (%s, %s, 'admin', %s, now())
                ON CONFLICT (user_id) DO UPDATE
                SET username = COALESCE(EXCLUDED.username, admins.username)
                RETURNING *
                """,
                (target_user_id, clean_username, actor_id),
            )
            row = await cur.fetchone()
            self._admin_cache_epoch += 1
            return dict(row)

    async def remove_admin(self, actor_id: int, target_user_id: int) -> bool:
        async with self._tx() as conn:
            owner_cur = await conn.execute(
                "SELECT role FROM admins WHERE user_id = %s", (actor_id,)
            )
            owner_row = await owner_cur.fetchone()
            if not owner_row or owner_row.get("role") != "owner":
                raise PermissionError("Only the owner can do that.")
            target_cur = await conn.execute(
                "SELECT role FROM admins WHERE user_id = %s", (target_user_id,)
            )
            target = await target_cur.fetchone()
            if not target:
                return False
            if target["role"] == "owner":
                raise PermissionError("Cannot remove the owner.")
            cur = await conn.execute(
                "DELETE FROM admins WHERE user_id = %s AND role != 'owner'",
                (target_user_id,),
            )
            deleted = cur.rowcount > 0
            if deleted:
                self._admin_cache_epoch += 1
            return deleted

    # ------------------------------------------------------------------
    # Categories & Sub-categories (§3)
    # ------------------------------------------------------------------
    async def list_categories(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM categories ORDER BY sort_order, id")
            return [dict(r) for r in await cur.fetchall()]

    async def get_category(self, category_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM categories WHERE id = %s", (category_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_category_by_key(self, key: str) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM categories WHERE key = %s", (key,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def set_category_visibility(
        self, category_id: int, is_visible: bool
    ) -> dict[str, Any] | None:
        """Persist public visibility toggle for a category in Postgres (survives restarts)."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                UPDATE categories
                SET is_visible = %s
                WHERE id = %s
                RETURNING *
                """,
                (bool(is_visible), int(category_id)),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_subcategories(self, category_id: int) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM subcategories WHERE category_id = %s ORDER BY sort_order, id",
                (category_id,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_subcategory(self, subcategory_id: int) -> dict[str, Any] | None:
        use_vis = self._has_column("categories", "is_visible")
        vis_expr = "COALESCE(c.is_visible, true)" if use_vis else "true"
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    f"""
                    SELECT s.*, c.key AS category_key, c.name_bn AS category_name_bn,
                           c.name_en AS category_name_en,
                           {vis_expr} AS category_is_visible
                    FROM subcategories s
                    JOIN categories c ON c.id = s.category_id
                    WHERE s.id = %s
                    """,
                    (subcategory_id,),
                )
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:
            if use_vis and self._is_undefined_column_error(exc):
                self._record_missing_column("categories", "is_visible")
                async with self._tx() as conn:
                    cur = await conn.execute(
                        """
                        SELECT s.*, c.key AS category_key, c.name_bn AS category_name_bn,
                               c.name_en AS category_name_en,
                               true AS category_is_visible
                        FROM subcategories s
                        JOIN categories c ON c.id = s.category_id
                        WHERE s.id = %s
                        """,
                        (subcategory_id,),
                    )
                    row = await cur.fetchone()
                    return dict(row) if row else None
            raise

    async def get_subcategory_by_key(self, key: str) -> dict[str, Any] | None:
        use_vis = self._has_column("categories", "is_visible")
        vis_expr = "COALESCE(c.is_visible, true)" if use_vis else "true"
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    f"""
                    SELECT s.*, c.key AS category_key, c.name_bn AS category_name_bn,
                           c.name_en AS category_name_en,
                           {vis_expr} AS category_is_visible
                    FROM subcategories s
                    JOIN categories c ON c.id = s.category_id
                    WHERE s.key = %s
                    """,
                    (key,),
                )
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:
            if use_vis and self._is_undefined_column_error(exc):
                self._record_missing_column("categories", "is_visible")
                async with self._tx() as conn:
                    cur = await conn.execute(
                        """
                        SELECT s.*, c.key AS category_key, c.name_bn AS category_name_bn,
                               c.name_en AS category_name_en,
                               true AS category_is_visible
                        FROM subcategories s
                        JOIN categories c ON c.id = s.category_id
                        WHERE s.key = %s
                        """,
                        (key,),
                    )
                    row = await cur.fetchone()
                    return dict(row) if row else None
            raise

    # ------------------------------------------------------------------
    # Events & Event Details
    # ------------------------------------------------------------------
    async def get_event(self, event_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM events WHERE id = %s::uuid", (_to_uuid_str(event_id),)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_event_by_source(
        self, source: str, source_event_id: str
    ) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM events WHERE source = %s AND source_event_id = %s",
                (source, source_event_id),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_event_by_official_url(
        self, official_url: str
    ) -> dict[str, Any] | None:
        clean = official_url.strip().rstrip("/")
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM events WHERE rtrim(official_url, '/') = %s LIMIT 1",
                (clean,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_event_detail(
        self, event_id: str | UUID, language: str
    ) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM event_details WHERE event_id = %s::uuid AND language = %s",
                (_to_uuid_str(event_id), language),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_event_with_detail(
        self, event_id: str | UUID, language: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        ev_str = _to_uuid_str(event_id)
        fallback = "en" if language == "bn" else "bn"
        use_vis = self._has_column("categories", "is_visible")
        vis_expr = "COALESCE(c.is_visible, true)" if use_vis else "true"
        sql_tpl = """
                SELECT e.*,
                       c.id AS category_id,
                       c.key AS category_key,
                       {vis_expr} AS category_is_visible,
                       COALESCE(d_req.language, d_fb.language) AS d_language,
                       COALESCE(d_req.title, d_fb.title) AS d_title,
                       COALESCE(d_req.short_title, d_fb.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_fb.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_fb.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_fb.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_fb.extra_json) AS d_extra_json
                FROM events e
                LEFT JOIN subcategories s ON s.id = e.subcategory_id
                LEFT JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_fb
                    ON d_fb.event_id = e.id AND d_fb.language = %s
                WHERE e.id = %s::uuid
                LIMIT 1
                """
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    sql_tpl.format(vis_expr=vis_expr),
                    (language, fallback, ev_str),
                )
                row = await cur.fetchone()
        except Exception as exc:
            if use_vis and self._is_undefined_column_error(exc):
                self._record_missing_column("categories", "is_visible")
                async with self._tx() as conn:
                    cur = await conn.execute(
                        sql_tpl.format(vis_expr="true"),
                        (language, fallback, ev_str),
                    )
                    row = await cur.fetchone()
            else:
                raise
        if not row or row.get("d_language") is None:
            return None
        ev_dict = dict(row)
        ev_dict["category_is_visible"] = bool(ev_dict.get("category_is_visible", True))
        detail = {
            "event_id": ev_dict["id"],
            "language": ev_dict.pop("d_language"),
            "title": ev_dict.pop("d_title") or "",
            "short_title": ev_dict.pop("d_short_title") or "",
            "how_to_join": ev_dict.pop("d_how_to_join") or "",
            "reward_text": ev_dict.pop("d_reward_text") or "",
            "rank_table_json": ev_dict.pop("d_rank_table_json") or [],
            "extra_json": ev_dict.pop("d_extra_json") or {},
        }
        return ev_dict, detail

    async def list_visible_events_for_subcategory(
        self,
        subcategory_id: int,
        language: str,
        now_utc: datetime | None = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return events for users (§2.3):
        - Exclude hidden, deleted, and needs_review
        - Ended events (tracked while running/upcoming) stay visible for 20 days after end_at
        - Sorted: Running (end_at ASC), Upcoming (start_at ASC), Ended (end_at DESC)
        """
        now_dt = now_utc or datetime.now(timezone.utc)
        ended_cutoff = now_dt - timedelta(days=EVENT_RETENTION_DAYS)
        use_vis = self._has_column("categories", "is_visible")
        vis_clause = "AND c.is_visible = true" if use_vis else ""
        sql_tpl = """
                SELECT e.*,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json
                FROM events e
                JOIN subcategories s ON s.id = e.subcategory_id
                JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.subcategory_id = %s
                  {vis_clause}
                  AND e.is_hidden = false
                  AND e.needs_review = false
                  AND e.status IN ('running', 'upcoming', 'ended')
                  AND (e.status != 'ended' OR e.end_at >= %s)
                ORDER BY
                    CASE e.status
                        WHEN 'running' THEN 0
                        WHEN 'upcoming' THEN 1
                        WHEN 'ended' THEN 2
                        ELSE 3
                    END,
                    CASE WHEN e.status = 'running' THEN e.end_at END ASC,
                    CASE WHEN e.status = 'upcoming' THEN e.start_at END ASC,
                    CASE WHEN e.status = 'ended' THEN e.end_at END DESC
                """
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    sql_tpl.format(vis_clause=vis_clause),
                    (language, subcategory_id, ended_cutoff),
                )
                rows = await cur.fetchall()
        except Exception as exc:
            if use_vis and self._is_undefined_column_error(exc):
                self._record_missing_column("categories", "is_visible")
                async with self._tx() as conn:
                    cur = await conn.execute(
                        sql_tpl.format(vis_clause=""),
                        (language, subcategory_id, ended_cutoff),
                    )
                    rows = await cur.fetchall()
            else:
                raise
        results: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for raw_row in rows:
            row = dict(raw_row)
            detail = {
                "event_id": row["id"],
                "language": language,
                "title": row.pop("d_title") or "",
                "short_title": row.pop("d_short_title") or "",
                "how_to_join": row.pop("d_how_to_join") or "",
                "reward_text": row.pop("d_reward_text") or "",
                "rank_table_json": row.pop("d_rank_table_json") or [],
                "extra_json": row.pop("d_extra_json") or {},
            }
            results.append((row, detail))
        return results

    async def list_events_for_admin(
        self, status_filter: str = "running", language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        where_clause = {
            "running": "e.status = 'running' AND e.is_hidden = false AND e.needs_review = false",
            "upcoming": "e.status = 'upcoming' AND e.is_hidden = false AND e.needs_review = false",
            "ended": "e.status = 'ended' AND e.is_hidden = false",
            "hidden": "(e.is_hidden = true OR e.status = 'hidden') AND e.status != 'deleted'",
            "deleted": "e.status = 'deleted'",
            "review": "e.needs_review = true AND e.status != 'deleted' AND e.is_hidden = false",
        }.get(status_filter, "e.status != 'deleted'")

        async with self._tx() as conn:
            cur = await conn.execute(
                f"""
                SELECT e.*,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json
                FROM events e
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE {where_clause}
                ORDER BY e.updated_at DESC
                LIMIT 50
                """,
                (language,),
            )
            results: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for row in await cur.fetchall():
                detail = {
                    "event_id": row["id"],
                    "language": language,
                    "title": row.pop("d_title") or "",
                    "short_title": row.pop("d_short_title") or "",
                    "how_to_join": row.pop("d_how_to_join") or "",
                    "reward_text": row.pop("d_reward_text") or "",
                    "rank_table_json": row.pop("d_rank_table_json") or [],
                    "extra_json": row.pop("d_extra_json") or {},
                }
                results.append((dict(row), detail))
            return results

    async def count_events_by_state(self) -> dict[str, int]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'running' AND is_hidden = false AND needs_review = false)::int AS running_events,
                    COUNT(*) FILTER (WHERE needs_review = true AND status != 'deleted' AND is_hidden = false)::int AS review_events
                FROM events
                """
            )
            return dict(await cur.fetchone())

    async def count_pending_review_by_sector(self) -> dict[str, int]:
        """Return live count of pending-review events across all 6 review sectors (incl. 0 & hidden)."""
        from bot.services.events import REVIEW_SECTOR_SPECS, classify_review_sector

        counts = {key: 0 for key, _, _, _ in REVIEW_SECTOR_SPECS}
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.event_type,
                       e.source,
                       c.key AS category_key,
                       s.key AS subcategory_key,
                       d_en.extra_json AS en_extra
                FROM events e
                LEFT JOIN subcategories s ON s.id = e.subcategory_id
                LEFT JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.needs_review = true
                  AND e.status != 'deleted'
                  AND e.is_hidden = false
                """
            )
            for row in await cur.fetchall():
                sec = classify_review_sector(
                    {"event_type": row["event_type"], "source": row["source"]},
                    category_key=row["category_key"],
                    subcategory_key=row["subcategory_key"],
                    detail={"extra_json": row["en_extra"] or {}},
                )
                counts[sec] = counts.get(sec, 0) + 1
        return counts

    async def list_pending_review_events_by_sector(
        self,
        sector_key: str,
        language: str = "en",
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """List pending-review events for a sector (or legacy category_key), newest first."""
        from bot.services.events import classify_review_sector

        if sector_key in ("binance_internal", "binance_alpha", "binance_web3"):
            return await self.list_pending_review_events_by_category(sector_key, language=language)

        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.*,
                       c.key AS category_key,
                       c.name_bn AS category_name_bn,
                       c.name_en AS category_name_en,
                       s.key AS subcategory_key,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json,
                       d_en.extra_json AS d_en_extra_json
                FROM events e
                LEFT JOIN subcategories s ON s.id = e.subcategory_id
                LEFT JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.needs_review = true
                  AND e.status != 'deleted'
                  AND e.is_hidden = false
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT 200
                """,
                (language,),
            )
            results: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for raw_row in await cur.fetchall():
                row = dict(raw_row)
                en_extra = row.pop("d_en_extra_json") or {}
                sub_key = row.pop("subcategory_key", None)
                detail = {
                    "event_id": row["id"],
                    "language": language,
                    "title": row.pop("d_title") or "",
                    "short_title": row.pop("d_short_title") or "",
                    "how_to_join": row.pop("d_how_to_join") or "",
                    "reward_text": row.pop("d_reward_text") or "",
                    "rank_table_json": row.pop("d_rank_table_json") or [],
                    "extra_json": row.pop("d_extra_json") or {},
                }
                sec = classify_review_sector(
                    row,
                    category_key=row.get("category_key"),
                    subcategory_key=sub_key,
                    detail={"extra_json": en_extra or detail["extra_json"]},
                )
                if sec == sector_key:
                    row["review_sector"] = sec
                    results.append((row, detail))
            return results

    async def count_pending_review_by_category(self) -> dict[str, int]:
        """Return live count of pending-review events per category key (includes 0-count & hidden categories)."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT c.key AS category_key,
                       COUNT(e.id)::int AS cnt
                FROM categories c
                LEFT JOIN subcategories s ON s.category_id = c.id
                LEFT JOIN events e
                    ON e.subcategory_id = s.id
                   AND e.needs_review = true
                   AND e.status != 'deleted'
                   AND e.is_hidden = false
                GROUP BY c.key, c.sort_order
                ORDER BY c.sort_order ASC
                """
            )
            return {str(r["category_key"]): int(r["cnt"] or 0) for r in await cur.fetchall()}

    async def list_pending_review_events_by_category(
        self,
        category_key: str,
        language: str = "en",
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """List pending-review events for a category, newest first (ignores category public visibility)."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.*,
                       c.key AS category_key,
                       c.name_bn AS category_name_bn,
                       c.name_en AS category_name_en,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json
                FROM events e
                JOIN subcategories s ON s.id = e.subcategory_id
                JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE c.key = %s
                  AND e.needs_review = true
                  AND e.status != 'deleted'
                  AND e.is_hidden = false
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT 100
                """,
                (language, str(category_key)),
            )
            results: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for raw_row in await cur.fetchall():
                row = dict(raw_row)
                detail = {
                    "event_id": row["id"],
                    "language": language,
                    "title": row.pop("d_title") or "",
                    "short_title": row.pop("d_short_title") or "",
                    "how_to_join": row.pop("d_how_to_join") or "",
                    "reward_text": row.pop("d_reward_text") or "",
                    "rank_table_json": row.pop("d_rank_table_json") or [],
                    "extra_json": row.pop("d_extra_json") or {},
                }
                results.append((row, detail))
            return results

    async def list_active_events_by_type(self, event_type: str) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM events
                WHERE event_type = %s
                  AND status IN ('running', 'upcoming')
                  AND is_hidden = false
                  AND needs_review = false
                ORDER BY end_at ASC
                """,
                (event_type,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_spot_events_for_event_id_setup(
        self, language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return running + upcoming published Spot Tournament events (running first, newest first)."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.*,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json
                FROM events e
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.event_type = 'spot_tournament'
                  AND e.status IN ('running', 'upcoming')
                  AND e.is_hidden = false
                  AND e.needs_review = false
                ORDER BY
                    CASE e.status WHEN 'running' THEN 0 ELSE 1 END,
                    e.start_at DESC,
                    e.created_at DESC
                """,
                (language,),
            )
            results: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for row in await cur.fetchall():
                detail = {
                    "event_id": row["id"],
                    "language": language,
                    "title": row.pop("d_title") or "",
                    "short_title": row.pop("d_short_title") or "",
                    "how_to_join": row.pop("d_how_to_join") or "",
                    "reward_text": row.pop("d_reward_text") or "",
                    "rank_table_json": row.pop("d_rank_table_json") or [],
                    "extra_json": row.pop("d_extra_json") or {},
                }
                results.append((dict(row), detail))
            return results

    async def list_running_spot_events_with_details(
        self, language: str
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Single-JOIN fetch of running Spot Trading Tournament events with details (soonest ending first)."""
        use_vis = self._has_column("categories", "is_visible")
        vis_clause = "AND c.is_visible = true" if use_vis else ""
        sql_tpl = """
                SELECT e.*,
                       COALESCE(d_req.title, d_en.title) AS d_title,
                       COALESCE(d_req.short_title, d_en.short_title) AS d_short_title,
                       COALESCE(d_req.how_to_join, d_en.how_to_join) AS d_how_to_join,
                       COALESCE(d_req.reward_text, d_en.reward_text) AS d_reward_text,
                       COALESCE(d_req.rank_table_json, d_en.rank_table_json) AS d_rank_table_json,
                       COALESCE(d_req.extra_json, d_en.extra_json) AS d_extra_json
                FROM events e
                JOIN subcategories s ON s.id = e.subcategory_id
                JOIN categories c ON c.id = s.category_id
                LEFT JOIN event_details d_req
                    ON d_req.event_id = e.id AND d_req.language = %s
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.event_type = 'spot_tournament'
                  AND e.status = 'running'
                  {vis_clause}
                  AND e.is_hidden = false
                  AND e.needs_review = false
                ORDER BY e.end_at ASC
                """
        try:
            async with self._tx() as conn:
                cur = await conn.execute(sql_tpl.format(vis_clause=vis_clause), (language,))
                rows = await cur.fetchall()
        except Exception as exc:
            if use_vis and self._is_undefined_column_error(exc):
                self._record_missing_column("categories", "is_visible")
                async with self._tx() as conn:
                    cur = await conn.execute(sql_tpl.format(vis_clause=""), (language,))
                    rows = await cur.fetchall()
            else:
                raise
        results: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for raw_row in rows:
            row = dict(raw_row)
            detail = {
                "event_id": row["id"],
                "language": language,
                "title": row.pop("d_title") or "",
                "short_title": row.pop("d_short_title") or "",
                "how_to_join": row.pop("d_how_to_join") or "",
                "reward_text": row.pop("d_reward_text") or "",
                "rank_table_json": row.pop("d_rank_table_json") or [],
                "extra_json": row.pop("d_extra_json") or {},
            }
            results.append((row, detail))
        return results

    async def list_published_non_ended_events(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM events
                WHERE status IN ('running', 'upcoming')
                  AND is_hidden = false
                  AND needs_review = false
                ORDER BY end_at ASC
                """
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_recently_ended_spot_events(
        self,
        within_hours: int = 480,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return recently ended Spot Tournament events still inside the post-end final-probe window."""
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(hours=max(1, int(within_hours)))
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM events
                WHERE event_type = 'spot_tournament'
                  AND status = 'ended'
                  AND is_hidden = false
                  AND needs_review = false
                  AND end_at >= %s
                ORDER BY end_at DESC
                """,
                (cutoff,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_ended_alpha_events_for_claim_alerts(
        self,
        lookback_days: int = 45,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return recently ended Alpha Trading events so parsed claim deadline warnings still fire."""
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(1, int(lookback_days)))
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM events
                WHERE event_type = 'alpha_trading'
                  AND status = 'ended'
                  AND is_hidden = false
                  AND needs_review = false
                  AND end_at >= %s
                ORDER BY end_at DESC
                """,
                (cutoff,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_ended_booster_events_for_claim_alerts(
        self,
        lookback_days: int = EVENT_RETENTION_DAYS,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return recently ended Booster events (within 20d) so post-end claim deadline alerts still fire."""
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(1, int(lookback_days)))
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM events
                WHERE event_type = 'booster'
                  AND status = 'ended'
                  AND is_hidden = false
                  AND needs_review = false
                  AND end_at >= %s
                ORDER BY end_at DESC
                """,
                (cutoff,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_published_non_ended_events_with_both_details(
        self,
    ) -> list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]]:
        """Single-JOIN fetch of all published non-ended events paired with both EN and BN details.

        Eliminates 1 + 2N N+1 queries in Admin Stats, Gemini BN translation backfill, and Join Guide backfill.
        """
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.*,
                       d_en.language AS en_language,
                       d_en.title AS en_title,
                       d_en.short_title AS en_short_title,
                       d_en.how_to_join AS en_how_to_join,
                       d_en.reward_text AS en_reward_text,
                       d_en.rank_table_json AS en_rank_table_json,
                       d_en.extra_json AS en_extra_json,
                       d_bn.language AS bn_language,
                       d_bn.title AS bn_title,
                       d_bn.short_title AS bn_short_title,
                       d_bn.how_to_join AS bn_how_to_join,
                       d_bn.reward_text AS bn_reward_text,
                       d_bn.rank_table_json AS bn_rank_table_json,
                       d_bn.extra_json AS bn_extra_json
                FROM events e
                LEFT JOIN event_details d_en
                    ON d_en.event_id = e.id AND d_en.language = 'en'
                LEFT JOIN event_details d_bn
                    ON d_bn.event_id = e.id AND d_bn.language = 'bn'
                WHERE e.status IN ('running', 'upcoming')
                  AND e.is_hidden = false
                  AND e.needs_review = false
                ORDER BY e.end_at ASC
                """
            )
            results: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []
            for row in await cur.fetchall():
                ev_dict = dict(row)
                en_lang = ev_dict.pop("en_language")
                en_title = ev_dict.pop("en_title")
                en_short = ev_dict.pop("en_short_title")
                en_how = ev_dict.pop("en_how_to_join")
                en_rew = ev_dict.pop("en_reward_text")
                en_rank = ev_dict.pop("en_rank_table_json")
                en_extra = ev_dict.pop("en_extra_json")

                bn_lang = ev_dict.pop("bn_language")
                bn_title = ev_dict.pop("bn_title")
                bn_short = ev_dict.pop("bn_short_title")
                bn_how = ev_dict.pop("bn_how_to_join")
                bn_rew = ev_dict.pop("bn_reward_text")
                bn_rank = ev_dict.pop("bn_rank_table_json")
                bn_extra = ev_dict.pop("bn_extra_json")

                det_en = (
                    {
                        "event_id": ev_dict["id"],
                        "language": "en",
                        "title": en_title or "",
                        "short_title": en_short or "",
                        "how_to_join": en_how or "",
                        "reward_text": en_rew or "",
                        "rank_table_json": (
                            json.loads(en_rank) if isinstance(en_rank, str) else (en_rank or [])
                        ),
                        "extra_json": (
                            json.loads(en_extra) if isinstance(en_extra, str) else (en_extra or {})
                        ),
                    }
                    if en_lang is not None
                    else None
                )
                det_bn = (
                    {
                        "event_id": ev_dict["id"],
                        "language": "bn",
                        "title": bn_title or "",
                        "short_title": bn_short or "",
                        "how_to_join": bn_how or "",
                        "reward_text": bn_rew or "",
                        "rank_table_json": (
                            json.loads(bn_rank) if isinstance(bn_rank, str) else (bn_rank or [])
                        ),
                        "extra_json": (
                            json.loads(bn_extra) if isinstance(bn_extra, str) else (bn_extra or {})
                        ),
                    }
                    if bn_lang is not None
                    else None
                )
                results.append((ev_dict, det_en, det_bn))
            return results

    async def insert_event_with_details(
        self,
        event_data: dict[str, Any],
        detail_en: dict[str, Any],
        detail_bn: dict[str, Any],
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO events (
                    source, source_event_id, subcategory_id, event_type, status,
                    is_hidden, is_manual, start_at, end_at,
                    prize_pool_text, prize_pool_amount, prize_token,
                    official_url, source_hash, locked_fields,
                    needs_review, review_reason, notify_on_change, leaderboard_url,
                    created_at, updated_at
                )
                VALUES (
                    %(source)s, %(source_event_id)s, %(subcategory_id)s, %(event_type)s, %(status)s,
                    %(is_hidden)s, %(is_manual)s, %(start_at)s, %(end_at)s,
                    %(prize_pool_text)s, %(prize_pool_amount)s, %(prize_token)s,
                    %(official_url)s, %(source_hash)s, %(locked_fields)s,
                    %(needs_review)s, %(review_reason)s, %(notify_on_change)s, %(leaderboard_url)s,
                    now(), now()
                )
                RETURNING *
                """,
                {
                    **event_data,
                    "locked_fields": Jsonb(event_data.get("locked_fields") or []),
                },
            )
            event = dict(await cur.fetchone())
            langs = ["en", "bn"]
            dets = [detail_en, detail_bn]
            await conn.execute(
                """
                INSERT INTO event_details (
                    event_id, language, title, short_title,
                    how_to_join, reward_text, rank_table_json, extra_json
                )
                SELECT %s::uuid, u.language, u.title, u.short_title,
                       u.how_to_join, u.reward_text, u.rank_table_json, u.extra_json
                FROM unnest(
                    %s::text[], %s::text[], %s::text[], %s::text[],
                    %s::text[], %s::jsonb[], %s::jsonb[]
                ) AS u(language, title, short_title, how_to_join, reward_text, rank_table_json, extra_json)
                """,
                (
                    event["id"],
                    langs,
                    [d["title"] for d in dets],
                    [d["short_title"] for d in dets],
                    [d["how_to_join"] for d in dets],
                    [d.get("reward_text", "") for d in dets],
                    [Jsonb(d.get("rank_table_json") or []) for d in dets],
                    [Jsonb(d.get("extra_json") or {}) for d in dets],
                ),
            )
            return event

    ALLOWED_EVENT_UPDATE_COLUMNS = frozenset(
        {
            "subcategory_id",
            "event_type",
            "status",
            "is_hidden",
            "start_at",
            "end_at",
            "prize_pool_text",
            "prize_pool_amount",
            "prize_token",
            "official_url",
            "source_hash",
            "locked_fields",
            "needs_review",
            "review_reason",
            "notify_on_change",
            "leaderboard_url",
        }
    )

    async def update_event_fields(
        self,
        event_id: str | UUID,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        if not fields:
            ev = await self.get_event(event_id)
            if not ev:
                raise KeyError(f"Event {event_id} not found")
            return ev
        unknown = set(fields.keys()) - self.ALLOWED_EVENT_UPDATE_COLUMNS
        if unknown:
            raise ValueError(f"Disallowed column(s) in update_event_fields: {sorted(unknown)}")
        set_clauses: list[str] = []
        values: list[Any] = []
        for col, val in fields.items():
            if col == "locked_fields":
                val = Jsonb(val)
            set_clauses.append(f"{col} = %s")
            values.append(val)
        set_clauses.append("updated_at = now()")
        values.append(_to_uuid_str(event_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE events SET {', '.join(set_clauses)} WHERE id = %s::uuid RETURNING *",
                values,
            )
            row = await cur.fetchone()
            if not row:
                raise KeyError(f"Event {event_id} not found")
            return dict(row)

    async def upsert_event_detail(
        self,
        event_id: str | UUID,
        language: str,
        detail: dict[str, Any],
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO event_details (
                    event_id, language, title, short_title,
                    how_to_join, reward_text, rank_table_json, extra_json
                )
                VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id, language) DO UPDATE
                SET title = EXCLUDED.title,
                    short_title = EXCLUDED.short_title,
                    how_to_join = EXCLUDED.how_to_join,
                    reward_text = EXCLUDED.reward_text,
                    rank_table_json = EXCLUDED.rank_table_json,
                    extra_json = EXCLUDED.extra_json
                RETURNING *
                """,
                (
                    _to_uuid_str(event_id),
                    language,
                    detail["title"],
                    detail["short_title"],
                    detail["how_to_join"],
                    detail.get("reward_text", ""),
                    Jsonb(detail.get("rank_table_json") or []),
                    Jsonb(detail.get("extra_json") or {}),
                ),
            )
            row = await cur.fetchone()
            await conn.execute(
                "UPDATE events SET updated_at = now() WHERE id = %s::uuid",
                (_to_uuid_str(event_id),),
            )
            return dict(row)

    # ------------------------------------------------------------------
    # Leaderboard Snapshots (§6)
    # ------------------------------------------------------------------
    async def get_latest_leaderboard(self, event_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM leaderboard_snapshots
                WHERE event_id = %s::uuid
                ORDER BY fetched_at DESC, id DESC
                LIMIT 1
                """,
                (_to_uuid_str(event_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def insert_leaderboard_snapshot(
        self,
        event_id: str | UUID,
        snapshot_hash: str,
        top_10: list[dict[str, Any]],
        total_participants: int | None,
        total_volume: Decimal | None,
        fetched_at: datetime | None = None,
    ) -> dict[str, Any]:
        eff_fetched = (
            fetched_at.astimezone(timezone.utc)
            if isinstance(fetched_at, datetime) and fetched_at.tzinfo is not None
            else (
                fetched_at.replace(tzinfo=timezone.utc)
                if isinstance(fetched_at, datetime)
                else None
            )
        )
        async with self._tx() as conn:
            if eff_fetched is not None:
                cur = await conn.execute(
                    """
                    INSERT INTO leaderboard_snapshots (
                        event_id, snapshot_hash, top_10_json,
                        total_participants, total_volume, fetched_at
                    )
                    VALUES (%s::uuid, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        _to_uuid_str(event_id),
                        snapshot_hash,
                        Jsonb(top_10),
                        total_participants,
                        total_volume,
                        eff_fetched,
                    ),
                )
            else:
                cur = await conn.execute(
                    """
                    INSERT INTO leaderboard_snapshots (
                        event_id, snapshot_hash, top_10_json,
                        total_participants, total_volume, fetched_at
                    )
                    VALUES (%s::uuid, %s, %s, %s, %s, now())
                    RETURNING *
                    """,
                    (
                        _to_uuid_str(event_id),
                        snapshot_hash,
                        Jsonb(top_10),
                        total_participants,
                        total_volume,
                    ),
                )
            row = await cur.fetchone()
            await conn.execute(
                "UPDATE events SET updated_at = now() WHERE id = %s::uuid",
                (_to_uuid_str(event_id),),
            )
            return dict(row)

    # ------------------------------------------------------------------
    # DeFi Vaults & Mints (§7)
    # ------------------------------------------------------------------
    async def upsert_defi_vault(self, vault: dict[str, Any]) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO defi_vaults (
                    event_id, chain_id, receipt_token, receipt_decimals,
                    deposit_token, min_deposit, start_block, last_scanned_block,
                    prize_pool_usd, share_rule
                )
                VALUES (
                    %(event_id)s::uuid, %(chain_id)s, lower(%(receipt_token)s), %(receipt_decimals)s,
                    %(deposit_token)s, %(min_deposit)s, %(start_block)s, %(last_scanned_block)s,
                    %(prize_pool_usd)s, %(share_rule)s
                )
                ON CONFLICT (event_id) DO UPDATE
                SET chain_id = EXCLUDED.chain_id,
                    receipt_token = EXCLUDED.receipt_token,
                    receipt_decimals = EXCLUDED.receipt_decimals,
                    deposit_token = EXCLUDED.deposit_token,
                    min_deposit = EXCLUDED.min_deposit,
                    start_block = EXCLUDED.start_block,
                    prize_pool_usd = EXCLUDED.prize_pool_usd,
                    share_rule = EXCLUDED.share_rule
                RETURNING *
                """,
                {**vault, "event_id": _to_uuid_str(vault["event_id"])},
            )
            row = await cur.fetchone()
            return dict(row)

    async def get_defi_vault(self, event_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM defi_vaults WHERE event_id = %s::uuid",
                (_to_uuid_str(event_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_active_defi_vaults(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT v.*
                FROM defi_vaults v
                JOIN events e ON e.id = v.event_id
                WHERE e.status IN ('running', 'upcoming')
                  AND e.is_hidden = false
                  AND e.needs_review = false
                """
            )
            return [dict(r) for r in await cur.fetchall()]

    async def insert_defi_mints_batch(
        self, event_id: str | UUID, mints: list[dict[str, Any]]
    ) -> int:
        """Insert mint events deduplicated by (event_id, tx_hash, log_index) in a single set-based query."""
        if not mints:
            return 0
        ev_str = _to_uuid_str(event_id)
        tx_hashes = [str(m["tx_hash"]).lower() for m in mints]
        log_indices = [int(m["log_index"]) for m in mints]
        block_numbers = [int(m["block_number"]) for m in mints]
        recipients = [str(m["recipient"]).lower() for m in mints]
        amounts = [Decimal(str(m["amount_raw"])) for m in mints]
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO defi_mints (
                    event_id, tx_hash, log_index, block_number,
                    recipient, amount_raw, first_seen_at
                )
                SELECT %s::uuid, u.tx_hash, u.log_index, u.block_number, u.recipient, u.amount_raw, now()
                FROM unnest(
                    %s::text[], %s::int[], %s::bigint[], %s::text[], %s::numeric[]
                ) AS u(tx_hash, log_index, block_number, recipient, amount_raw)
                ON CONFLICT (event_id, tx_hash, log_index) DO NOTHING
                """,
                (ev_str, tx_hashes, log_indices, block_numbers, recipients, amounts),
            )
            return int(cur.rowcount or 0)

    async def update_vault_last_scanned_block(
        self, event_id: str | UUID, last_scanned_block: int
    ) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                UPDATE defi_vaults
                SET last_scanned_block = GREATEST(last_scanned_block, %s)
                WHERE event_id = %s::uuid
                """,
                (last_scanned_block, _to_uuid_str(event_id)),
            )
            await conn.execute(
                "UPDATE events SET updated_at = now() WHERE id = %s::uuid",
                (_to_uuid_str(event_id),),
            )

    async def get_defi_onchain_stats(self, event_id: str | UUID) -> dict[str, Any] | None:
        ev_str = _to_uuid_str(event_id)
        async with self._tx() as conn:
            v_cur = await conn.execute(
                "SELECT * FROM defi_vaults WHERE event_id = %s::uuid",
                (ev_str,),
            )
            vault_row = await v_cur.fetchone()
            if not vault_row:
                return None
            vault = dict(vault_row)
            decimals = int(vault["receipt_decimals"])
            scale = Decimal(10) ** decimals
            min_dep = Decimal(str(vault["min_deposit"]))
            low_band = min_dep * Decimal("0.9") * scale
            high_band = min_dep * Decimal("1.1") * scale

            cur = await conn.execute(
                """
                SELECT
                    COUNT(*)::bigint AS mint_events,
                    COUNT(DISTINCT recipient)::bigint AS unique_participants,
                    COALESCE(SUM(amount_raw), 0)::numeric AS total_raw,
                    COUNT(*) FILTER (WHERE amount_raw BETWEEN %s AND %s)::bigint AS typical_joins
                FROM defi_mints
                WHERE event_id = %s::uuid
                """,
                (low_band, high_band, ev_str),
            )
            row = dict(await cur.fetchone())

        total_minted = Decimal(str(row["total_raw"])) / scale
        unique_participants = int(row["unique_participants"])
        est_reward: Decimal | None = None
        if (
            vault.get("share_rule") == "equal"
            and vault.get("prize_pool_usd") is not None
            and unique_participants > 0
        ):
            est_reward = Decimal(str(vault["prize_pool_usd"])) / Decimal(unique_participants)

        return {
            "mint_events": int(row["mint_events"]),
            "unique_participants": unique_participants,
            "total_minted": total_minted,
            "typical_joins": int(row["typical_joins"]),
            "estimated_reward_per_person": est_reward,
            "last_scanned_block": int(vault["last_scanned_block"]),
        }

    # ------------------------------------------------------------------
    # Notifications Log & Atomic Claims / Per-User Delivery Deduplication
    # ------------------------------------------------------------------
    async def has_notification_been_sent(
        self, event_id: str | UUID | None, kind: str, dedupe_key: str
    ) -> bool:
        ev_uuid = _to_uuid_str(event_id)
        async with self._tx() as conn:
            if ev_uuid is None:
                cur = await conn.execute(
                    """
                    SELECT 1 FROM notifications_log
                    WHERE event_id IS NULL AND kind = %s AND dedupe_key = %s
                    LIMIT 1
                    """,
                    (kind, dedupe_key),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT 1 FROM notifications_log
                    WHERE event_id = %s::uuid AND kind = %s AND dedupe_key = %s
                    LIMIT 1
                    """,
                    (ev_uuid, kind, dedupe_key),
                )
            return (await cur.fetchone()) is not None

    async def list_sent_notification_keys_for_events(
        self, event_ids: list[str | UUID]
    ) -> set[tuple[str, str, str]]:
        """Batch-fetch sent (event_id, kind, dedupe_key) tuples for active events in 1 query."""
        ids = [_to_uuid_str(eid) for eid in event_ids if eid is not None]
        if not ids:
            return set()
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT event_id::text AS event_id, kind, dedupe_key
                FROM notifications_log
                WHERE event_id = ANY(%s::uuid[])
                  AND dedupe_key IS NOT NULL
                """,
                (ids,),
            )
            return {
                (str(r["event_id"]), str(r["kind"]), str(r["dedupe_key"]))
                for r in await cur.fetchall()
            }

    async def claim_notification(
        self,
        event_id: str | UUID | None,
        kind: str,
        dedupe_key: str,
        *,
        legacy_dedupe_keys: list[str] | tuple[str, ...] | None = None,
        suppressed: bool = False,
        suppressed_reason: str | None = None,
        force_resume: bool = False,
    ) -> dict[str, Any]:
        """Atomically claim a notification identity BEFORE sending via unique DB constraint.

        Returns {"claimed": bool, "claim_id": int | None, "status": str, "resumed": bool}.
        Never fails open on DB/constraint errors: returns claimed=False so duplicates cannot fire.
        """
        ev_uuid = _to_uuid_str(event_id)
        legacy_keys = [str(k) for k in (legacy_dedupe_keys or ()) if k and str(k) != dedupe_key]
        initial_status = "suppressed" if suppressed else "sending"
        use_status = self._has_column("notifications_log", "status") and self._has_column(
            "notifications_log", "updated_at"
        )
        use_suppressed = self._has_column("notifications_log", "suppressed") and self._has_column(
            "notifications_log", "suppressed_reason"
        )

        for _attempt in range(2):
            try:
                async with self._tx() as conn:
                    # Upgrade-safety: never re-fire if a v2.2.4 legacy dedupe key already exists.
                    if legacy_keys and ev_uuid is not None:
                        leg_cur = await conn.execute(
                            """
                            SELECT id FROM notifications_log
                            WHERE event_id = %s::uuid AND kind = %s AND dedupe_key = ANY(%s)
                            LIMIT 1
                            """,
                            (ev_uuid, kind, legacy_keys),
                        )
                        leg_row = await leg_cur.fetchone()
                        if leg_row is not None:
                            return {
                                "claimed": False,
                                "claim_id": int(leg_row["id"]),
                                "status": "sent",
                                "resumed": False,
                            }

                    if use_status and use_suppressed:
                        cur = await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count,
                                suppressed, suppressed_reason, status, updated_at
                            )
                            VALUES (%s::uuid, %s, %s, now(), 0, 0, %s, %s, %s, now())
                            ON CONFLICT DO NOTHING
                            RETURNING id, status
                            """,
                            (
                                ev_uuid,
                                kind,
                                dedupe_key,
                                bool(suppressed),
                                suppressed_reason,
                                initial_status,
                            ),
                        )
                    elif use_suppressed:
                        cur = await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count,
                                suppressed, suppressed_reason
                            )
                            VALUES (%s::uuid, %s, %s, now(), 0, 0, %s, %s)
                            ON CONFLICT DO NOTHING
                            RETURNING id
                            """,
                            (ev_uuid, kind, dedupe_key, bool(suppressed), suppressed_reason),
                        )
                    else:
                        cur = await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count
                            )
                            VALUES (%s::uuid, %s, %s, now(), 0, 0)
                            ON CONFLICT DO NOTHING
                            RETURNING id
                            """,
                            (ev_uuid, kind, dedupe_key),
                        )

                    inserted = await cur.fetchone()
                    if inserted is not None:
                        return {
                            "claimed": not suppressed,
                            "claim_id": int(inserted["id"]),
                            "status": str(inserted.get("status") or initial_status),
                            "resumed": False,
                        }

                    # Row already exists: inspect status for safe skip vs interrupted crash resume
                    if use_status:
                        if ev_uuid is None:
                            ex_cur = await conn.execute(
                                """
                                SELECT id, status, updated_at FROM notifications_log
                                WHERE event_id IS NULL AND kind = %s AND dedupe_key = %s
                                LIMIT 1
                                """,
                                (kind, dedupe_key),
                            )
                        else:
                            ex_cur = await conn.execute(
                                """
                                SELECT id, status, updated_at FROM notifications_log
                                WHERE event_id = %s::uuid AND kind = %s AND dedupe_key = %s
                                LIMIT 1
                                """,
                                (ev_uuid, kind, dedupe_key),
                            )
                    else:
                        if ev_uuid is None:
                            ex_cur = await conn.execute(
                                """
                                SELECT id FROM notifications_log
                                WHERE event_id IS NULL AND kind = %s AND dedupe_key = %s
                                LIMIT 1
                                """,
                                (kind, dedupe_key),
                            )
                        else:
                            ex_cur = await conn.execute(
                                """
                                SELECT id FROM notifications_log
                                WHERE event_id = %s::uuid AND kind = %s AND dedupe_key = %s
                                LIMIT 1
                                """,
                                (ev_uuid, kind, dedupe_key),
                            )

                    ex_row = await ex_cur.fetchone()
                    if ex_row is None:
                        return {"claimed": False, "claim_id": None, "status": "sent", "resumed": False}

                    ex_id = int(ex_row["id"])
                    ex_status = str(ex_row.get("status") or "sent") if use_status else "sent"
                    if suppressed or not use_status or ex_status in ("sent", "suppressed", "failed"):
                        return {"claimed": False, "claim_id": ex_id, "status": ex_status, "resumed": False}

                    # Candidate for crash-recovery resume ('claimed' = aborted mid-run; stale 'sending' >= 120s; or startup force_resume)
                    if force_resume:
                        res_cur = await conn.execute(
                            """
                            UPDATE notifications_log
                            SET status = 'sending', updated_at = now()
                            WHERE id = %s AND status IN ('claimed', 'sending')
                            RETURNING id
                            """,
                            (ex_id,),
                        )
                    else:
                        res_cur = await conn.execute(
                            """
                            UPDATE notifications_log
                            SET status = 'sending', updated_at = now()
                            WHERE id = %s
                              AND (
                                  status = 'claimed'
                                  OR (status = 'sending' AND updated_at <= now() - interval '120 seconds')
                              )
                            RETURNING id
                            """,
                            (ex_id,),
                        )
                    res_row = await res_cur.fetchone()
                    if res_row is not None:
                        return {"claimed": True, "claim_id": ex_id, "status": "sending", "resumed": True}
                    return {"claimed": False, "claim_id": ex_id, "status": ex_status, "resumed": False}
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("notifications_log", "status")
                    self._record_missing_column("notifications_log", "updated_at")
                    self._record_missing_column("notifications_log", "suppressed")
                    self._record_missing_column("notifications_log", "suppressed_reason")
                    use_status = False
                    use_suppressed = False
                    continue
                if "notifications_log_kind_check" in str(exc).lower():
                    logger.error(
                        "notifications_log_kind_check rejected kind=%s during claim; re-run db/schema.sql",
                        kind,
                    )
                    return {"claimed": False, "claim_id": None, "status": "error", "resumed": False}
                raise
        return {"claimed": False, "claim_id": None, "status": "error", "resumed": False}

    async def update_notification_claim(
        self,
        claim_id: int | None,
        *,
        status: str | None = None,
        sent_count: int | None = None,
        failed_count: int | None = None,
        suppressed: bool | None = None,
        suppressed_reason: str | None = None,
    ) -> None:
        if claim_id is None:
            return
        use_status = self._has_column("notifications_log", "status") and self._has_column(
            "notifications_log", "updated_at"
        )
        use_suppressed = self._has_column("notifications_log", "suppressed") and self._has_column(
            "notifications_log", "suppressed_reason"
        )
        for _attempt in range(2):
            sets: list[str] = []
            params: list[Any] = []
            if sent_count is not None:
                sets.append("sent_count = %s")
                params.append(int(sent_count))
            if failed_count is not None:
                sets.append("failed_count = %s")
                params.append(int(failed_count))
            if status is not None and use_status:
                sets.append("status = %s")
                params.append(str(status))
            if use_status:
                sets.append("updated_at = now()")
            if suppressed is not None and use_suppressed:
                sets.append("suppressed = %s")
                params.append(bool(suppressed))
            if suppressed_reason is not None and use_suppressed:
                sets.append("suppressed_reason = %s")
                params.append(suppressed_reason)
            if not sets:
                return
            params.append(int(claim_id))
            try:
                async with self._tx() as conn:
                    await conn.execute(
                        f"UPDATE notifications_log SET {', '.join(sets)} WHERE id = %s",
                        tuple(params),
                    )
                return
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("notifications_log", "status")
                    self._record_missing_column("notifications_log", "updated_at")
                    self._record_missing_column("notifications_log", "suppressed")
                    self._record_missing_column("notifications_log", "suppressed_reason")
                    use_status = False
                    use_suppressed = False
                    continue
                raise

    async def list_incomplete_notification_claims(
        self, *, max_age_hours: int = 24, limit: int = 50
    ) -> list[dict[str, Any]]:
        if not self._has_column("notifications_log", "status"):
            return []
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    SELECT id, event_id::text AS event_id, kind, dedupe_key, status,
                           sent_count, failed_count, sent_at, updated_at
                    FROM notifications_log
                    WHERE status IN ('claimed', 'sending')
                      AND dedupe_key IS NOT NULL
                      AND sent_at >= now() - make_interval(hours => %s)
                    ORDER BY sent_at ASC
                    LIMIT %s
                    """,
                    (max(1, int(max_age_hours)), max(1, int(limit))),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:
            if self._is_undefined_column_error(exc):
                self._record_missing_column("notifications_log", "status")
                return []
            raise

    async def claim_user_notification_delivery(
        self,
        *,
        claim_id: int | None,
        event_id: str | UUID | None,
        kind: str,
        dedupe_key: str,
        user_id: int,
        retry_failed: bool = False,
    ) -> bool:
        """Atomically claim per-(identity, user_id) delivery before calling Telegram send_message."""
        if "notification_deliveries" in self.missing_tables:
            return True
        ev_uuid = _to_uuid_str(event_id)
        scope_key = ev_uuid or "global"
        uid = int(user_id)
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO notification_deliveries (
                        claim_id, event_id, scope_key, kind, dedupe_key, user_id,
                        status, created_at, updated_at
                    )
                    VALUES (%s, %s::uuid, %s, %s, %s, %s, 'claimed', now(), now())
                    ON CONFLICT (scope_key, kind, dedupe_key, user_id) DO NOTHING
                    RETURNING id
                    """,
                    (claim_id, ev_uuid, scope_key, kind, dedupe_key, uid),
                )
                if (await cur.fetchone()) is not None:
                    return True
                if not retry_failed:
                    return False
                r_cur = await conn.execute(
                    """
                    UPDATE notification_deliveries
                    SET status = 'claimed', updated_at = now()
                    WHERE scope_key = %s AND kind = %s AND dedupe_key = %s AND user_id = %s
                      AND status = 'failed'
                    RETURNING id
                    """,
                    (scope_key, kind, dedupe_key, uid),
                )
                return (await r_cur.fetchone()) is not None
        except Exception as exc:
            if self._is_undefined_table_error(exc):
                self._record_missing_table("notification_deliveries")
                return True
            raise

    async def mark_user_notification_delivery(
        self,
        *,
        event_id: str | UUID | None,
        kind: str,
        dedupe_key: str,
        user_id: int,
        status: str,
    ) -> None:
        if "notification_deliveries" in self.missing_tables:
            return
        scope_key = _to_uuid_str(event_id) or "global"
        try:
            async with self._tx() as conn:
                await conn.execute(
                    """
                    UPDATE notification_deliveries
                    SET status = %s, updated_at = now()
                    WHERE scope_key = %s AND kind = %s AND dedupe_key = %s AND user_id = %s
                    """,
                    (str(status), scope_key, kind, dedupe_key, int(user_id)),
                )
        except Exception as exc:
            if self._is_undefined_table_error(exc):
                self._record_missing_table("notification_deliveries")
                return
            raise

    async def log_notification(
        self,
        event_id: str | UUID | None,
        kind: str,
        dedupe_key: str | None,
        sent_count: int,
        failed_count: int,
        *,
        suppressed: bool = False,
        suppressed_reason: str | None = None,
    ) -> bool:
        use_suppressed = self._has_column("notifications_log", "suppressed") and self._has_column(
            "notifications_log", "suppressed_reason"
        )
        use_status = self._has_column("notifications_log", "status") and self._has_column(
            "notifications_log", "updated_at"
        )
        final_status = "suppressed" if suppressed else ("sent" if (sent_count > 0 or failed_count == 0) else "failed")
        ev_uuid = _to_uuid_str(event_id)
        for _attempt in range(2):
            try:
                async with self._tx() as conn:
                    if use_status and use_suppressed:
                        await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count,
                                suppressed, suppressed_reason, status, updated_at
                            )
                            VALUES (%s::uuid, %s, %s, now(), %s, %s, %s, %s, %s, now())
                            ON CONFLICT DO NOTHING
                            """,
                            (
                                ev_uuid,
                                kind,
                                dedupe_key,
                                sent_count,
                                failed_count,
                                bool(suppressed),
                                suppressed_reason,
                                final_status,
                            ),
                        )
                    elif use_suppressed:
                        await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count,
                                suppressed, suppressed_reason
                            )
                            VALUES (%s::uuid, %s, %s, now(), %s, %s, %s, %s)
                            ON CONFLICT DO NOTHING
                            """,
                            (
                                ev_uuid,
                                kind,
                                dedupe_key,
                                sent_count,
                                failed_count,
                                bool(suppressed),
                                suppressed_reason,
                            ),
                        )
                    else:
                        await conn.execute(
                            """
                            INSERT INTO notifications_log (
                                event_id, kind, dedupe_key, sent_at, sent_count, failed_count
                            )
                            VALUES (%s::uuid, %s, %s, now(), %s, %s)
                            ON CONFLICT DO NOTHING
                            """,
                            (ev_uuid, kind, dedupe_key, sent_count, failed_count),
                        )
                return True
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("notifications_log", "status")
                    self._record_missing_column("notifications_log", "updated_at")
                    self._record_missing_column("notifications_log", "suppressed")
                    self._record_missing_column("notifications_log", "suppressed_reason")
                    use_status = False
                    use_suppressed = False
                    continue
                if "notifications_log_kind_check" in str(exc).lower():
                    logger.error(
                        "notifications_log_kind_check missing kind=%s; re-run db/schema.sql",
                        kind,
                    )
                    return False
                raise
        return False

    # ------------------------------------------------------------------
    # Audit Log & Checker State
    # ------------------------------------------------------------------
    async def log_audit(
        self,
        admin_id: int,
        action: str,
        event_id: str | UUID | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO audit_log (admin_id, action, event_id, details, created_at)
                VALUES (%s, %s, %s::uuid, %s, now())
                """,
                (admin_id, action, _to_uuid_str(event_id), Jsonb(details or {})),
            )

    async def record_checker_run(
        self, checker_name: str, success: bool, error_msg: str | None = None
    ) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO checker_state (
                    checker_name, last_run_at, last_success_at, last_error, consecutive_failures
                )
                VALUES (
                    %s, now(),
                    CASE WHEN %s THEN now() ELSE NULL END,
                    %s,
                    CASE WHEN %s THEN 0 ELSE 1 END
                )
                ON CONFLICT (checker_name) DO UPDATE
                SET last_run_at = now(),
                    last_success_at = CASE WHEN %s THEN now() ELSE checker_state.last_success_at END,
                    last_error = CASE WHEN %s THEN NULL ELSE %s END,
                    consecutive_failures = CASE WHEN %s THEN 0 ELSE checker_state.consecutive_failures + 1 END
                """,
                (
                    checker_name,
                    success,
                    error_msg,
                    success,
                    success,
                    success,
                    error_msg,
                    success,
                ),
            )

    async def get_last_check_time(self) -> datetime | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT MAX(last_run_at) AS last_run FROM checker_state"
            )
            row = await cur.fetchone()
            return row["last_run"] if row else None

    async def list_checker_states(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM checker_state ORDER BY checker_name"
            )
            return [dict(r) for r in await cur.fetchall()]

    async def delete_retired_checker_states(
        self, names: tuple[str, ...] | list[str] = ("alpha", "web3")
    ) -> int:
        clean = [str(n).strip() for n in (names or ()) if str(n).strip()]
        if not clean:
            return 0
        async with self._tx() as conn:
            cur = await conn.execute(
                "DELETE FROM checker_state WHERE checker_name = ANY(%s)",
                (clean,),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    # ------------------------------------------------------------------
    # Admin-Only Error Logs (deduped, paginated, retention-pruned)
    # ------------------------------------------------------------------
    async def upsert_error_log(
        self,
        *,
        log_id: str,
        dedupe_hash: str,
        severity: str,
        component: str,
        event_id: str | UUID | None,
        event_name: str | None,
        error_type: str,
        error_message: str,
        traceback_short: str,
        bot_action: str,
        retry_count: int = 0,
        now_utc: datetime | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert new error log OR increment occurrence_count on existing dedupe_hash.

        Returns (row_dict, is_new).
        """
        ts = now_utc or datetime.now(timezone.utc)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM error_logs
                WHERE dedupe_hash = %s
                ORDER BY last_seen_at DESC, id DESC
                LIMIT 1
                """,
                (dedupe_hash,),
            )
            existing = await cur.fetchone()
            if existing is not None:
                cur2 = await conn.execute(
                    """
                    UPDATE error_logs
                    SET occurrence_count = occurrence_count + 1,
                        last_seen_at = %s,
                        retry_count = GREATEST(retry_count, %s),
                        bot_action = CASE WHEN %s != '' THEN %s ELSE bot_action END,
                        traceback_short = CASE WHEN %s != '' THEN %s ELSE traceback_short END,
                        severity = CASE
                            WHEN %s = 'CRITICAL' OR severity = 'CRITICAL' THEN 'CRITICAL'
                            WHEN %s = 'ERROR' OR severity = 'ERROR' THEN 'ERROR'
                            WHEN %s = 'WARNING' OR severity = 'WARNING' THEN 'WARNING'
                            ELSE severity
                        END
                    WHERE id = %s
                    RETURNING *
                    """,
                    (
                        ts,
                        int(retry_count),
                        bot_action,
                        bot_action,
                        traceback_short,
                        traceback_short,
                        severity,
                        severity,
                        severity,
                        existing["id"],
                    ),
                )
                updated_row = await cur2.fetchone()
                if updated_row is not None:
                    return dict(updated_row), False

            cur3 = await conn.execute(
                """
                INSERT INTO error_logs (
                    log_id, dedupe_hash, severity, component,
                    event_id, event_name, error_type, error_message,
                    traceback_short, bot_action, retry_count,
                    occurrence_count, first_seen_at, last_seen_at
                )
                VALUES (
                    %s, %s, %s, %s,
                    %s::uuid, %s, %s, %s,
                    %s, %s, %s,
                    1, %s, %s
                )
                RETURNING *
                """,
                (
                    log_id,
                    dedupe_hash,
                    severity,
                    component,
                    _to_uuid_str(event_id),
                    event_name,
                    error_type,
                    error_message,
                    traceback_short,
                    bot_action,
                    int(retry_count),
                    ts,
                    ts,
                ),
            )
            created = dict(await cur3.fetchone())
            return created, True

    async def get_error_log(self, log_id: str) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM error_logs WHERE log_id = %s LIMIT 1", (log_id,)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_error_logs(
        self,
        filter_key: str = "all",
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where_sql = {
            "all": "TRUE",
            "critical": "severity = 'CRITICAL'",
            "error": "severity = 'ERROR'",
            "warning": "severity = 'WARNING'",
            "checker": "component IN ('announcements', 'alpha', 'web3', 'leaderboard', 'onchain')",
            "telegram": "component IN ('telegram', 'notify')",
            "db": "component = 'db'",
        }.get(filter_key, "TRUE")

        async with self._tx() as conn:
            c_cur = await conn.execute(
                f"SELECT COUNT(*)::int AS cnt FROM error_logs WHERE {where_sql}"
            )
            total = int((await c_cur.fetchone())["cnt"])
            cur = await conn.execute(
                f"""
                SELECT * FROM error_logs
                WHERE {where_sql}
                ORDER BY last_seen_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (int(limit), int(offset)),
            )
            return [dict(r) for r in await cur.fetchall()], total

    async def get_error_logs_summary(
        self, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        since_24h = now_dt - timedelta(hours=24)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE severity = 'CRITICAL' AND last_seen_at >= %s)::int AS critical_24h,
                    COUNT(*) FILTER (WHERE severity = 'ERROR' AND last_seen_at >= %s)::int AS error_24h,
                    COUNT(*) FILTER (WHERE severity = 'WARNING' AND last_seen_at >= %s)::int AS warning_24h,
                    COUNT(*) FILTER (WHERE severity = 'INFO' AND last_seen_at >= %s)::int AS info_24h,
                    MAX(last_seen_at) FILTER (WHERE severity = 'CRITICAL') AS last_critical_at,
                    COUNT(*)::int AS total_rows
                FROM error_logs
                """,
                (since_24h, since_24h, since_24h, since_24h),
            )
            summary = dict(await cur.fetchone())
            cs_cur = await conn.execute(
                "SELECT * FROM checker_state ORDER BY checker_name"
            )
            summary["checkers"] = [dict(r) for r in await cs_cur.fetchall()]
            return summary

    async def clear_error_logs(self, actor_id: int) -> int:
        async with self._tx() as conn:
            owner_cur = await conn.execute(
                "SELECT role FROM admins WHERE user_id = %s", (actor_id,)
            )
            owner_row = await owner_cur.fetchone()
            if not owner_row or owner_row.get("role") != "owner":
                raise PermissionError("Only the owner can do that.")
            cur = await conn.execute("DELETE FROM error_logs")
            return cur.rowcount

    async def prune_error_logs(
        self,
        *,
        now_utc: datetime | None = None,
        info_warn_days: int = 14,
        err_crit_days: int = 60,
        max_rows: int = 10_000,
    ) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        iw_cutoff = now_dt - timedelta(days=info_warn_days)
        ec_cutoff = now_dt - timedelta(days=err_crit_days)
        deleted = 0
        async with self._tx() as conn:
            cur1 = await conn.execute(
                """
                DELETE FROM error_logs
                WHERE (severity IN ('INFO', 'WARNING') AND last_seen_at < %s)
                   OR (severity IN ('ERROR', 'CRITICAL') AND last_seen_at < %s)
                """,
                (iw_cutoff, ec_cutoff),
            )
            deleted += cur1.rowcount
            cur2 = await conn.execute(
                """
                DELETE FROM error_logs
                WHERE id IN (
                    SELECT id FROM error_logs
                    ORDER BY last_seen_at DESC, id DESC
                    OFFSET %s
                )
                """,
                (int(max_rows),),
            )
            deleted += cur2.rowcount
        return deleted

    # ------------------------------------------------------------------
    # Per-User Durable Reply-Keyboard Sessions
    # ------------------------------------------------------------------
    async def save_user_session(
        self,
        user_id: int,
        *,
        screen: str,
        language: str | None,
        button_map: dict[str, Any],
        keyboard_rows: list[list[str]],
        state_json: dict[str, Any] | None = None,
        ttl_seconds: int = 86_400,
        screen_message_id: Any = _UNSET,
        screen_message_sent_at: Any = _UNSET,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=ttl_seconds)
        state_payload = dict(state_json or {})
        update_msg_cols = screen_message_id is not _UNSET or screen_message_sent_at is not _UNSET
        msg_id_val = None if screen_message_id is _UNSET else screen_message_id
        msg_ts_val = None if screen_message_sent_at is _UNSET else screen_message_sent_at
        if update_msg_cols:
            if msg_id_val is not None:
                state_payload["_screen_msg_id"] = int(msg_id_val)
            else:
                state_payload.pop("_screen_msg_id", None)
            if isinstance(msg_ts_val, datetime):
                state_payload["_screen_msg_sent_at"] = msg_ts_val.astimezone(timezone.utc).isoformat()
            elif msg_ts_val is None:
                state_payload.pop("_screen_msg_sent_at", None)

        use_msg_cols = (
            self._has_column("user_sessions", "screen_message_id")
            and self._has_column("user_sessions", "screen_message_sent_at")
        )

        if use_msg_cols:
            try:
                async with self._tx() as conn:
                    if update_msg_cols:
                        cur = await conn.execute(
                            """
                            WITH prev AS (
                                SELECT screen_message_id AS _prev_screen_message_id,
                                       screen_message_sent_at AS _prev_screen_message_sent_at,
                                       state_json->>'_screen_msg_id' AS _prev_state_msg_id,
                                       state_json->>'_screen_msg_sent_at' AS _prev_state_msg_sent_at,
                                       state_json->'_extra_screen_msgs' AS _prev_extra_screen_msgs
                                FROM user_sessions
                                WHERE user_id = %s
                            ),
                            upserted AS (
                                INSERT INTO user_sessions (
                                    user_id, screen, language, button_map, keyboard_rows,
                                    state_json, screen_message_id, screen_message_sent_at,
                                    updated_at, expires_at
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                ON CONFLICT (user_id) DO UPDATE
                                SET screen = EXCLUDED.screen,
                                    language = EXCLUDED.language,
                                    button_map = EXCLUDED.button_map,
                                    keyboard_rows = EXCLUDED.keyboard_rows,
                                    state_json = EXCLUDED.state_json,
                                    screen_message_id = EXCLUDED.screen_message_id,
                                    screen_message_sent_at = EXCLUDED.screen_message_sent_at,
                                    updated_at = EXCLUDED.updated_at,
                                    expires_at = EXCLUDED.expires_at
                                RETURNING *
                            )
                            SELECT u.*,
                                   p._prev_screen_message_id,
                                   p._prev_screen_message_sent_at,
                                   p._prev_state_msg_id,
                                   p._prev_state_msg_sent_at,
                                   p._prev_extra_screen_msgs
                            FROM upserted u
                            LEFT JOIN prev p ON true
                            """,
                            (
                                user_id,
                                user_id,
                                screen,
                                language,
                                Jsonb(button_map),
                                Jsonb(keyboard_rows),
                                Jsonb(state_payload),
                                int(msg_id_val) if msg_id_val is not None else None,
                                msg_ts_val,
                                now,
                                expires,
                            ),
                        )
                    else:
                        # Preserve existing screen_message_id / screen_message_sent_at (e.g. notifications)
                        cur = await conn.execute(
                            """
                            INSERT INTO user_sessions (
                                user_id, screen, language, button_map, keyboard_rows,
                                state_json, updated_at, expires_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (user_id) DO UPDATE
                            SET screen = EXCLUDED.screen,
                                language = EXCLUDED.language,
                                button_map = EXCLUDED.button_map,
                                keyboard_rows = EXCLUDED.keyboard_rows,
                                state_json = EXCLUDED.state_json,
                                updated_at = EXCLUDED.updated_at,
                                expires_at = EXCLUDED.expires_at
                            RETURNING *
                            """,
                            (
                                user_id,
                                screen,
                                language,
                                Jsonb(button_map),
                                Jsonb(keyboard_rows),
                                Jsonb(state_payload),
                                now,
                                expires,
                            ),
                        )
                    row = await cur.fetchone()
                    out = dict(row)
                    if out.get("_prev_screen_message_id") is None and out.get("_prev_state_msg_id") is not None:
                        try:
                            out["_prev_screen_message_id"] = int(out["_prev_state_msg_id"])
                        except (TypeError, ValueError):
                            pass
                    if out.get("_prev_screen_message_sent_at") is None and out.get("_prev_state_msg_sent_at"):
                        out["_prev_screen_message_sent_at"] = out["_prev_state_msg_sent_at"]
                    out.pop("_prev_state_msg_id", None)
                    out.pop("_prev_state_msg_sent_at", None)
                    return out
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("user_sessions", "screen_message_id")
                    self._record_missing_column("user_sessions", "screen_message_sent_at")
                else:
                    raise

        # Graceful fallback on unmigrated live DB (stores screen_message_id inside state_json)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                WITH prev AS (
                    SELECT state_json->>'_screen_msg_id' AS _prev_state_msg_id,
                           state_json->>'_screen_msg_sent_at' AS _prev_state_msg_sent_at,
                           state_json->'_extra_screen_msgs' AS _prev_extra_screen_msgs
                    FROM user_sessions
                    WHERE user_id = %s
                ),
                upserted AS (
                    INSERT INTO user_sessions (
                        user_id, screen, language, button_map, keyboard_rows,
                        state_json, updated_at, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE
                    SET screen = EXCLUDED.screen,
                        language = EXCLUDED.language,
                        button_map = EXCLUDED.button_map,
                        keyboard_rows = EXCLUDED.keyboard_rows,
                        state_json = EXCLUDED.state_json,
                        updated_at = EXCLUDED.updated_at,
                        expires_at = EXCLUDED.expires_at
                    RETURNING *
                )
                SELECT u.*,
                       p._prev_state_msg_id,
                       p._prev_state_msg_sent_at,
                       p._prev_extra_screen_msgs
                FROM upserted u
                LEFT JOIN prev p ON true
                """,
                (
                    user_id,
                    user_id,
                    screen,
                    language,
                    Jsonb(button_map),
                    Jsonb(keyboard_rows),
                    Jsonb(state_payload),
                    now,
                    expires,
                ),
            )
            row = await cur.fetchone()
            out = dict(row)
            if update_msg_cols:
                out["screen_message_id"] = int(msg_id_val) if msg_id_val is not None else None
                out["screen_message_sent_at"] = msg_ts_val
            raw_prev_mid = out.pop("_prev_state_msg_id", None)
            if raw_prev_mid is not None:
                try:
                    out["_prev_screen_message_id"] = int(raw_prev_mid)
                except (TypeError, ValueError):
                    pass
            raw_prev_ts = out.pop("_prev_state_msg_sent_at", None)
            if raw_prev_ts is not None:
                out["_prev_screen_message_sent_at"] = raw_prev_ts
            return out

    async def update_user_session_screen_message(
        self,
        user_id: int,
        *,
        screen_message_id: Any = _UNSET,
        screen_message_sent_at: Any = _UNSET,
        extra_delete_ids: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Update tracked screen message ID/timestamp (or pending transient IDs) without changing screen/button_map."""
        now = datetime.now(timezone.utc)
        use_msg_cols = (
            self._has_column("user_sessions", "screen_message_id")
            and self._has_column("user_sessions", "screen_message_sent_at")
        )
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_sessions WHERE user_id = %s LIMIT 1",
                (int(user_id),),
            )
            existing = await cur.fetchone()
            if existing is None:
                return None
            row_d = dict(existing)
            st = dict(row_d.get("state_json") or {})
            if screen_message_id is not _UNSET:
                if screen_message_id is not None:
                    st["_screen_msg_id"] = int(screen_message_id)
                else:
                    st.pop("_screen_msg_id", None)
            if screen_message_sent_at is not _UNSET:
                if isinstance(screen_message_sent_at, datetime):
                    st["_screen_msg_sent_at"] = screen_message_sent_at.astimezone(timezone.utc).isoformat()
                elif screen_message_sent_at is None:
                    st.pop("_screen_msg_sent_at", None)
            if extra_delete_ids is not None:
                if extra_delete_ids:
                    st["_extra_screen_msgs"] = extra_delete_ids[-10:]
                else:
                    st.pop("_extra_screen_msgs", None)

            new_mid = (
                row_d.get("screen_message_id")
                if screen_message_id is _UNSET
                else (int(screen_message_id) if screen_message_id is not None else None)
            )
            new_ts = (
                row_d.get("screen_message_sent_at")
                if screen_message_sent_at is _UNSET
                else screen_message_sent_at
            )
            if use_msg_cols:
                try:
                    u_cur = await conn.execute(
                        """
                        UPDATE user_sessions
                        SET state_json = %s,
                            screen_message_id = %s,
                            screen_message_sent_at = %s,
                            updated_at = %s
                        WHERE user_id = %s
                        RETURNING *
                        """,
                        (Jsonb(st), new_mid, new_ts, now, int(user_id)),
                    )
                    updated = await u_cur.fetchone()
                    return dict(updated) if updated else None
                except Exception as exc:
                    if self._is_undefined_column_error(exc):
                        self._record_missing_column("user_sessions", "screen_message_id")
                        self._record_missing_column("user_sessions", "screen_message_sent_at")
                    else:
                        raise
            u_cur = await conn.execute(
                """
                UPDATE user_sessions
                SET state_json = %s,
                    updated_at = %s
                WHERE user_id = %s
                RETURNING *
                """,
                (Jsonb(st), now, int(user_id)),
            )
            updated = await u_cur.fetchone()
            return dict(updated) if updated else None

    async def get_user_session(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_sessions WHERE user_id = %s LIMIT 1",
                (user_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_user_sessions_batch(
        self, user_ids: Iterable[int]
    ) -> dict[int, dict[str, Any]]:
        """Batch-fetch user sessions in a single query for notification broadcasts."""
        ids = list({int(uid) for uid in user_ids})
        if not ids:
            return {}
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_sessions WHERE user_id = ANY(%s)",
                (ids,),
            )
            return {int(r["user_id"]): dict(r) for r in await cur.fetchall()}

    async def delete_user_session(self, user_id: int) -> None:
        async with self._tx() as conn:
            await conn.execute(
                "DELETE FROM user_sessions WHERE user_id = %s", (user_id,)
            )

    # ------------------------------------------------------------------
    # Per-User Rate Limit Penalties (v1.10.0)
    # ------------------------------------------------------------------
    async def upsert_rate_penalty(
        self,
        user_id: int,
        *,
        username: str | None = None,
        violation_count: int = 0,
        paused_until: datetime | None = None,
        last_violation_at: datetime | None = None,
        penalties_today: int = 0,
        penalties_today_date: Any | None = None,
    ) -> dict[str, Any] | None:
        """Persist a user's active rate-limit penalty/escalation state (graceful fallback if table absent)."""
        clean_u = username.lstrip("@") if username else None
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO user_rate_penalties (
                        user_id, username, violation_count, paused_until,
                        last_violation_at, penalties_today, penalties_today_date, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (user_id) DO UPDATE
                    SET username = COALESCE(EXCLUDED.username, user_rate_penalties.username),
                        violation_count = EXCLUDED.violation_count,
                        paused_until = EXCLUDED.paused_until,
                        last_violation_at = EXCLUDED.last_violation_at,
                        penalties_today = EXCLUDED.penalties_today,
                        penalties_today_date = EXCLUDED.penalties_today_date,
                        updated_at = now()
                    RETURNING *
                    """,
                    (
                        int(user_id),
                        clean_u,
                        int(violation_count),
                        paused_until,
                        last_violation_at,
                        int(penalties_today),
                        penalties_today_date,
                    ),
                )
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:
            if "user_rate_penalties" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("user_rate_penalties", "user_id")
                return None
            raise

    async def list_active_rate_penalties(
        self, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Load active pauses and recent (<24h) escalation states on startup."""
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(hours=24)
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    SELECT * FROM user_rate_penalties
                    WHERE (paused_until IS NOT NULL AND paused_until >= %s)
                       OR (last_violation_at IS NOT NULL AND last_violation_at >= %s)
                       OR penalties_today_date = %s::date
                    """,
                    (cutoff, cutoff, now_dt.date()),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:
            if "user_rate_penalties" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("user_rate_penalties", "user_id")
                return []
            raise

    async def get_rate_penalty_stats(
        self, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Return currently paused user count and total penalties issued today."""
        now_dt = now_utc or datetime.now(timezone.utc)
        today_d = now_dt.date()
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE paused_until IS NOT NULL AND paused_until > %s)::int AS currently_paused,
                        COALESCE(SUM(penalties_today) FILTER (WHERE penalties_today_date = %s::date), 0)::int AS penalties_today
                    FROM user_rate_penalties
                    """,
                    (now_dt, today_d),
                )
                row = await cur.fetchone()
                return {
                    "currently_paused": int((row or {}).get("currently_paused") or 0),
                    "penalties_today": int((row or {}).get("penalties_today") or 0),
                }
        except Exception as exc:
            if "user_rate_penalties" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("user_rate_penalties", "user_id")
                return {"currently_paused": 0, "penalties_today": 0}
            raise

    # ------------------------------------------------------------------
    # Event Retention (20 days after end_at) & Anti-Resurrection Tombstones
    # ------------------------------------------------------------------
    async def record_event_tombstone(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
        event_type: str | None = None,
        ended_at: datetime | None = None,
        deleted_at: datetime | None = None,
    ) -> bool:
        """Persist a tombstone so deleted >20d-old events never resurrect on future checker runs."""
        ts = deleted_at or datetime.now(timezone.utc)
        norm_url = (official_url or "").strip().rstrip("/") or None
        try:
            async with self._tx() as conn:
                await conn.execute(
                    """
                    INSERT INTO event_retention_tombstones (
                        source, source_event_id, official_url, event_type, ended_at, deleted_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source, source_event_id) DO UPDATE
                    SET official_url = COALESCE(EXCLUDED.official_url, event_retention_tombstones.official_url),
                        event_type = COALESCE(EXCLUDED.event_type, event_retention_tombstones.event_type),
                        ended_at = COALESCE(EXCLUDED.ended_at, event_retention_tombstones.ended_at),
                        deleted_at = EXCLUDED.deleted_at
                    """,
                    (
                        str(source),
                        str(source_event_id),
                        norm_url,
                        event_type,
                        ended_at,
                        ts,
                    ),
                )
            return True
        except Exception as exc:
            if "event_retention_tombstones" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("event_retention_tombstones", "source")
                return False
            raise

    async def is_event_tombstoned(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
    ) -> bool:
        """Return True if (source, source_event_id) or normalized official_url was deleted by retention."""
        norm_url = (official_url or "").strip().rstrip("/").lower() or None
        try:
            async with self._tx() as conn:
                if norm_url:
                    cur = await conn.execute(
                        """
                        SELECT 1 FROM event_retention_tombstones
                        WHERE (source = %s AND source_event_id = %s)
                           OR (official_url IS NOT NULL AND lower(rtrim(official_url, '/')) = %s)
                        LIMIT 1
                        """,
                        (str(source), str(source_event_id), norm_url),
                    )
                else:
                    cur = await conn.execute(
                        """
                        SELECT 1 FROM event_retention_tombstones
                        WHERE source = %s AND source_event_id = %s
                        LIMIT 1
                        """,
                        (str(source), str(source_event_id)),
                    )
                return await cur.fetchone() is not None
        except Exception as exc:
            if "event_retention_tombstones" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("event_retention_tombstones", "source")
                return False
            raise

    # ------------------------------------------------------------------
    # Lightweight Ended-First-Seen Markers (Rule 6 — NOT permanent tombstones)
    # ------------------------------------------------------------------
    async def record_ended_first_seen(
        self,
        source: str,
        source_event_id: str,
        end_at: datetime,
        *,
        official_url: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Record a lightweight seen marker for an event first seen already ended."""
        ts = now_utc or datetime.now(timezone.utc)
        norm_url = (official_url or "").strip().rstrip("/") or None
        try:
            async with self._tx() as conn:
                await conn.execute(
                    """
                    INSERT INTO ended_first_seen_markers (
                        source, source_event_id, official_url, seen_end_at, first_seen_at, last_seen_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source, source_event_id) DO UPDATE
                    SET official_url = COALESCE(EXCLUDED.official_url, ended_first_seen_markers.official_url),
                        seen_end_at = EXCLUDED.seen_end_at,
                        last_seen_at = EXCLUDED.last_seen_at
                    """,
                    (str(source), str(source_event_id), norm_url, end_at, ts, ts),
                )
            return True
        except Exception as exc:
            if "ended_first_seen_markers" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("ended_first_seen_markers", "source")
                return False
            raise

    async def list_known_tombstone_and_ended_codes(
        self,
        source: str,
        source_event_ids: Iterable[str],
    ) -> tuple[set[str], set[str]]:
        """Batch-fetch already-tombstoned and ended-first-seen source_event_ids in 2 SQL queries (replaces 2*N queries)."""
        codes = sorted({str(c).strip() for c in source_event_ids if str(c).strip()})
        if not codes:
            return set(), set()
        tomb: set[str] = set()
        ended: set[str] = set()
        try:
            async with self._tx(owner="batch_tombstones") as conn:
                cur = await conn.execute(
                    """
                    SELECT source_event_id FROM event_retention_tombstones
                    WHERE source = %s AND source_event_id = ANY(%s)
                    """,
                    (str(source), codes),
                )
                for r in await cur.fetchall():
                    tomb.add(str(r["source_event_id"]))
        except Exception as exc:  # noqa: BLE001
            if "event_retention_tombstones" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("event_retention_tombstones", "source")
            else:
                raise
        try:
            async with self._tx(owner="batch_ended_seen") as conn:
                cur = await conn.execute(
                    """
                    SELECT source_event_id FROM ended_first_seen_markers
                    WHERE source = %s AND source_event_id = ANY(%s)
                    """,
                    (str(source), codes),
                )
                for r in await cur.fetchall():
                    ended.add(str(r["source_event_id"]))
        except Exception as exc:  # noqa: BLE001
            if "ended_first_seen_markers" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("ended_first_seen_markers", "source")
            else:
                raise
        return tomb, ended

    async def get_ended_first_seen(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch lightweight ended-first-seen marker for (source, source_event_id) or URL."""
        norm_url = (official_url or "").strip().rstrip("/").lower() or None
        try:
            async with self._tx() as conn:
                if norm_url:
                    cur = await conn.execute(
                        """
                        SELECT source, source_event_id, official_url, seen_end_at, first_seen_at, last_seen_at
                        FROM ended_first_seen_markers
                        WHERE (source = %s AND source_event_id = %s)
                           OR (official_url IS NOT NULL AND lower(rtrim(official_url, '/')) = %s)
                        LIMIT 1
                        """,
                        (str(source), str(source_event_id), norm_url),
                    )
                else:
                    cur = await conn.execute(
                        """
                        SELECT source, source_event_id, official_url, seen_end_at, first_seen_at, last_seen_at
                        FROM ended_first_seen_markers
                        WHERE source = %s AND source_event_id = %s
                        LIMIT 1
                        """,
                        (str(source), str(source_event_id)),
                    )
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:
            if "ended_first_seen_markers" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("ended_first_seen_markers", "source")
                return None
            raise

    async def clear_ended_first_seen(
        self,
        source: str,
        source_event_id: str,
    ) -> bool:
        """Remove a lightweight seen marker when the source later corrects/extends end_at into the future."""
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    "DELETE FROM ended_first_seen_markers WHERE source = %s AND source_event_id = %s",
                    (str(source), str(source_event_id)),
                )
                return int(cur.rowcount or 0) > 0
        except Exception as exc:
            if "ended_first_seen_markers" in str(exc).lower() and "does not exist" in str(exc).lower():
                self._record_missing_column("ended_first_seen_markers", "source")
                return False
            raise

    async def cleanup_created_after_end_events(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """One-time Rule 7 cleanup: remove auto-added rows created AFTER their end_at (created_at > end_at),
        record lightweight seen markers (Rule 6), keep rows created while running/upcoming (Rule 3),
        and NEVER remove manual or locked rows (keep & report them). Zero notifications sent.
        """
        now_dt = now_utc or datetime.now(timezone.utc)
        removed_ids: list[str] = []
        manual_or_locked: list[dict[str, Any]] = []
        kept_running_when_added = 0
        checked = 0

        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT e.id, e.source, e.source_event_id, e.official_url, e.event_type,
                       e.is_manual, e.locked_fields, e.created_at, e.end_at,
                       COALESCE(d_en.title, e.source_event_id) AS title
                FROM events e
                LEFT JOIN event_details d_en ON d_en.event_id = e.id AND d_en.language = 'en'
                WHERE e.end_at IS NOT NULL
                """
            )
            rows = [dict(r) for r in await cur.fetchall()]
            to_delete: list[dict[str, Any]] = []
            for row in rows:
                checked += 1
                c_at = row.get("created_at")
                e_at = row.get("end_at")
                if not isinstance(c_at, datetime) or not isinstance(e_at, datetime):
                    continue
                c_u = c_at.astimezone(timezone.utc) if c_at.tzinfo else c_at.replace(tzinfo=timezone.utc)
                e_u = e_at.astimezone(timezone.utc) if e_at.tzinfo else e_at.replace(tzinfo=timezone.utc)
                if c_u <= e_u:
                    kept_running_when_added += 1
                    continue
                locked = list(row.get("locked_fields") or [])
                if bool(row.get("is_manual")) or len(locked) > 0:
                    manual_or_locked.append(
                        {
                            "id": str(row["id"]),
                            "source": str(row["source"]),
                            "source_event_id": str(row["source_event_id"]),
                            "title": str(row.get("title") or row["source_event_id"]),
                            "reason": "manual" if row.get("is_manual") else "locked_fields",
                        }
                    )
                    continue
                to_delete.append(row)

            if to_delete:
                removed_ids = [str(r["id"]) for r in to_delete]
                try:
                    await conn.execute("SAVEPOINT sp_seen_markers")
                    await conn.execute(
                        """
                        INSERT INTO ended_first_seen_markers (
                            source, source_event_id, official_url, seen_end_at, first_seen_at, last_seen_at
                        )
                        SELECT u.source, u.source_event_id, u.official_url, u.seen_end_at, %s, %s
                        FROM unnest(
                            %s::text[], %s::text[], %s::text[], %s::timestamptz[]
                        ) AS u(source, source_event_id, official_url, seen_end_at)
                        ON CONFLICT (source, source_event_id) DO UPDATE
                        SET official_url = COALESCE(EXCLUDED.official_url, ended_first_seen_markers.official_url),
                            seen_end_at = EXCLUDED.seen_end_at,
                            last_seen_at = EXCLUDED.last_seen_at
                        """,
                        (
                            now_dt,
                            now_dt,
                            [str(r["source"]) for r in to_delete],
                            [str(r["source_event_id"]) for r in to_delete],
                            [(r.get("official_url") or "").strip().rstrip("/") or None for r in to_delete],
                            [r["end_at"] for r in to_delete],
                        ),
                    )
                    await conn.execute("RELEASE SAVEPOINT sp_seen_markers")
                except Exception as sm_exc:
                    await conn.execute("ROLLBACK TO SAVEPOINT sp_seen_markers")
                    if "ended_first_seen_markers" in str(sm_exc).lower() and "does not exist" in str(sm_exc).lower():
                        self._record_missing_column("ended_first_seen_markers", "source")
                    else:
                        raise

                await conn.execute(
                    "DELETE FROM notifications_log WHERE event_id = ANY(%s::uuid[])",
                    (removed_ids,),
                )
                await conn.execute(
                    "DELETE FROM events WHERE id = ANY(%s::uuid[])",
                    (removed_ids,),
                )

        return {
            "checked": checked,
            "removed": len(removed_ids),
            "removed_ids": removed_ids,
            "kept_running_when_added": kept_running_when_added,
            "kept_manual_or_locked": len(manual_or_locked),
            "manual_or_locked_rows": manual_or_locked,
        }

    async def prune_expired_events(
        self,
        *,
        retention_days: int = 20,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Delete events ended >= retention_days ago (NEVER running events), record tombstones, cascade safely.

        Admin-hidden, soft-deleted, needs_review, and manual events follow the exact same
        retention rule UNLESS the owner explicitly added "retention_exempt" to locked_fields.
        """
        days = max(1, int(retention_days))
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=days)
        deleted_ids: list[str] = []
        deleted_notifications = 0
        tombstones_recorded = 0

        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT id, source, source_event_id, official_url, event_type, end_at
                FROM events
                WHERE end_at IS NOT NULL
                  AND end_at <= %s
                  AND NOT (COALESCE(locked_fields, '[]'::jsonb) @> '["retention_exempt"]'::jsonb)
                """,
                (cutoff,),
            )
            expired_rows = [dict(r) for r in await cur.fetchall()]
            if not expired_rows:
                return {
                    "deleted_events": 0,
                    "deleted_event_ids": [],
                    "deleted_notifications": 0,
                    "tombstones_recorded": 0,
                    "retention_days": days,
                    "cutoff_utc": cutoff.isoformat(),
                }

            deleted_ids = [str(r["id"]) for r in expired_rows]

            # 1. Record tombstones BEFORE deleting events (inside savepoint for unmigrated DB safety)
            try:
                await conn.execute("SAVEPOINT sp_tombstones")
                await conn.execute(
                    """
                    INSERT INTO event_retention_tombstones (
                        source, source_event_id, official_url, event_type, ended_at, deleted_at
                    )
                    SELECT u.source, u.source_event_id, u.official_url, u.event_type, u.ended_at, %s
                    FROM unnest(
                        %s::text[], %s::text[], %s::text[], %s::text[], %s::timestamptz[]
                    ) AS u(source, source_event_id, official_url, event_type, ended_at)
                    ON CONFLICT (source, source_event_id) DO UPDATE
                    SET official_url = COALESCE(EXCLUDED.official_url, event_retention_tombstones.official_url),
                        event_type = COALESCE(EXCLUDED.event_type, event_retention_tombstones.event_type),
                        ended_at = COALESCE(EXCLUDED.ended_at, event_retention_tombstones.ended_at),
                        deleted_at = EXCLUDED.deleted_at
                    """,
                    (
                        now_dt,
                        [str(r["source"]) for r in expired_rows],
                        [str(r["source_event_id"]) for r in expired_rows],
                        [(r.get("official_url") or "").strip().rstrip("/") or None for r in expired_rows],
                        [r.get("event_type") for r in expired_rows],
                        [r.get("end_at") for r in expired_rows],
                    ),
                )
                tombstones_recorded = len(expired_rows)
                await conn.execute("RELEASE SAVEPOINT sp_tombstones")
            except Exception as tb_exc:
                await conn.execute("ROLLBACK TO SAVEPOINT sp_tombstones")
                if "event_retention_tombstones" in str(tb_exc).lower() and "does not exist" in str(tb_exc).lower():
                    self._record_missing_column("event_retention_tombstones", "source")
                    tombstones_recorded = 0
                else:
                    raise

            # 2. Explicitly cascade notifications_log (FK is ON DELETE SET NULL)
            n_cur = await conn.execute(
                "DELETE FROM notifications_log WHERE event_id = ANY(%s::uuid[])",
                (deleted_ids,),
            )
            deleted_notifications = int(n_cur.rowcount or 0)

            # 3. Delete expired events (FK ON DELETE CASCADE removes event_details,
            #    leaderboard_snapshots, defi_vaults, defi_mints atomically)
            e_cur = await conn.execute(
                "DELETE FROM events WHERE id = ANY(%s::uuid[])",
                (deleted_ids,),
            )
            deleted_count = int(e_cur.rowcount or 0)

        return {
            "deleted_events": deleted_count,
            "deleted_event_ids": deleted_ids,
            "deleted_notifications": deleted_notifications,
            "tombstones_recorded": tombstones_recorded,
            "retention_days": days,
            "cutoff_utc": cutoff.isoformat(),
        }

    # ------------------------------------------------------------------
    # Table retention cleanup (keeps Postgres storage bounded)
    # ------------------------------------------------------------------
    async def prune_expired_sessions(self, now_utc: datetime | None = None) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        # Preserve sessions whose tracked screen message is still within Telegram's 48h delete window
        delete_window_cutoff = now_dt - timedelta(hours=48)
        use_msg_cols = self._has_column("user_sessions", "screen_message_sent_at")
        if use_msg_cols:
            try:
                async with self._tx() as conn:
                    cur = await conn.execute(
                        """
                        DELETE FROM user_sessions
                        WHERE expires_at < %s
                          AND (screen_message_sent_at IS NULL OR screen_message_sent_at < %s)
                        """,
                        (now_dt, delete_window_cutoff),
                    )
                    return int(cur.rowcount or 0)
            except Exception as exc:
                if self._is_undefined_column_error(exc):
                    self._record_missing_column("user_sessions", "screen_message_sent_at")
                else:
                    raise
        async with self._tx() as conn:
            cur = await conn.execute(
                "DELETE FROM user_sessions WHERE expires_at < %s AND updated_at < %s",
                (now_dt, delete_window_cutoff),
            )
            return int(cur.rowcount or 0)

    async def prune_old_rate_penalties(
        self, keep_days: int = 7, now_utc: datetime | None = None
    ) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(2, int(keep_days)))
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    DELETE FROM user_rate_penalties
                    WHERE (paused_until IS NULL OR paused_until < %s)
                      AND (last_violation_at IS NULL OR last_violation_at < %s)
                      AND (penalties_today_date IS NULL OR penalties_today_date < %s::date)
                    """,
                    (cutoff, cutoff, cutoff.date()),
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            if "user_rate_penalties" in str(exc).lower() and "does not exist" in str(exc).lower():
                return 0
            raise

    async def prune_old_leaderboard_snapshots(self, keep_per_event: int = 5) -> int:
        keep_n = max(1, int(keep_per_event))
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                DELETE FROM leaderboard_snapshots
                WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY event_id ORDER BY fetched_at DESC, id DESC
                               ) AS rn
                        FROM leaderboard_snapshots
                    ) ranked
                    WHERE rn > %s
                )
                """,
                (keep_n,),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # BME Premium Subscription System (v2.0.0)
    # ------------------------------------------------------------------
    async def get_subscription(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM subscriptions WHERE user_id = %s",
                (int(user_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def upsert_subscription(
        self,
        user_id: int,
        *,
        plan: str,
        starts_at: datetime,
        expires_at: datetime | None,
        unlimited: bool,
        source: str,
        status: str = "active",
        granted_by: int | None = None,
        note: str | None = None,
        reset_reminders: bool = True,
    ) -> dict[str, Any]:
        uid = int(user_id)
        async with self._tx() as conn:
            # Ensure user row exists for FK integrity (e.g. admin adding user by Telegram ID before /start)
            await conn.execute(
                """
                INSERT INTO users (id, username)
                VALUES (%s, NULL)
                ON CONFLICT (id) DO NOTHING
                """,
                (uid,),
            )
            if reset_reminders:
                cur = await conn.execute(
                    """
                    INSERT INTO subscriptions (
                        user_id, plan, starts_at, expires_at, unlimited,
                        source, status, renew_reminder_sent_for, expiry_notified_for,
                        granted_by, note, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s, now())
                    ON CONFLICT (user_id) DO UPDATE
                    SET plan = EXCLUDED.plan,
                        starts_at = EXCLUDED.starts_at,
                        expires_at = EXCLUDED.expires_at,
                        unlimited = EXCLUDED.unlimited,
                        source = EXCLUDED.source,
                        status = EXCLUDED.status,
                        renew_reminder_sent_for = NULL,
                        expiry_notified_for = NULL,
                        granted_by = EXCLUDED.granted_by,
                        note = COALESCE(EXCLUDED.note, subscriptions.note),
                        updated_at = now()
                    RETURNING *
                    """,
                    (uid, plan, starts_at, expires_at, bool(unlimited), source, status, granted_by, note),
                )
            else:
                cur = await conn.execute(
                    """
                    INSERT INTO subscriptions (
                        user_id, plan, starts_at, expires_at, unlimited,
                        source, status, granted_by, note, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (user_id) DO UPDATE
                    SET plan = EXCLUDED.plan,
                        starts_at = EXCLUDED.starts_at,
                        expires_at = EXCLUDED.expires_at,
                        unlimited = EXCLUDED.unlimited,
                        source = EXCLUDED.source,
                        status = EXCLUDED.status,
                        granted_by = EXCLUDED.granted_by,
                        note = COALESCE(EXCLUDED.note, subscriptions.note),
                        updated_at = now()
                    RETURNING *
                    """,
                    (uid, plan, starts_at, expires_at, bool(unlimited), source, status, granted_by, note),
                )
            row = await cur.fetchone()
            return dict(row)

    async def mark_subscription_status(
        self,
        user_id: int,
        status: str,
        *,
        unlimited: bool | None = None,
        expires_at: Any = _UNSET,
        expiry_notified_for: datetime | None = None,
        renew_reminder_sent_for: datetime | None = None,
        cancelled_by: int | None = None,
        cancelled_at: datetime | None = None,
        cancel_reason: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        sets = ["status = %s", "updated_at = now()"]
        params: list[Any] = [status]
        if unlimited is not None:
            sets.append("unlimited = %s")
            params.append(bool(unlimited))
        if expires_at is not _UNSET:
            sets.append("expires_at = %s")
            params.append(expires_at)
        if expiry_notified_for is not None:
            sets.append("expiry_notified_for = %s")
            params.append(expiry_notified_for)
        if renew_reminder_sent_for is not None:
            sets.append("renew_reminder_sent_for = %s")
            params.append(renew_reminder_sent_for)
        if note is not None:
            sets.append("note = %s")
            params.append(note)
        use_cancel_cols = (
            self._has_column("subscriptions", "cancelled_by")
            and self._has_column("subscriptions", "cancelled_at")
            and self._has_column("subscriptions", "cancel_reason")
        )
        if use_cancel_cols:
            if cancelled_by is not None:
                sets.append("cancelled_by = %s")
                params.append(int(cancelled_by))
            if cancelled_at is not None:
                sets.append("cancelled_at = %s")
                params.append(cancelled_at)
            if cancel_reason is not None:
                sets.append("cancel_reason = %s")
                params.append(cancel_reason)
        params.append(int(user_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE subscriptions SET {', '.join(sets)} WHERE user_id = %s RETURNING *",
                tuple(params),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def claim_subscription_reminder(
        self,
        user_id: int,
        *,
        kind: str,
        target_expires_at: datetime,
    ) -> bool:
        """Atomically claim one-time renew/expiry reminder BEFORE calling Telegram send_message."""
        uid = int(user_id)
        async with self._tx() as conn:
            if kind == "renew":
                cur = await conn.execute(
                    """
                    UPDATE subscriptions
                    SET renew_reminder_sent_for = %s, updated_at = now()
                    WHERE user_id = %s
                      AND (renew_reminder_sent_for IS DISTINCT FROM %s)
                    RETURNING user_id
                    """,
                    (target_expires_at, uid, target_expires_at),
                )
            elif kind == "expiry":
                cur = await conn.execute(
                    """
                    UPDATE subscriptions
                    SET status = 'expired', expiry_notified_for = %s, updated_at = now()
                    WHERE user_id = %s
                      AND (expiry_notified_for IS DISTINCT FROM %s)
                    RETURNING user_id
                    """,
                    (target_expires_at, uid, target_expires_at),
                )
            else:
                raise ValueError(f"Unknown subscription reminder kind: {kind}")
            return (await cur.fetchone()) is not None

    async def list_subscriptions(self, *, limit: int = 200) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT s.*, u.username, u.language
                FROM subscriptions s
                LEFT JOIN users u ON u.id = s.user_id
                ORDER BY
                    CASE s.status WHEN 'active' THEN 0 ELSE 1 END,
                    s.unlimited DESC,
                    s.expires_at DESC NULLS FIRST,
                    s.updated_at DESC
                LIMIT %s
                """,
                (max(1, min(int(limit), 1000)),),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def list_subscriptions_needing_reminder(
        self, now_utc: datetime, horizon_hours: int = 48
    ) -> list[dict[str, Any]]:
        cutoff = now_utc + timedelta(hours=horizon_hours)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT s.*, u.username, u.language
                FROM subscriptions s
                LEFT JOIN users u ON u.id = s.user_id
                WHERE s.status = 'active'
                  AND s.unlimited = false
                  AND s.expires_at IS NOT NULL
                  AND s.expires_at > %s
                  AND s.expires_at <= %s
                  AND (s.renew_reminder_sent_for IS NULL OR s.renew_reminder_sent_for != s.expires_at)
                """,
                (now_utc, cutoff),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def list_expired_active_subscriptions(self, now_utc: datetime) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT s.*, u.username, u.language
                FROM subscriptions s
                LEFT JOIN users u ON u.id = s.user_id
                WHERE s.status = 'active'
                  AND s.unlimited = false
                  AND s.expires_at IS NOT NULL
                  AND s.expires_at <= %s
                """,
                (now_utc,),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_payment_by_tx_hash(self, tx_hash: str) -> dict[str, Any] | None:
        h = (tx_hash or "").strip().lower()
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM payments WHERE tx_hash = %s",
                (h,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def record_payment_and_activate_subscription(
        self,
        *,
        tx_hash: str,
        user_id: int,
        plan: str,
        plan_months: int,
        days_granted: int,
        required_amount: Decimal,
        amount: Decimal,
        sender: str,
        recipient: str,
        token_contract: str,
        block_number: int | None,
        tx_timestamp: datetime | None,
        payment_status: str,
        starts_at: datetime,
        expires_at: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomic single-transaction insert of unique tx_hash + subscription activation/renewal."""
        h = tx_hash.strip().lower()
        uid = int(user_id)
        async with self._tx() as conn:
            await conn.execute(
                "INSERT INTO users (id, username) VALUES (%s, NULL) ON CONFLICT (id) DO NOTHING",
                (uid,),
            )
            cur_p = await conn.execute(
                """
                INSERT INTO payments (
                    tx_hash, user_id, plan_months, days_granted,
                    required_amount, amount, sender, recipient, token_contract,
                    block_number, tx_timestamp, status, verified_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (tx_hash) DO NOTHING
                RETURNING *
                """,
                (
                    h,
                    uid,
                    int(plan_months),
                    int(days_granted),
                    required_amount,
                    amount,
                    sender.strip().lower(),
                    recipient.strip().lower(),
                    token_contract.strip().lower(),
                    block_number,
                    tx_timestamp,
                    payment_status,
                ),
            )
            pay_row = await cur_p.fetchone()
            if pay_row is None:
                raise ValueError("tx_already_used")

            cur_s = await conn.execute(
                """
                INSERT INTO subscriptions (
                    user_id, plan, starts_at, expires_at, unlimited,
                    source, status, renew_reminder_sent_for, expiry_notified_for,
                    updated_at
                )
                VALUES (%s, %s, %s, %s, false, 'payment', 'active', NULL, NULL, now())
                ON CONFLICT (user_id) DO UPDATE
                SET plan = EXCLUDED.plan,
                    starts_at = EXCLUDED.starts_at,
                    expires_at = EXCLUDED.expires_at,
                    unlimited = false,
                    source = 'payment',
                    status = 'active',
                    renew_reminder_sent_for = NULL,
                    expiry_notified_for = NULL,
                    updated_at = now()
                RETURNING *
                """,
                (uid, plan, starts_at, expires_at),
            )
            sub_row = await cur_s.fetchone()
            return dict(pay_row), dict(sub_row)

    async def list_recent_payments(self, *, limit: int = 50) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT p.*, u.username
                FROM payments p
                LEFT JOIN users u ON u.id = p.user_id
                ORDER BY p.verified_at DESC
                LIMIT %s
                """,
                (max(1, min(int(limit), 200)),),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_payment_revenue_stats(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        """Compute exact total USDT revenue & last-7-days daily Dhaka totals from public.payments."""
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        dhaka_offset = timedelta(hours=6)
        dhaka_today = (now_dt + dhaka_offset).date()
        day_dates = [dhaka_today - timedelta(days=i) for i in range(6, -1, -1)]
        since_utc = datetime(
            day_dates[0].year, day_dates[0].month, day_dates[0].day, tzinfo=timezone.utc
        ) - dhaka_offset

        async with self._tx() as conn:
            tcur = await conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total_rev FROM payments"
            )
            trow = await tcur.fetchone()
            total_rev = Decimal(str((trow or {}).get("total_rev") or "0"))

            dcur = await conn.execute(
                """
                SELECT ((verified_at AT TIME ZONE 'Asia/Dhaka')::date) AS d_day,
                       COALESCE(SUM(amount), 0) AS day_sum
                FROM payments
                WHERE verified_at >= %s
                GROUP BY d_day
                """,
                (since_utc,),
            )
            by_day: dict[Any, Decimal] = {}
            for r in await dcur.fetchall():
                by_day[r["d_day"]] = Decimal(str(r["day_sum"] or "0"))

        en_days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        bn_days = ("সোম", "মঙ্গল", "বুধ", "বৃহঃ", "শুক্র", "শনি", "রবি")
        series: list[dict[str, Any]] = []
        for d in day_dates:
            amt = by_day.get(d, Decimal("0"))
            wd = d.weekday()
            series.append(
                {
                    "date": d.isoformat(),
                    "day_en": en_days[wd],
                    "day_bn": bn_days[wd],
                    "amount_usdt": f"{amt:.2f}",
                }
            )
        return {
            "total_revenue_usdt": f"{total_rev:.2f}",
            "revenue_last_7_days": series,
        }

    async def create_channel_admin_application(
        self,
        *,
        user_id: int,
        username: str,
        channel_link: str,
        subs: int,
        contact_username: str | None = None,
        canonical_channel_key: str | None = None,
        member_count_at_submit: int | None = None,
        checked_at: datetime | None = None,
    ) -> dict[str, Any]:
        uid = int(user_id)
        eff_subs = int(member_count_at_submit if member_count_at_submit is not None else subs)
        eff_checked = checked_at or datetime.now(timezone.utc)
        clean_contact = (contact_username or "").strip().lstrip("@").lower() or None
        clean_key = (canonical_channel_key or "").strip().lower() or None
        async with self._tx() as conn:
            await conn.execute(
                "INSERT INTO users (id, username) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
                (uid, (username or "").lstrip("@") or None),
            )
            cur = await conn.execute(
                """
                INSERT INTO channel_admin_applications (
                    user_id, username, contact_username, channel_link, canonical_channel_key,
                    subs, member_count_at_submit, checked_at, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending')
                RETURNING *
                """,
                (
                    uid,
                    (username or "").lstrip("@"),
                    clean_contact,
                    channel_link.strip(),
                    clean_key,
                    eff_subs,
                    eff_subs,
                    eff_checked,
                ),
            )
            row = await cur.fetchone()
            return dict(row)

    async def get_active_channel_application_by_key(
        self, canonical_channel_key: str, *, exclude_app_id: str | None = None
    ) -> dict[str, Any] | None:
        key = str(canonical_channel_key or "").strip().lower()
        if not key:
            return None
        async with self._tx() as conn:
            if exclude_app_id:
                cur = await conn.execute(
                    """
                    SELECT * FROM channel_admin_applications
                    WHERE canonical_channel_key = %s
                      AND status IN ('pending', 'approved')
                      AND released_at IS NULL
                      AND id != %s::uuid
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (key, _to_uuid_str(exclude_app_id)),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT * FROM channel_admin_applications
                    WHERE canonical_channel_key = %s
                      AND status IN ('pending', 'approved')
                      AND released_at IS NULL
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (key,),
                )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_latest_rejected_channel_application(
        self, user_id: int, canonical_channel_key: str
    ) -> dict[str, Any] | None:
        key = str(canonical_channel_key or "").strip().lower()
        if not key:
            return None
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM channel_admin_applications
                WHERE user_id = %s
                  AND canonical_channel_key = %s
                  AND status = 'rejected'
                ORDER BY COALESCE(reviewed_at, created_at) DESC
                LIMIT 1
                """,
                (int(user_id), key),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def release_channel_admin_application(
        self, app_id: str | UUID, *, released_by: int
    ) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                UPDATE channel_admin_applications
                SET released_by = %s,
                    released_at = now()
                WHERE id = %s::uuid
                RETURNING *
                """,
                (int(released_by), _to_uuid_str(app_id)),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def release_user_active_channel_applications(
        self,
        user_id: int,
        *,
        released_by: int,
        reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """Release all unreleased pending/approved channel claims for a user so channels can re-apply later."""
        clean_reason = (reason or "").strip() or None
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                UPDATE channel_admin_applications
                SET released_by = %s,
                    released_at = now(),
                    review_note = CASE
                        WHEN %s IS NOT NULL AND %s != '' THEN %s
                        ELSE review_note
                    END
                WHERE user_id = %s
                  AND status IN ('pending', 'approved')
                  AND released_at IS NULL
                RETURNING *
                """,
                (int(released_by), clean_reason, clean_reason, clean_reason, int(user_id)),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def update_channel_application_member_count(
        self, app_id: str | UUID, *, member_count: int, checked_at: datetime | None = None
    ) -> dict[str, Any] | None:
        eff_checked = checked_at or datetime.now(timezone.utc)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                UPDATE channel_admin_applications
                SET subs = %s,
                    member_count_at_submit = COALESCE(member_count_at_submit, %s),
                    checked_at = %s
                WHERE id = %s::uuid
                RETURNING *
                """,
                (int(member_count), int(member_count), eff_checked, _to_uuid_str(app_id)),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_duplicate_channel_applications(self) -> list[dict[str, Any]]:
        """Return any pre-existing active duplicate channel applications for owner audit."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT canonical_channel_key, id, user_id, username, contact_username,
                       channel_link, status, is_legacy_duplicate, created_at
                FROM channel_admin_applications
                WHERE canonical_channel_key IN (
                    SELECT canonical_channel_key
                    FROM channel_admin_applications
                    WHERE canonical_channel_key IS NOT NULL
                      AND status IN ('pending', 'approved')
                      AND released_at IS NULL
                    GROUP BY canonical_channel_key
                    HAVING COUNT(*) > 1
                )
                  AND status IN ('pending', 'approved')
                  AND released_at IS NULL
                ORDER BY canonical_channel_key, created_at ASC
                """
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_gift_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        rid = str(request_id or "").strip()
        if not rid:
            return None
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM premium_gift_log WHERE request_id = %s",
                (rid,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def insert_gift_log(
        self,
        *,
        request_id: str | None,
        admin_id: int,
        target_user_id: int,
        days: int,
        old_expires_at: datetime | None,
        new_expires_at: datetime,
        notification_delivered: bool,
    ) -> dict[str, Any]:
        rid = str(request_id or "").strip() or None
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO premium_gift_log (
                    request_id, admin_id, target_user_id, days,
                    old_expires_at, new_expires_at, notification_delivered
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    rid,
                    int(admin_id),
                    int(target_user_id),
                    int(days),
                    old_expires_at,
                    new_expires_at,
                    bool(notification_delivered),
                ),
            )
            row = await cur.fetchone()
            return dict(row)

    async def list_all_bot_users(
        self,
        *,
        search: str | None = None,
        status_filter: str = "all",
        limit: int = 50,
        offset: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """List EVERY row in public.users joined with subscriptions/admins, newest first.
        Single source of truth matching Dashboard total_bot_users exactly.
        """
        now_dt = now_utc or datetime.now(timezone.utc)
        use_names = self._has_column("users", "first_name") and self._has_column("users", "last_name")
        name_select = "u.first_name, u.last_name," if use_names else "NULL::text AS first_name, NULL::text AS last_name,"
        q_clean = (search or "").strip().lstrip("@").lower()
        sf = str(status_filter or "all").strip().lower()
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))

        where_parts: list[str] = []
        params: list[Any] = []
        if q_clean:
            like = f"%{q_clean}%"
            if use_names:
                where_parts.append(
                    "(lower(COALESCE(u.username, '')) LIKE %s OR lower(COALESCE(u.first_name, '')) LIKE %s OR lower(COALESCE(u.last_name, '')) LIKE %s OR lower(btrim(COALESCE(u.first_name, '') || ' ' || COALESCE(u.last_name, ''))) LIKE %s OR CAST(u.id AS TEXT) LIKE %s)"
                )
                params.extend([like, like, like, like, like])
            else:
                where_parts.append(
                    "(lower(COALESCE(u.username, '')) LIKE %s OR CAST(u.id AS TEXT) LIKE %s)"
                )
                params.extend([like, like])

        is_active_sql = (
            "(s.status = 'active' AND (s.unlimited = true OR (s.expires_at IS NOT NULL AND s.expires_at > %s)))"
        )
        if sf == "active":
            where_parts.append(is_active_sql)
            params.append(now_dt)
        elif sf == "free":
            where_parts.append(f"NOT COALESCE({is_active_sql}, false)")
            params.append(now_dt)
        elif sf == "expired":
            where_parts.append(
                f"(s.user_id IS NOT NULL AND NOT COALESCE({is_active_sql}, false))"
            )
            params.append(now_dt)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        async with self._tx() as conn:
            tot_cur = await conn.execute(
                f"""
                SELECT
                    COUNT(*)::int AS total_all,
                    COUNT(*) FILTER (WHERE {is_active_sql})::int AS active_all
                FROM users u
                LEFT JOIN subscriptions s ON s.user_id = u.id
                """,
                (now_dt,),
            )
            tot_row = dict(await tot_cur.fetchone())
            filt_cur = await conn.execute(
                f"""
                SELECT COUNT(*)::int AS cnt
                FROM users u
                LEFT JOIN subscriptions s ON s.user_id = u.id
                {where_sql}
                """,
                tuple(params),
            )
            filtered_total = int((await filt_cur.fetchone())["cnt"])

            cur = await conn.execute(
                f"""
                SELECT u.id AS user_id, u.username, {name_select}
                       COALESCE(u.language, 'en') AS language,
                       COALESCE(u.is_blocked, false) AS is_blocked,
                       u.created_at, u.last_seen_at,
                       a.role AS admin_role,
                       s.plan, s.starts_at, s.expires_at, s.unlimited, s.source, s.status AS sub_status
                FROM users u
                LEFT JOIN subscriptions s ON s.user_id = u.id
                LEFT JOIN admins a ON a.user_id = u.id
                {where_sql}
                ORDER BY u.created_at DESC, u.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple([*params, lim, off]),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        return {
            "total": int(tot_row["total_all"]),
            "active_total": int(tot_row["active_all"]),
            "free_total": int(tot_row["total_all"]) - int(tot_row["active_all"]),
            "filtered_total": filtered_total,
            "users": rows,
        }

    async def get_channel_admin_application(self, app_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM channel_admin_applications WHERE id = %s::uuid",
                (_to_uuid_str(app_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_latest_channel_admin_application_for_user(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM channel_admin_applications
                WHERE user_id = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (int(user_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_channel_admin_applications(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            if status:
                cur = await conn.execute(
                    """
                    SELECT * FROM channel_admin_applications
                    WHERE status = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (status, max(1, min(int(limit), 300))),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT * FROM channel_admin_applications
                    ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC
                    LIMIT %s
                    """,
                    (max(1, min(int(limit), 300)),),
                )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def update_channel_admin_application_status(
        self,
        app_id: str | UUID,
        *,
        status: str,
        reviewed_by: int,
        review_note: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                UPDATE channel_admin_applications
                SET status = %s,
                    reviewed_by = %s,
                    review_note = %s,
                    reviewed_at = now()
                WHERE id = %s::uuid
                RETURNING *
                """,
                (status, int(reviewed_by), review_note, _to_uuid_str(app_id)),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_all_premium_settings(self) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT key, value_json FROM premium_settings")
            rows = await cur.fetchall()
            out: dict[str, Any] = {}
            for r in rows:
                vj = r["value_json"]
                out[str(r["key"])] = vj.get("value") if isinstance(vj, dict) and "value" in vj else vj
            return out

    async def set_premium_setting(self, key: str, value: Any, *, updated_by: int | None = None) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO premium_settings (key, value_json, updated_by, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (key) DO UPDATE
                SET value_json = EXCLUDED.value_json,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now()
                """,
                (str(key), Jsonb({"value": value}), updated_by),
            )

    async def get_all_feature_flags(self) -> dict[str, bool]:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT feature, is_free FROM feature_flags")
            rows = await cur.fetchall()
            return {str(r["feature"]): bool(r["is_free"]) for r in rows}

    async def set_feature_flag(self, feature: str, is_free: bool, *, updated_by: int | None = None) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO feature_flags (feature, is_free, updated_by, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (feature) DO UPDATE
                SET is_free = EXCLUDED.is_free,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now()
                """,
                (str(feature), bool(is_free), updated_by),
            )

    async def list_non_premium_broadcast_targets(
        self, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Return all non-admin users who do NOT have an active Premium subscription."""
        now_dt = now_utc or datetime.now(timezone.utc)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT u.id, u.username, COALESCE(u.language, 'en') AS language,
                       u.notifications_on, u.is_blocked
                FROM users u
                LEFT JOIN admins a ON a.user_id = u.id
                LEFT JOIN subscriptions s ON s.user_id = u.id
                WHERE a.user_id IS NULL
                  AND NOT (
                      s.status = 'active'
                      AND (s.unlimited = true OR (s.expires_at IS NOT NULL AND s.expires_at > %s))
                  )
                ORDER BY u.id
                """,
                (now_dt,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def count_non_premium_affected_users(
        self, *, now_utc: datetime | None = None
    ) -> int:
        """Count active (non-blocked) non-admin, non-premium users affected by a feature Free/Premium toggle."""
        now_dt = now_utc or datetime.now(timezone.utc)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                SELECT COUNT(*)::int AS cnt
                FROM users u
                LEFT JOIN admins a ON a.user_id = u.id
                LEFT JOIN subscriptions s ON s.user_id = u.id
                WHERE a.user_id IS NULL
                  AND COALESCE(u.is_blocked, false) = false
                  AND NOT (
                      s.status = 'active'
                      AND (s.unlimited = true OR (s.expires_at IS NOT NULL AND s.expires_at > %s))
                  )
                """,
                (now_dt,),
            )
            row = await cur.fetchone()
            return int((row or {}).get("cnt") or 0)

    # ------------------------------------------------------------------
    # Tools / Alerts / Details (v2.1.0 — Alpha tokens, cache, alerts, curated, health)
    # ------------------------------------------------------------------
    async def upsert_alpha_tokens(
        self, tokens: list[dict[str, Any]], *, now_utc: datetime | None = None
    ) -> int:
        """Bulk-upsert Binance Alpha tokens in 2 SQL statements (zero N+1 pool starvation)."""
        ts = now_utc or datetime.now(timezone.utc)
        rows_valid: list[dict[str, Any]] = []
        seen_ids: list[str] = []
        seen_set: set[str] = set()
        for tk in tokens:
            tid = str(tk.get("token_id") or "").strip()
            if not tid or tid in seen_set:
                continue
            seen_set.add(tid)
            seen_ids.append(tid)
            rows_valid.append(tk)
        if not seen_ids:
            return 0

        col_token_id = [str(tk["token_id"]).strip() for tk in rows_valid]
        col_alpha_id = [tk.get("alpha_id") for tk in rows_valid]
        col_symbol = [str(tk.get("symbol") or "") for tk in rows_valid]
        col_name = [str(tk.get("name") or "") for tk in rows_valid]
        col_chain_id = [tk.get("chain_id") for tk in rows_valid]
        col_chain_name = [tk.get("chain_name") for tk in rows_valid]
        col_contract = [tk.get("contract_address") for tk in rows_valid]
        col_icon = [tk.get("icon_url") for tk in rows_valid]
        col_decimals = [tk.get("decimals") for tk in rows_valid]
        col_denom = [tk.get("denomination") for tk in rows_valid]
        col_mul = [tk.get("mul_point") for tk in rows_valid]
        col_offline = [bool(tk.get("offline", False)) for tk in rows_valid]
        col_offsell = [bool(tk.get("offsell", False)) for tk in rows_valid]
        col_listing = [tk.get("listing_time") for tk in rows_valid]
        col_price = [tk.get("price") for tk in rows_valid]
        col_pct = [tk.get("percent_change_24h") for tk in rows_valid]
        col_vol = [tk.get("volume_24h") for tk in rows_valid]
        col_mcap = [tk.get("market_cap") for tk in rows_valid]
        col_fdv = [tk.get("fdv") for tk in rows_valid]
        col_liq = [tk.get("liquidity") for tk in rows_valid]
        col_tsup = [tk.get("total_supply") for tk in rows_valid]
        col_csup = [tk.get("circulating_supply") for tk in rows_valid]
        col_holders = [tk.get("holders") for tk in rows_valid]
        col_hi = [tk.get("price_high_24h") for tk in rows_valid]
        col_lo = [tk.get("price_low_24h") for tk in rows_valid]
        col_tge = [bool(tk.get("online_tge", False)) for tk in rows_valid]
        col_airdrop = [bool(tk.get("online_airdrop", False)) for tk in rows_valid]
        col_ts = [ts] * len(rows_valid)

        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO alpha_tokens (
                    token_id, alpha_id, symbol, name, chain_id, chain_name,
                    contract_address, icon_url, decimals, denomination, mul_point,
                    offline, offsell, listing_time, price, percent_change_24h,
                    volume_24h, market_cap, fdv, liquidity, total_supply,
                    circulating_supply, holders, price_high_24h, price_low_24h,
                    online_tge, online_airdrop, last_seen_at, raw_updated_at
                )
                SELECT * FROM UNNEST(
                    %s::text[], %s::text[], %s::text[], %s::text[], %s::text[], %s::text[],
                    %s::text[], %s::text[], %s::integer[], %s::numeric[], %s::numeric[],
                    %s::boolean[], %s::boolean[], %s::timestamptz[], %s::numeric[], %s::numeric[],
                    %s::numeric[], %s::numeric[], %s::numeric[], %s::numeric[], %s::numeric[],
                    %s::numeric[], %s::bigint[], %s::numeric[], %s::numeric[],
                    %s::boolean[], %s::boolean[], %s::timestamptz[], %s::timestamptz[]
                )
                ON CONFLICT (token_id) DO UPDATE SET
                    alpha_id = COALESCE(EXCLUDED.alpha_id, alpha_tokens.alpha_id),
                    symbol = EXCLUDED.symbol,
                    name = EXCLUDED.name,
                    chain_id = EXCLUDED.chain_id,
                    chain_name = EXCLUDED.chain_name,
                    contract_address = COALESCE(EXCLUDED.contract_address, alpha_tokens.contract_address),
                    icon_url = COALESCE(EXCLUDED.icon_url, alpha_tokens.icon_url),
                    decimals = COALESCE(EXCLUDED.decimals, alpha_tokens.decimals),
                    denomination = COALESCE(EXCLUDED.denomination, alpha_tokens.denomination),
                    mul_point = COALESCE(EXCLUDED.mul_point, alpha_tokens.mul_point),
                    offline = EXCLUDED.offline,
                    offsell = EXCLUDED.offsell,
                    listing_time = COALESCE(EXCLUDED.listing_time, alpha_tokens.listing_time),
                    price = COALESCE(EXCLUDED.price, alpha_tokens.price),
                    percent_change_24h = EXCLUDED.percent_change_24h,
                    volume_24h = EXCLUDED.volume_24h,
                    market_cap = EXCLUDED.market_cap,
                    fdv = EXCLUDED.fdv,
                    liquidity = EXCLUDED.liquidity,
                    total_supply = EXCLUDED.total_supply,
                    circulating_supply = EXCLUDED.circulating_supply,
                    holders = EXCLUDED.holders,
                    price_high_24h = EXCLUDED.price_high_24h,
                    price_low_24h = EXCLUDED.price_low_24h,
                    online_tge = EXCLUDED.online_tge,
                    online_airdrop = EXCLUDED.online_airdrop,
                    last_seen_at = EXCLUDED.last_seen_at,
                    raw_updated_at = EXCLUDED.raw_updated_at
                """,
                (
                    col_token_id, col_alpha_id, col_symbol, col_name, col_chain_id, col_chain_name,
                    col_contract, col_icon, col_decimals, col_denom, col_mul,
                    col_offline, col_offsell, col_listing, col_price, col_pct,
                    col_vol, col_mcap, col_fdv, col_liq, col_tsup,
                    col_csup, col_holders, col_hi, col_lo,
                    col_tge, col_airdrop, col_ts, col_ts,
                ),
            )
            await conn.execute(
                """
                UPDATE alpha_tokens
                SET offline = true, raw_updated_at = %s
                WHERE offline = false AND token_id != ALL(%s)
                """,
                (ts, seen_ids),
            )
        return len(seen_ids)

    async def get_alpha_token(self, token_id: str) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM alpha_tokens WHERE token_id = %s",
                (str(token_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_alpha_tokens(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        where = "" if include_offline else "WHERE offline = false"
        async with self._tx() as conn:
            cur = await conn.execute(
                f"SELECT * FROM alpha_tokens {where} ORDER BY COALESCE(volume_24h, 0) DESC, symbol ASC"
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_market_cache(self, cache_key: str) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM market_cache WHERE cache_key = %s",
                (str(cache_key),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def set_market_cache(
        self,
        cache_key: str,
        payload: Any,
        *,
        source: str,
        ttl_seconds: int,
        now_utc: datetime | None = None,
    ) -> None:
        now_dt = now_utc or datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(seconds=max(1, int(ttl_seconds)))
        async with self._tx() as conn:
            await conn.execute(
                """
                INSERT INTO market_cache (cache_key, payload, source, fetched_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (cache_key) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    source = EXCLUDED.source,
                    fetched_at = EXCLUDED.fetched_at,
                    expires_at = EXCLUDED.expires_at
                """,
                (str(cache_key), Jsonb(payload), str(source), now_dt, exp_dt),
            )

    async def get_coingecko_id_map(self, token_id: str) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM coingecko_id_map WHERE token_id = %s",
                (str(token_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def upsert_coingecko_id_map(
        self,
        *,
        token_id: str,
        symbol: str,
        contract_address: str | None,
        coingecko_id: str | None,
        match_method: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_utc or datetime.now(timezone.utc)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO coingecko_id_map (token_id, symbol, contract_address, coingecko_id, match_method, verified_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (token_id) DO UPDATE SET
                    symbol = EXCLUDED.symbol,
                    contract_address = EXCLUDED.contract_address,
                    coingecko_id = EXCLUDED.coingecko_id,
                    match_method = EXCLUDED.match_method,
                    verified_at = EXCLUDED.verified_at
                RETURNING *
                """,
                (str(token_id), str(symbol or ""), contract_address, coingecko_id, str(match_method), ts),
            )
            return dict(await cur.fetchone())

    async def get_user_alert_settings(self, user_id: int) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_alert_settings WHERE user_id = %s",
                (int(user_id),),
            )
            row = await cur.fetchone()
            if row:
                return dict(row)
        return {
            "user_id": int(user_id),
            "price_alert_enabled": False,
            "whale_alert_enabled": False,
            "spike_alert_enabled": False,
            "initialized": False,
            "updated_at": None,
        }

    async def upsert_user_alert_settings(
        self,
        user_id: int,
        *,
        price_alert_enabled: bool | None = None,
        whale_alert_enabled: bool | None = None,
        spike_alert_enabled: bool | None = None,
        initialized: bool | None = None,
    ) -> dict[str, Any]:
        cur_cfg = await self.get_user_alert_settings(user_id)
        p_on = cur_cfg["price_alert_enabled"] if price_alert_enabled is None else bool(price_alert_enabled)
        w_on = cur_cfg["whale_alert_enabled"] if whale_alert_enabled is None else bool(whale_alert_enabled)
        s_on = cur_cfg["spike_alert_enabled"] if spike_alert_enabled is None else bool(spike_alert_enabled)
        init_v = cur_cfg.get("initialized", False) if initialized is None else bool(initialized)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO user_alert_settings (
                    user_id, price_alert_enabled, whale_alert_enabled, spike_alert_enabled, initialized, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id) DO UPDATE SET
                    price_alert_enabled = EXCLUDED.price_alert_enabled,
                    whale_alert_enabled = EXCLUDED.whale_alert_enabled,
                    spike_alert_enabled = EXCLUDED.spike_alert_enabled,
                    initialized = EXCLUDED.initialized,
                    updated_at = now()
                RETURNING *
                """,
                (int(user_id), p_on, w_on, s_on, init_v),
            )
            return dict(await cur.fetchone())

    async def create_price_alert(
        self,
        *,
        user_id: int,
        token_id: str,
        symbol: str,
        direction: str,
        target_price: Decimal,
        repeat_mode: bool = False,
        last_checked_price: Decimal | None = None,
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO price_alerts (
                    user_id, token_id, symbol, direction, target_price,
                    repeat_mode, armed, enabled, last_checked_price,
                    registry_id, coingecko_id, contract_address, chain_id,
                    alpha_id, spot_base, venue_hint
                )
                VALUES (%s, %s, %s, %s, %s, %s, true, true, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    int(user_id),
                    str(token_id),
                    str(symbol),
                    str(direction),
                    target_price,
                    bool(repeat_mode),
                    last_checked_price,
                    registry_id or str(token_id),
                    coingecko_id,
                    contract_address,
                    chain_id,
                    alpha_id,
                    spot_base,
                    venue_hint,
                ),
            )
            return dict(await cur.fetchone())

    async def list_price_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        parts: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            parts.append("user_id = %s")
            params.append(int(user_id))
        if enabled_only:
            parts.append("enabled = true")
        where = f"WHERE {' AND '.join(parts)}" if parts else ""
        async with self._tx() as conn:
            cur = await conn.execute(
                f"SELECT * FROM price_alerts {where} ORDER BY created_at DESC",
                tuple(params),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_price_alert(self, alert_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM price_alerts WHERE id = %s::uuid",
                (_to_uuid_str(alert_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_price_alert(
        self,
        alert_id: str | UUID,
        *,
        target_price: Decimal | None = None,
        enabled: bool | None = None,
        armed: bool | None = None,
        triggered_at: Any = _UNSET,
        last_checked_price: Any = _UNSET,
        dedup_key: Any = _UNSET,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if target_price is not None:
            sets.append("target_price = %s")
            params.append(target_price)
        if enabled is not None:
            sets.append("enabled = %s")
            params.append(bool(enabled))
        if armed is not None:
            sets.append("armed = %s")
            params.append(bool(armed))
        if triggered_at is not _UNSET:
            sets.append("triggered_at = %s")
            params.append(triggered_at)
        if last_checked_price is not _UNSET:
            sets.append("last_checked_price = %s")
            params.append(last_checked_price)
        if dedup_key is not _UNSET:
            sets.append("dedup_key = %s")
            params.append(dedup_key)
        if not sets:
            return await self.get_price_alert(alert_id)
        params.append(_to_uuid_str(alert_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE price_alerts SET {', '.join(sets)} WHERE id = %s::uuid RETURNING *",
                tuple(params),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def delete_price_alert(self, alert_id: str | UUID, *, user_id: int | None = None) -> bool:
        async with self._tx() as conn:
            if user_id is not None:
                cur = await conn.execute(
                    "DELETE FROM price_alerts WHERE id = %s::uuid AND user_id = %s",
                    (_to_uuid_str(alert_id), int(user_id)),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM price_alerts WHERE id = %s::uuid",
                    (_to_uuid_str(alert_id),),
                )
            return cur.rowcount > 0

    async def create_whale_alert(
        self,
        *,
        user_id: int,
        token_id: str | None,
        symbol: str,
        min_amount_usdt: Decimal,
        side: str = "both",
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
        tokens_json: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        init_tokens = tokens_json if tokens_json is not None else (
            [
                {
                    "token_id": str(token_id),
                    "registry_id": str(registry_id or token_id),
                    "symbol": str(symbol),
                    "coingecko_id": coingecko_id,
                    "contract_address": contract_address,
                    "chain_id": chain_id,
                    "alpha_id": alpha_id,
                    "spot_base": spot_base,
                    "venue_hint": venue_hint,
                }
            ]
            if token_id
            else []
        )
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO whale_alerts (
                    user_id, token_id, symbol, min_amount_usdt, side, enabled,
                    registry_id, coingecko_id, contract_address, chain_id,
                    alpha_id, spot_base, venue_hint, tokens_json
                )
                VALUES (%s, %s, %s, %s, %s, true, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    int(user_id),
                    token_id,
                    str(symbol),
                    min_amount_usdt,
                    str(side),
                    registry_id or token_id,
                    coingecko_id,
                    contract_address,
                    chain_id,
                    alpha_id,
                    spot_base,
                    venue_hint,
                    Jsonb(init_tokens),
                ),
            )
            return dict(await cur.fetchone())

    async def list_whale_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        parts: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            parts.append("user_id = %s")
            params.append(int(user_id))
        if enabled_only:
            parts.append("enabled = true")
        where = f"WHERE {' AND '.join(parts)}" if parts else ""
        async with self._tx() as conn:
            cur = await conn.execute(
                f"SELECT * FROM whale_alerts {where} ORDER BY created_at DESC",
                tuple(params),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_whale_alert(self, alert_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM whale_alerts WHERE id = %s::uuid",
                (_to_uuid_str(alert_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_whale_alert(
        self,
        alert_id: str | UUID,
        *,
        min_amount_usdt: Decimal | None = None,
        side: str | None = None,
        enabled: bool | None = None,
        last_fired_at: Any = _UNSET,
        pending_count: int | None = None,
        token_id: Any = _UNSET,
        symbol: str | None = None,
        registry_id: Any = _UNSET,
        tokens_json: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if min_amount_usdt is not None:
            sets.append("min_amount_usdt = %s")
            params.append(min_amount_usdt)
        if side is not None:
            sets.append("side = %s")
            params.append(str(side))
        if enabled is not None:
            sets.append("enabled = %s")
            params.append(bool(enabled))
        if last_fired_at is not _UNSET:
            sets.append("last_fired_at = %s")
            params.append(last_fired_at)
        if pending_count is not None:
            sets.append("pending_count = %s")
            params.append(int(pending_count))
        if token_id is not _UNSET:
            sets.append("token_id = %s")
            params.append(token_id)
        if symbol is not None:
            sets.append("symbol = %s")
            params.append(str(symbol))
        if registry_id is not _UNSET:
            sets.append("registry_id = %s")
            params.append(registry_id)
        if tokens_json is not None:
            sets.append("tokens_json = %s")
            params.append(Jsonb(tokens_json))
        if not sets:
            return await self.get_whale_alert(alert_id)
        params.append(_to_uuid_str(alert_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE whale_alerts SET {', '.join(sets)} WHERE id = %s::uuid RETURNING *",
                tuple(params),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def delete_whale_alert(self, alert_id: str | UUID, *, user_id: int | None = None) -> bool:
        async with self._tx() as conn:
            if user_id is not None:
                cur = await conn.execute(
                    "DELETE FROM whale_alerts WHERE id = %s::uuid AND user_id = %s",
                    (_to_uuid_str(alert_id), int(user_id)),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM whale_alerts WHERE id = %s::uuid",
                    (_to_uuid_str(alert_id),),
                )
            return cur.rowcount > 0

    async def mark_whale_trade_seen(self, token_id: str, aggregate_trade_id: int) -> bool:
        """Return True if newly inserted (first time seen), False if already processed."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO whale_seen_trades (token_id, aggregate_trade_id, seen_at)
                VALUES (%s, %s, now())
                ON CONFLICT (token_id, aggregate_trade_id) DO NOTHING
                RETURNING aggregate_trade_id
                """,
                (str(token_id), int(aggregate_trade_id)),
            )
            return (await cur.fetchone()) is not None

    async def mark_whale_trades_seen_batch(
        self, token_id: str, aggregate_trade_ids: list[int]
    ) -> set[int]:
        """Batch-insert seen whale trade IDs in ONE query and return set of newly inserted IDs."""
        ids = sorted({int(x) for x in aggregate_trade_ids})
        if not ids:
            return set()
        tids = [str(token_id)] * len(ids)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO whale_seen_trades (token_id, aggregate_trade_id, seen_at)
                SELECT t, a, now() FROM UNNEST(%s::text[], %s::bigint[]) AS x(t, a)
                ON CONFLICT (token_id, aggregate_trade_id) DO NOTHING
                RETURNING aggregate_trade_id
                """,
                (tids, ids),
            )
            return {int(r["aggregate_trade_id"]) for r in await cur.fetchall()}

    async def mark_whale_trade_keys_seen_batch(
        self, token_key: str, trade_keys: list[str]
    ) -> set[str]:
        """Batch-insert string whale trade keys (supporting CEX strings & DEX txHashes)."""
        keys = sorted({str(x).strip() for x in trade_keys if str(x).strip()})
        if not keys:
            return set()
        if "whale_seen_trade_keys" in self.missing_tables:
            return set(keys)
        tks = [str(token_key)] * len(keys)
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO whale_seen_trade_keys (token_key, trade_key, seen_at)
                    SELECT t, k, now() FROM UNNEST(%s::text[], %s::text[]) AS x(t, k)
                    ON CONFLICT (token_key, trade_key) DO NOTHING
                    RETURNING trade_key
                    """,
                    (tks, keys),
                )
                return {str(r["trade_key"]) for r in await cur.fetchall()}
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("whale_seen_trade_keys")
                return set(keys)
            raise

    async def save_market_snapshot(
        self,
        snapshot_key: str,
        payload_json: Any,
        *,
        item_count: int = 0,
        fetched_at: datetime | None = None,
    ) -> None:
        if "market_snapshot_cache" in self.missing_tables:
            return
        import hashlib
        import json as _json

        ts = fetched_at or datetime.now(timezone.utc)
        key_s = str(snapshot_key)
        # Serialize off event loop for large payloads & skip identical snapshots (0 DB writes)
        if int(item_count or 0) > 500:
            raw_txt = await asyncio.to_thread(
                lambda: _json.dumps(payload_json, separators=(",", ":"), sort_keys=True, default=str)
            )
        else:
            raw_txt = _json.dumps(payload_json, separators=(",", ":"), sort_keys=True, default=str)
        digest = hashlib.sha256(raw_txt.encode("utf-8")).hexdigest()
        if self._last_snapshot_hashes.get(key_s) == digest:
            return

        try:
            async with self._tx() as conn:
                await conn.execute(
                    """
                    INSERT INTO market_snapshot_cache (snapshot_key, payload_json, item_count, fetched_at, updated_at)
                    VALUES (%s, %s::jsonb, %s, %s, now())
                    ON CONFLICT (snapshot_key) DO UPDATE SET
                        payload_json = EXCLUDED.payload_json,
                        item_count = EXCLUDED.item_count,
                        fetched_at = EXCLUDED.fetched_at,
                        updated_at = now()
                    """,
                    (key_s, raw_txt, int(item_count), ts),
                )
            if len(self._last_snapshot_hashes) >= 64:
                self._last_snapshot_hashes.clear()
            self._last_snapshot_hashes[key_s] = digest
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("market_snapshot_cache")
                return
            raise

    def touch_user_last_seen_async(self, user_id: int, *, debounce_seconds: float = 60.0) -> None:
        """Bounded write-behind last_seen_at debouncer (never blocks interactive taps)."""
        uid = int(user_id)
        now_m = time.monotonic()
        last_m = self._last_seen_flushed_at.get(uid)
        if last_m is not None and (now_m - last_m) < debounce_seconds:
            return
        if len(self._pending_last_seen) >= 5000 and uid not in self._pending_last_seen:
            # Drop oldest entry deterministically if saturated
            oldest = next(iter(self._pending_last_seen))
            self._pending_last_seen.pop(oldest, None)
        self._pending_last_seen[uid] = datetime.now(timezone.utc)
        if len(self._last_seen_flushed_at) >= 10_000:
            self._last_seen_flushed_at.clear()
        self._last_seen_flushed_at[uid] = now_m
        GLOBAL_PERF.write_behind_queue_depth = len(self._pending_last_seen)

    async def flush_last_seen_updates(self, *, max_batch: int = 500) -> int:
        """Flush buffered last_seen_at timestamps in one bulk UNNEST query (background lane)."""
        if not self._pending_last_seen:
            GLOBAL_PERF.write_behind_queue_depth = 0
            return 0
        items = list(self._pending_last_seen.items())[:max_batch]
        for uid, _ in items:
            self._pending_last_seen.pop(uid, None)
        GLOBAL_PERF.write_behind_queue_depth = len(self._pending_last_seen)
        uids = [int(u) for u, _ in items]
        tss = [dt for _, dt in items]
        try:
            async with self._tx(lane="backfills") as conn:
                await conn.execute(
                    """
                    UPDATE users AS u
                    SET last_seen_at = GREATEST(u.last_seen_at, v.ts)
                    FROM unnest(%s::bigint[], %s::timestamptz[]) AS v(id, ts)
                    WHERE u.id = v.id
                    """,
                    (uids, tss),
                )
            return len(items)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Deferred last_seen_at flush skipped: %s", type(exc).__name__)
            return 0

    async def get_admin_source_health_bundle(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Single-checkout combined read for Admin Source Health (replaces 4-5 sequential round trips)."""
        now_dt = now_utc or datetime.now(timezone.utc)
        since_24h = now_dt - timedelta(hours=24)
        async with self._tx() as conn:
            cs_cur = await conn.execute("SELECT * FROM checker_state ORDER BY checker_name")
            checkers = [dict(r) for r in await cs_cur.fetchall()]

            err_cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE severity = 'CRITICAL' AND last_seen_at >= %s)::int AS critical_24h,
                    COUNT(*) FILTER (WHERE severity = 'ERROR' AND last_seen_at >= %s)::int AS error_24h,
                    COUNT(*) FILTER (WHERE severity = 'WARNING' AND last_seen_at >= %s)::int AS warning_24h,
                    COUNT(*) FILTER (WHERE severity = 'INFO' AND last_seen_at >= %s)::int AS info_24h,
                    MAX(last_seen_at) FILTER (WHERE severity = 'CRITICAL') AS last_critical_at,
                    COUNT(*)::int AS total_rows
                FROM error_logs
                """,
                (since_24h, since_24h, since_24h, since_24h),
            )
            err_summary = dict(await err_cur.fetchone() or {})
            err_summary["checkers"] = checkers

            u_cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE price_alert_enabled = true)::int AS price_users,
                    COUNT(*) FILTER (WHERE whale_alert_enabled = true)::int AS whale_users,
                    COUNT(*) FILTER (WHERE spike_alert_enabled = true)::int AS spike_users
                FROM user_alert_settings
                """
            )
            u_row = dict(await u_cur.fetchone() or {})
            d_cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE delivery_status = 'sent' AND sent_at >= %s)::int AS sent_24h,
                    COUNT(*) FILTER (WHERE delivery_status IN ('failed', 'blocked') AND sent_at >= %s)::int AS failed_24h
                FROM alert_deliveries
                """,
                (since_24h, since_24h),
            )
            d_row = dict(await d_cur.fetchone() or {})

            cg_keys: list[dict[str, Any]] = []
            if "provider_key_health" not in self.missing_tables:
                try:
                    pk_cur = await conn.execute(
                        "SELECT * FROM provider_key_health WHERE provider = 'coingecko' ORDER BY key_slot ASC"
                    )
                    cg_keys = [dict(r) for r in await pk_cur.fetchall()]
                except Exception as pk_exc:  # noqa: BLE001
                    if self._is_undefined_table_error(pk_exc):
                        self._record_missing_table("provider_key_health")
                    else:
                        raise

            return {
                "checkers": checkers,
                "error_summary": err_summary,
                "alerts_stats": {
                    "price_users": int(u_row.get("price_users") or 0),
                    "whale_users": int(u_row.get("whale_users") or 0),
                    "spike_users": int(u_row.get("spike_users") or 0),
                    "sent_24h": int(d_row.get("sent_24h") or 0),
                    "failed_24h": int(d_row.get("failed_24h") or 0),
                },
                "cg_keys": cg_keys,
            }

    async def load_market_snapshot(self, snapshot_key: str) -> dict[str, Any] | None:
        if "market_snapshot_cache" in self.missing_tables:
            return None
        try:
            async with self._tx() as conn:
                cur = await conn.execute(
                    "SELECT snapshot_key, payload_json, item_count, fetched_at FROM market_snapshot_cache WHERE snapshot_key = %s",
                    (str(snapshot_key),),
                )
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("market_snapshot_cache")
                return None
            raise

    async def migrate_legacy_alert_identities(self, registry_snapshot: Any) -> int:
        """Idempotently backfill registry_id/coingecko_id/contract/alpha_id/spot_base via bulk UNNEST updates."""
        if registry_snapshot is None:
            return 0
        updated = 0
        for tbl in ("price_alerts", "whale_alerts", "spike_alerts"):
            if not self._has_column(tbl, "registry_id"):
                continue
            try:
                async with self._tx() as conn:
                    cur = await conn.execute(
                        f"SELECT id, token_id FROM {tbl} WHERE registry_id IS NULL OR registry_id = '' LIMIT 1000"
                    )
                    rows = [dict(r) for r in await cur.fetchall()]
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_column_error(exc):
                    self._record_missing_column(tbl, "registry_id")
                    continue
                raise
            if not rows:
                continue
            ids: list[str] = []
            rids: list[str | None] = []
            cgids: list[str | None] = []
            cas: list[str | None] = []
            chids: list[str | None] = []
            aids: list[str | None] = []
            spots: list[str | None] = []
            for r in rows:
                tid = str(r.get("token_id") or "").strip()
                tk = registry_snapshot.lookup(tid) if tid else None
                if tk is None:
                    continue
                ids.append(str(r["id"]))
                rids.append(str(tk.get("registry_id") or tid))
                cgids.append(tk.get("coingecko_id"))
                cas.append(tk.get("contract_address"))
                chids.append(tk.get("chain_id"))
                aids.append(tk.get("alpha_id"))
                spots.append(tk.get("spot_base"))
            if not ids:
                continue
            try:
                async with self._tx() as conn:
                    await conn.execute(
                        f"""
                        UPDATE {tbl} AS t
                        SET registry_id = COALESCE(NULLIF(t.registry_id, ''), v.rid),
                            coingecko_id = COALESCE(t.coingecko_id, v.cgid),
                            contract_address = COALESCE(t.contract_address, v.ca),
                            chain_id = COALESCE(t.chain_id, v.chid),
                            alpha_id = COALESCE(t.alpha_id, v.aid),
                            spot_base = COALESCE(t.spot_base, v.sp)
                        FROM UNNEST(
                            %s::uuid[], %s::text[], %s::text[], %s::text[], %s::text[], %s::text[], %s::text[]
                        ) AS v(id, rid, cgid, ca, chid, aid, sp)
                        WHERE t.id = v.id
                        """,
                        (ids, rids, cgids, cas, chids, aids, spots),
                    )
                updated += len(ids)
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_column_error(exc):
                    self._record_missing_column(tbl, "registry_id")
                    continue
                raise
        return updated

    async def get_users_map(self, user_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        uids = sorted({int(x) for x in user_ids})
        if not uids:
            return {}
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM users WHERE id = ANY(%s)", (uids,))
            return {int(r["id"]): dict(r) for r in await cur.fetchall()}

    async def get_user_alert_settings_map(self, user_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        uids = sorted({int(x) for x in user_ids})
        if not uids:
            return {}
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_alert_settings WHERE user_id = ANY(%s)", (uids,)
            )
            out = {int(r["user_id"]): dict(r) for r in await cur.fetchall()}
        for u in uids:
            if u not in out:
                out[u] = {
                    "user_id": u,
                    "price_alert_enabled": False,
                    "whale_alert_enabled": False,
                    "spike_alert_enabled": False,
                    "initialized": False,
                    "updated_at": None,
                }
        return out

    async def get_active_subscriptions_map(
        self, user_ids: Iterable[int], *, now_utc: datetime | None = None
    ) -> dict[int, dict[str, Any]]:
        uids = sorted({int(x) for x in user_ids})
        if not uids:
            return {}
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM subscriptions WHERE user_id = ANY(%s) AND status = 'active'",
                (uids,),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            exp = r.get("expires_at")
            if r.get("unlimited") or (isinstance(exp, datetime) and ensure_utc(exp) > now_dt):
                out[int(r["user_id"])] = r
        return out

    async def bulk_update_price_alert_checked(
        self, updates: list[tuple[str, Decimal]]
    ) -> int:
        """Batch-update last_checked_price for all non-triggering alerts in ONE SQL query."""
        if not updates:
            return 0
        ids = [str(aid) for aid, _ in updates]
        prices = [p for _, p in updates]
        async with self._tx() as conn:
            await conn.execute(
                """
                UPDATE price_alerts AS pa
                SET last_checked_price = v.p
                FROM UNNEST(%s::uuid[], %s::numeric[]) AS v(id, p)
                WHERE pa.id = v.id
                """,
                (ids, prices),
            )
        return len(updates)

    async def create_spike_alert(
        self,
        *,
        user_id: int,
        token_id: str | None,
        symbol: str,
        min_percent: Decimal,
        window_minutes: int = 60,
        min_volume_multiple: Decimal = Decimal("1"),
        direction: str = "both",
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO spike_alerts (
                    user_id, token_id, symbol, min_percent, window_minutes,
                    min_volume_multiple, direction, enabled,
                    registry_id, coingecko_id, contract_address, chain_id,
                    alpha_id, spot_base, venue_hint
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, true, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    int(user_id),
                    token_id,
                    str(symbol),
                    min_percent,
                    int(window_minutes),
                    min_volume_multiple,
                    str(direction),
                    registry_id or token_id,
                    coingecko_id,
                    contract_address,
                    chain_id,
                    alpha_id,
                    spot_base,
                    venue_hint,
                ),
            )
            return dict(await cur.fetchone())

    async def list_spike_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        parts: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            parts.append("user_id = %s")
            params.append(int(user_id))
        if enabled_only:
            parts.append("enabled = true")
        where = f"WHERE {' AND '.join(parts)}" if parts else ""
        async with self._tx() as conn:
            cur = await conn.execute(
                f"SELECT * FROM spike_alerts {where} ORDER BY created_at DESC",
                tuple(params),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_spike_alert(self, alert_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM spike_alerts WHERE id = %s::uuid",
                (_to_uuid_str(alert_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_spike_alert(
        self,
        alert_id: str | UUID,
        *,
        min_percent: Decimal | None = None,
        window_minutes: int | None = None,
        min_volume_multiple: Decimal | None = None,
        direction: str | None = None,
        enabled: bool | None = None,
        last_fired_at: Any = _UNSET,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if min_percent is not None:
            sets.append("min_percent = %s")
            params.append(min_percent)
        if window_minutes is not None:
            sets.append("window_minutes = %s")
            params.append(int(window_minutes))
        if min_volume_multiple is not None:
            sets.append("min_volume_multiple = %s")
            params.append(min_volume_multiple)
        if direction is not None:
            sets.append("direction = %s")
            params.append(str(direction))
        if enabled is not None:
            sets.append("enabled = %s")
            params.append(bool(enabled))
        if last_fired_at is not _UNSET:
            sets.append("last_fired_at = %s")
            params.append(last_fired_at)
        if not sets:
            return await self.get_spike_alert(alert_id)
        params.append(_to_uuid_str(alert_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE spike_alerts SET {', '.join(sets)} WHERE id = %s::uuid RETURNING *",
                tuple(params),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def delete_spike_alert(self, alert_id: str | UUID, *, user_id: int | None = None) -> bool:
        async with self._tx() as conn:
            if user_id is not None:
                cur = await conn.execute(
                    "DELETE FROM spike_alerts WHERE id = %s::uuid AND user_id = %s",
                    (_to_uuid_str(alert_id), int(user_id)),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM spike_alerts WHERE id = %s::uuid",
                    (_to_uuid_str(alert_id),),
                )
            return cur.rowcount > 0

    async def upsert_unlock_reminder(
        self,
        *,
        user_id: int,
        curated_id: str | UUID,
        symbol: str,
        unlock_at: datetime,
    ) -> dict[str, Any]:
        dkey = f"unlock:{int(user_id)}:{_to_uuid_str(curated_id)}:{int(unlock_at.timestamp())}"
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO unlock_reminders (user_id, curated_id, symbol, unlock_at, enabled, dedup_key)
                VALUES (%s, %s::uuid, %s, %s, true, %s)
                ON CONFLICT (dedup_key) DO UPDATE SET enabled = true
                RETURNING *
                """,
                (int(user_id), _to_uuid_str(curated_id), str(symbol), unlock_at, dkey),
            )
            return dict(await cur.fetchone())

    async def list_pending_unlock_reminders(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM unlock_reminders WHERE enabled = true AND fired_at IS NULL ORDER BY unlock_at ASC"
            )
            return [dict(r) for r in await cur.fetchall()]

    async def mark_unlock_reminder_fired(self, reminder_id: str | UUID, *, fired_at: datetime) -> None:
        async with self._tx() as conn:
            await conn.execute(
                "UPDATE unlock_reminders SET fired_at = %s, enabled = false WHERE id = %s::uuid",
                (fired_at, _to_uuid_str(reminder_id)),
            )

    async def has_alert_delivery(self, dedup_key: str) -> bool:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM alert_deliveries WHERE dedup_key = %s LIMIT 1",
                (str(dedup_key),),
            )
            return (await cur.fetchone()) is not None

    async def record_alert_delivery(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        payload_summary: str,
        delivery_status: str = "sent",
        error_class: str | None = None,
    ) -> bool:
        """Insert idempotent delivery record; returns True if inserted, False on duplicate dedup_key."""
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO alert_deliveries (
                    user_id, alert_type, dedup_key, payload_summary, sent_at, delivery_status, error_class
                )
                VALUES (%s, %s, %s, %s, now(), %s, %s)
                ON CONFLICT (dedup_key) DO NOTHING
                RETURNING id
                """,
                (int(user_id), str(alert_type), str(dedup_key), str(payload_summary)[:400], str(delivery_status), error_class),
            )
            return (await cur.fetchone()) is not None

    async def claim_alert_delivery(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        payload_summary: str,
    ) -> bool:
        """Atomically claim alert_deliveries BEFORE sending; falls back safely on older CHECK constraint."""
        try:
            return await self.record_alert_delivery(
                user_id=user_id,
                alert_type=alert_type,
                dedup_key=dedup_key,
                payload_summary=payload_summary,
                delivery_status="claimed",
            )
        except Exception as exc:
            if "alert_deliveries_delivery_status_check" in str(exc).lower():
                logger.warning("alert_deliveries_delivery_status_check missing 'claimed'; re-run db/schema.sql")
                return await self.record_alert_delivery(
                    user_id=user_id,
                    alert_type=alert_type,
                    dedup_key=dedup_key,
                    payload_summary=payload_summary,
                    delivery_status="sent",
                )
            raise

    async def finalize_alert_delivery(
        self,
        dedup_key: str,
        *,
        delivery_status: str,
        error_class: str | None = None,
    ) -> None:
        async with self._tx() as conn:
            await conn.execute(
                """
                UPDATE alert_deliveries
                SET delivery_status = %s, error_class = %s, sent_at = now()
                WHERE dedup_key = %s
                """,
                (str(delivery_status), error_class, str(dedup_key)),
            )

    async def get_alerts_overview_stats(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = now_utc or datetime.now(timezone.utc)
        since_24h = now_dt - timedelta(hours=24)
        async with self._tx() as conn:
            u_cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE price_alert_enabled = true)::int AS price_users,
                    COUNT(*) FILTER (WHERE whale_alert_enabled = true)::int AS whale_users,
                    COUNT(*) FILTER (WHERE spike_alert_enabled = true)::int AS spike_users
                FROM user_alert_settings
                """
            )
            u_row = dict(await u_cur.fetchone() or {})
            d_cur = await conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE delivery_status = 'sent' AND sent_at >= %s)::int AS sent_24h,
                    COUNT(*) FILTER (WHERE delivery_status IN ('failed', 'blocked') AND sent_at >= %s)::int AS failed_24h
                FROM alert_deliveries
                """,
                (since_24h, since_24h),
            )
            d_row = dict(await d_cur.fetchone() or {})
            return {
                "price_users": int(u_row.get("price_users") or 0),
                "whale_users": int(u_row.get("whale_users") or 0),
                "spike_users": int(u_row.get("spike_users") or 0),
                "sent_24h": int(d_row.get("sent_24h") or 0),
                "failed_24h": int(d_row.get("failed_24h") or 0),
            }

    async def create_curated_detail(
        self,
        *,
        kind: str,
        symbol: str,
        token_name: str,
        title_bn: str,
        title_en: str,
        body_json: dict[str, Any],
        source_url: str | None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        published: bool = False,
        created_by: int | None = None,
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO details_curated (
                    kind, symbol, token_name, title_bn, title_en, body_json,
                    source_url, starts_at, ends_at, published, created_by, updated_by,
                    registry_id, coingecko_id, contract_address, chain_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    str(kind),
                    str(symbol).strip().upper(),
                    str(token_name or "").strip(),
                    str(title_bn or "").strip(),
                    str(title_en or "").strip(),
                    Jsonb(body_json or {}),
                    (source_url or "").strip() or None,
                    starts_at,
                    ends_at,
                    bool(published),
                    created_by,
                    created_by,
                    registry_id,
                    coingecko_id,
                    contract_address,
                    chain_id,
                ),
            )
            return dict(await cur.fetchone())

    async def update_curated_detail(
        self,
        curated_id: str | UUID,
        *,
        title_bn: str | None = None,
        title_en: str | None = None,
        body_json: dict[str, Any] | None = None,
        source_url: Any = _UNSET,
        starts_at: Any = _UNSET,
        ends_at: Any = _UNSET,
        published: bool | None = None,
        updated_by: int | None = None,
    ) -> dict[str, Any] | None:
        sets = ["updated_at = now()"]
        params: list[Any] = []
        if title_bn is not None:
            sets.append("title_bn = %s")
            params.append(title_bn)
        if title_en is not None:
            sets.append("title_en = %s")
            params.append(title_en)
        if body_json is not None:
            sets.append("body_json = %s")
            params.append(Jsonb(body_json))
        if source_url is not _UNSET:
            sets.append("source_url = %s")
            params.append(source_url)
        if starts_at is not _UNSET:
            sets.append("starts_at = %s")
            params.append(starts_at)
        if ends_at is not _UNSET:
            sets.append("ends_at = %s")
            params.append(ends_at)
        if published is not None:
            sets.append("published = %s")
            params.append(bool(published))
        if updated_by is not None:
            sets.append("updated_by = %s")
            params.append(int(updated_by))
        params.append(_to_uuid_str(curated_id))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"UPDATE details_curated SET {', '.join(sets)} WHERE id = %s::uuid RETURNING *",
                tuple(params),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_curated_detail(self, curated_id: str | UUID) -> dict[str, Any] | None:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM details_curated WHERE id = %s::uuid",
                (_to_uuid_str(curated_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_curated_details(
        self,
        *,
        kind: str | None = None,
        symbol: str | None = None,
        registry_id: str | None = None,
        published_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        parts: list[str] = []
        params: list[Any] = []
        if kind:
            parts.append("kind = %s")
            params.append(str(kind))
        if registry_id:
            parts.append("registry_id = %s")
            params.append(str(registry_id).strip())
        if symbol:
            parts.append("lower(symbol) = %s")
            params.append(str(symbol).strip().lower())
        if published_only:
            parts.append("published = true")
        where = f"WHERE {' AND '.join(parts)}" if parts else ""
        params.append(max(1, min(int(limit), 500)))
        async with self._tx() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM details_curated
                {where}
                ORDER BY COALESCE(starts_at, created_at) DESC, created_at DESC
                LIMIT %s
                """,
                tuple(params),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def upsert_provider_key_health(
        self,
        key_slot: int,
        *,
        status: str,
        last_success_at: Any = _UNSET,
        last_error_at: Any = _UNSET,
        last_error_class: Any = _UNSET,
        cooldown_until: Any = _UNSET,
        credits_used_estimate_this_month: int | None = None,
        month_key: str | None = None,
    ) -> dict[str, Any]:
        slot = int(key_slot)
        existing = await self.get_provider_key_health(slot)
        ls = existing.get("last_success_at") if last_success_at is _UNSET else last_success_at
        le = existing.get("last_error_at") if last_error_at is _UNSET else last_error_at
        lec = existing.get("last_error_class") if last_error_class is _UNSET else last_error_class
        cd = existing.get("cooldown_until") if cooldown_until is _UNSET else cooldown_until
        cr = (
            existing.get("credits_used_estimate_this_month", 0)
            if credits_used_estimate_this_month is None
            else int(credits_used_estimate_this_month)
        )
        mk = existing.get("month_key", "") if month_key is None else str(month_key)
        async with self._tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO provider_key_health (
                    key_slot, status, last_success_at, last_error_at, last_error_class,
                    cooldown_until, credits_used_estimate_this_month, month_key
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (key_slot) DO UPDATE SET
                    status = EXCLUDED.status,
                    last_success_at = EXCLUDED.last_success_at,
                    last_error_at = EXCLUDED.last_error_at,
                    last_error_class = EXCLUDED.last_error_class,
                    cooldown_until = EXCLUDED.cooldown_until,
                    credits_used_estimate_this_month = EXCLUDED.credits_used_estimate_this_month,
                    month_key = EXCLUDED.month_key
                RETURNING *
                """,
                (slot, str(status), ls, le, lec, cd, cr, mk),
            )
            return dict(await cur.fetchone())

    async def get_provider_key_health(self, key_slot: int) -> dict[str, Any]:
        async with self._tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM provider_key_health WHERE key_slot = %s",
                (int(key_slot),),
            )
            row = await cur.fetchone()
            if row:
                return dict(row)
        return {
            "key_slot": int(key_slot),
            "status": "unknown",
            "last_success_at": None,
            "last_error_at": None,
            "last_error_class": None,
            "cooldown_until": None,
            "credits_used_estimate_this_month": 0,
            "month_key": "",
        }

    async def list_provider_key_health(self) -> list[dict[str, Any]]:
        async with self._tx() as conn:
            cur = await conn.execute("SELECT * FROM provider_key_health ORDER BY key_slot ASC")
            return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------------
    # BME Advisor v2.2.0 Data Layer
    # ------------------------------------------------------------------
    async def get_advisor_settings(self) -> dict[str, Any]:
        default = {
            "id": 1,
            "advisor_enabled": True,
            "daily_brief_hour_dhaka": 9,
            "free_daily_limit": 3,
            "premium_daily_limit": 50,
            "updated_by": None,
            "updated_at": None,
        }
        if "advisor_settings" in self.missing_tables:
            return default
        try:
            async with self._tx(owner="advisor_settings_get") as conn:
                cur = await conn.execute("SELECT * FROM advisor_settings WHERE id = 1")
                row = await cur.fetchone()
                return dict(row) if row else default
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_settings")
                return default
            raise

    async def update_advisor_settings(
        self,
        *,
        advisor_enabled: Any = _UNSET,
        daily_brief_hour_dhaka: Any = _UNSET,
        free_daily_limit: Any = _UNSET,
        premium_daily_limit: Any = _UNSET,
        updated_by: int | None = None,
    ) -> dict[str, Any]:
        cur_cfg = await self.get_advisor_settings()
        new_enabled = bool(cur_cfg["advisor_enabled"]) if advisor_enabled is _UNSET else bool(advisor_enabled)
        new_hour = int(cur_cfg["daily_brief_hour_dhaka"]) if daily_brief_hour_dhaka is _UNSET else max(0, min(23, int(daily_brief_hour_dhaka)))
        new_free = int(cur_cfg["free_daily_limit"]) if free_daily_limit is _UNSET else max(0, min(1000, int(free_daily_limit)))
        new_prem = int(cur_cfg["premium_daily_limit"]) if premium_daily_limit is _UNSET else max(0, min(1000, int(premium_daily_limit)))
        if "advisor_settings" in self.missing_tables:
            return {
                "id": 1,
                "advisor_enabled": new_enabled,
                "daily_brief_hour_dhaka": new_hour,
                "free_daily_limit": new_free,
                "premium_daily_limit": new_prem,
                "updated_by": updated_by,
            }
        async with self._tx(owner="advisor_settings_set") as conn:
            cur = await conn.execute(
                """
                INSERT INTO advisor_settings (
                    id, advisor_enabled, daily_brief_hour_dhaka, free_daily_limit, premium_daily_limit, updated_by, updated_at
                )
                VALUES (1, %s, %s, %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    advisor_enabled = EXCLUDED.advisor_enabled,
                    daily_brief_hour_dhaka = EXCLUDED.daily_brief_hour_dhaka,
                    free_daily_limit = EXCLUDED.free_daily_limit,
                    premium_daily_limit = EXCLUDED.premium_daily_limit,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now()
                RETURNING *
                """,
                (new_enabled, new_hour, new_free, new_prem, updated_by),
            )
            return dict(await cur.fetchone())

    async def get_advisor_profile(self, user_id: int) -> dict[str, Any] | None:
        if "advisor_profiles" in self.missing_tables:
            return None
        try:
            async with self._tx(owner="advisor_profile_get") as conn:
                cur = await conn.execute("SELECT * FROM advisor_profiles WHERE user_id = %s", (int(user_id),))
                row = await cur.fetchone()
                return dict(row) if row else None
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_profiles")
                return None
            raise

    async def upsert_advisor_profile(
        self,
        user_id: int,
        *,
        budget_usdt: Any = _UNSET,
        alpha_points: Any = _UNSET,
        alpha_points_stated_at: Any = _UNSET,
        preferred_category: Any = _UNSET,
        risk_style: Any = _UNSET,
        beginner_mode: Any = _UNSET,
        daily_brief_opt_in: Any = _UNSET,
    ) -> dict[str, Any]:
        prev = await self.get_advisor_profile(user_id) or {}
        b_val = prev.get("budget_usdt") if budget_usdt is _UNSET else budget_usdt
        ap_val = prev.get("alpha_points") if alpha_points is _UNSET else alpha_points
        ap_at = prev.get("alpha_points_stated_at") if alpha_points_stated_at is _UNSET else alpha_points_stated_at
        pc_val = prev.get("preferred_category") if preferred_category is _UNSET else preferred_category
        rs_val = prev.get("risk_style") if risk_style is _UNSET else risk_style
        bm_val = bool(prev.get("beginner_mode", False)) if beginner_mode is _UNSET else bool(beginner_mode)
        db_val = bool(prev.get("daily_brief_opt_in", False)) if daily_brief_opt_in is _UNSET else bool(daily_brief_opt_in)
        if "advisor_profiles" in self.missing_tables:
            return {
                "user_id": int(user_id),
                "budget_usdt": b_val,
                "alpha_points": ap_val,
                "alpha_points_stated_at": ap_at,
                "preferred_category": pc_val,
                "risk_style": rs_val,
                "beginner_mode": bm_val,
                "daily_brief_opt_in": db_val,
            }
        try:
            async with self._tx(owner="advisor_profile_set") as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO advisor_profiles (
                        user_id, budget_usdt, alpha_points, alpha_points_stated_at,
                        preferred_category, risk_style, beginner_mode, daily_brief_opt_in,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now(), now())
                    ON CONFLICT (user_id) DO UPDATE SET
                        budget_usdt = EXCLUDED.budget_usdt,
                        alpha_points = EXCLUDED.alpha_points,
                        alpha_points_stated_at = EXCLUDED.alpha_points_stated_at,
                        preferred_category = EXCLUDED.preferred_category,
                        risk_style = EXCLUDED.risk_style,
                        beginner_mode = EXCLUDED.beginner_mode,
                        daily_brief_opt_in = EXCLUDED.daily_brief_opt_in,
                        updated_at = now()
                    RETURNING *
                    """,
                    (int(user_id), b_val, ap_val, ap_at, pc_val, rs_val, bm_val, db_val),
                )
                return dict(await cur.fetchone())
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_profiles")
                return {"user_id": int(user_id), "beginner_mode": bm_val, "daily_brief_opt_in": db_val}
            raise

    async def delete_advisor_profile_figures(self, user_id: int) -> bool:
        if "advisor_profiles" in self.missing_tables:
            return False
        try:
            async with self._tx(owner="advisor_profile_clear") as conn:
                await conn.execute(
                    """
                    UPDATE advisor_profiles
                    SET budget_usdt = NULL,
                        alpha_points = NULL,
                        alpha_points_stated_at = NULL,
                        preferred_category = NULL,
                        risk_style = NULL,
                        updated_at = now()
                    WHERE user_id = %s
                    """,
                    (int(user_id),),
                )
            return True
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_profiles")
                return False
            raise

    async def get_advisor_daily_usage(self, user_id: int, usage_date_dhaka: Any) -> int:
        if "advisor_daily_usage" in self.missing_tables:
            return 0
        try:
            async with self._tx(owner="advisor_usage_get") as conn:
                cur = await conn.execute(
                    "SELECT question_count FROM advisor_daily_usage WHERE user_id = %s AND usage_date_dhaka = %s",
                    (int(user_id), usage_date_dhaka),
                )
                row = await cur.fetchone()
                return int(row["question_count"]) if row else 0
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_daily_usage")
                return 0
            raise

    async def atomic_increment_advisor_daily_usage(
        self,
        user_id: int,
        usage_date_dhaka: Any,
        *,
        limit: int,
        premium_at_count: bool,
    ) -> tuple[bool, int]:
        """Atomically increment daily question count ONLY when current count < limit."""
        if limit <= 0 or "advisor_daily_usage" in self.missing_tables:
            cur_used = await self.get_advisor_daily_usage(user_id, usage_date_dhaka)
            return (True if limit > 0 else False), cur_used
        try:
            async with self._tx(owner="advisor_usage_inc") as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO advisor_daily_usage (
                        user_id, usage_date_dhaka, question_count, premium_at_count, limit_applied, updated_at
                    )
                    VALUES (%s, %s, 1, %s, %s, now())
                    ON CONFLICT (user_id, usage_date_dhaka) DO UPDATE SET
                        question_count = advisor_daily_usage.question_count + 1,
                        premium_at_count = EXCLUDED.premium_at_count,
                        limit_applied = EXCLUDED.limit_applied,
                        updated_at = now()
                    WHERE advisor_daily_usage.question_count < %s
                    RETURNING question_count
                    """,
                    (int(user_id), usage_date_dhaka, bool(premium_at_count), int(limit), int(limit)),
                )
                row = await cur.fetchone()
                if row:
                    return True, int(row["question_count"])
                cur2 = await conn.execute(
                    "SELECT question_count FROM advisor_daily_usage WHERE user_id = %s AND usage_date_dhaka = %s",
                    (int(user_id), usage_date_dhaka),
                )
                r2 = await cur2.fetchone()
                return False, (int(r2["question_count"]) if r2 else int(limit))
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_daily_usage")
                return True, 0
            raise

    async def rollback_advisor_daily_usage(self, user_id: int, usage_date_dhaka: Any) -> int:
        """Refund one daily question charge (e.g. after timeout or error); never drops below 0."""
        if "advisor_daily_usage" in self.missing_tables:
            return 0
        try:
            async with self._tx(owner="advisor_usage_refund") as conn:
                cur = await conn.execute(
                    """
                    UPDATE advisor_daily_usage
                    SET question_count = GREATEST(0, question_count - 1),
                        updated_at = now()
                    WHERE user_id = %s AND usage_date_dhaka = %s
                    RETURNING question_count
                    """,
                    (int(user_id), usage_date_dhaka),
                )
                row = await cur.fetchone()
                return int(row["question_count"]) if row else 0
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_daily_usage")
                return 0
            raise

    async def get_advisor_stats_for_date(self, usage_date_dhaka: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "total_questions": 0,
            "free_questions": 0,
            "premium_questions": 0,
            "active_watches": 0,
            "briefs_sent_today": 0,
            "actions_today": 0,
        }
        try:
            async with self._tx(owner="advisor_stats") as conn:
                if "advisor_daily_usage" not in self.missing_tables:
                    cur = await conn.execute(
                        """
                        SELECT
                            COALESCE(SUM(question_count), 0) AS total_q,
                            COALESCE(SUM(CASE WHEN NOT premium_at_count THEN question_count ELSE 0 END), 0) AS free_q,
                            COALESCE(SUM(CASE WHEN premium_at_count THEN question_count ELSE 0 END), 0) AS prem_q
                        FROM advisor_daily_usage WHERE usage_date_dhaka = %s
                        """,
                        (usage_date_dhaka,),
                    )
                    r = await cur.fetchone()
                    if r:
                        out["total_questions"] = int(r["total_q"] or 0)
                        out["free_questions"] = int(r["free_q"] or 0)
                        out["premium_questions"] = int(r["prem_q"] or 0)
                if "advisor_watches" not in self.missing_tables:
                    wcur = await conn.execute("SELECT COUNT(*) AS c FROM advisor_watches")
                    wr = await wcur.fetchone()
                    if wr:
                        out["active_watches"] = int(wr["c"] or 0)
                if "advisor_profiles" not in self.missing_tables:
                    bcur = await conn.execute(
                        "SELECT COUNT(*) AS c FROM advisor_profiles WHERE daily_brief_last_sent_date = %s",
                        (usage_date_dhaka,),
                    )
                    br = await bcur.fetchone()
                    if br:
                        out["briefs_sent_today"] = int(br["c"] or 0)
                if "advisor_action_log" not in self.missing_tables:
                    acur = await conn.execute(
                        "SELECT COUNT(*) AS c FROM advisor_action_log WHERE created_at >= now() - interval '24 hours'"
                    )
                    ar = await acur.fetchone()
                    if ar:
                        out["actions_today"] = int(ar["c"] or 0)
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                return out
            raise
        return out

    async def get_advisor_context(self, user_id: int, *, now_utc: datetime | None = None) -> dict[str, Any] | None:
        if "advisor_context" in self.missing_tables:
            return None
        now_dt = now_utc or datetime.now(timezone.utc)
        try:
            async with self._tx(owner="advisor_ctx_get") as conn:
                cur = await conn.execute(
                    "SELECT context_json FROM advisor_context WHERE user_id = %s AND expires_at > %s",
                    (int(user_id), now_dt),
                )
                row = await cur.fetchone()
                if not row:
                    return None
                cj = row.get("context_json")
                if isinstance(cj, str):
                    try:
                        cj = json.loads(cj)
                    except ValueError:
                        return None
                return dict(cj) if isinstance(cj, dict) else None
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_context")
                return None
            raise

    async def upsert_advisor_context(self, user_id: int, context_json: dict[str, Any], *, expires_at: datetime) -> None:
        if "advisor_context" in self.missing_tables:
            return
        try:
            async with self._tx(owner="advisor_ctx_set") as conn:
                await conn.execute(
                    """
                    INSERT INTO advisor_context (user_id, context_json, expires_at, updated_at)
                    VALUES (%s, %s::jsonb, %s, now())
                    ON CONFLICT (user_id) DO UPDATE SET
                        context_json = EXCLUDED.context_json,
                        expires_at = EXCLUDED.expires_at,
                        updated_at = now()
                    """,
                    (int(user_id), json.dumps(context_json, default=str), expires_at),
                )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_context")
                return
            raise

    async def delete_advisor_context(self, user_id: int) -> None:
        if "advisor_context" in self.missing_tables:
            return
        try:
            async with self._tx(owner="advisor_ctx_del") as conn:
                await conn.execute("DELETE FROM advisor_context WHERE user_id = %s", (int(user_id),))
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_context")
                return
            raise

    async def append_advisor_session_message(
        self,
        user_id: int,
        session_id: str,
        role: str,
        text: str,
        *,
        answer_payload: dict[str, Any] | None = None,
        session_expires_at: datetime | None = None,
    ) -> None:
        if "advisor_session_messages" in self.missing_tables:
            return
        exp = session_expires_at or (datetime.now(timezone.utc) + timedelta(minutes=20))
        norm_role = "advisor" if str(role).lower() == "assistant" else str(role)
        payload_s = json.dumps(answer_payload, default=str) if answer_payload is not None else None
        for cand_role in (norm_role, "advisor" if norm_role != "advisor" else "assistant"):
            try:
                async with self._tx(owner="advisor_sess_add") as conn:
                    await conn.execute(
                        """
                        INSERT INTO advisor_session_messages (user_id, session_id, role, text, answer_payload, session_expires_at)
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                        """,
                        (int(user_id), str(session_id), cand_role, str(text)[:2000], payload_s, exp),
                    )
                return
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_table_error(exc):
                    self._record_missing_table("advisor_session_messages")
                    return
                if "checkviolation" in type(exc).__name__.lower() or "check constraint" in str(exc).lower():
                    continue
                raise

    async def list_advisor_session_messages(
        self, user_id: int, session_id: str, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        if "advisor_session_messages" in self.missing_tables:
            return []
        now_dt = now_utc or datetime.now(timezone.utc)
        try:
            async with self._tx(owner="advisor_sess_list") as conn:
                cur = await conn.execute(
                    """
                    SELECT * FROM advisor_session_messages
                    WHERE user_id = %s AND session_id = %s AND session_expires_at > %s
                    ORDER BY id ASC LIMIT 50
                    """,
                    (int(user_id), str(session_id), now_dt),
                )
                out: list[dict[str, Any]] = []
                for r in await cur.fetchall():
                    item = dict(r)
                    if item.get("role") == "advisor":
                        item["role"] = "assistant"
                    ap = item.get("answer_payload")
                    if isinstance(ap, str):
                        try:
                            item["answer_payload"] = json.loads(ap)
                        except ValueError:
                            item["answer_payload"] = None
                    out.append(item)
                return out
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_session_messages")
                return []
            raise

    async def delete_advisor_session(self, user_id: int, session_id: str | None = None) -> int:
        deleted = 0
        for tbl in ("advisor_session_messages", "advisor_context", "advisor_pending_actions"):
            if tbl in self.missing_tables:
                continue
            try:
                async with self._tx(owner="advisor_sess_del") as conn:
                    if tbl == "advisor_session_messages":
                        if session_id:
                            cur = await conn.execute(
                                "DELETE FROM advisor_session_messages WHERE user_id = %s AND session_id = %s",
                                (int(user_id), str(session_id)),
                            )
                        else:
                            cur = await conn.execute(
                                "DELETE FROM advisor_session_messages WHERE user_id = %s",
                                (int(user_id),),
                            )
                        deleted = int(cur.rowcount or 0)
                    elif tbl == "advisor_context":
                        await conn.execute("DELETE FROM advisor_context WHERE user_id = %s", (int(user_id),))
                    else:
                        await conn.execute("DELETE FROM advisor_pending_actions WHERE user_id = %s", (int(user_id),))
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_table_error(exc):
                    self._record_missing_table(tbl)
                    continue
                raise
        return deleted

    async def create_advisor_pending_action(
        self,
        *,
        token: str,
        user_id: int,
        surface: str,
        pending_kind: str,
        intent: str,
        parameters: dict[str, Any],
        options_json: list[dict[str, Any]],
        expires_at: datetime,
    ) -> None:
        if "advisor_pending_actions" in self.missing_tables:
            raise RuntimeError("advisor_pending_actions table is unavailable")
        norm_surf = "web" if str(surface).lower() == "webapp" else str(surface)
        norm_kind = (
            "clarification"
            if str(pending_kind).lower() in ("clarify", "clarification")
            else ("confirmation" if str(pending_kind).lower() in ("confirm", "confirmation") else str(pending_kind))
        )
        try:
            async with self._tx(owner="advisor_pending_add") as conn:
                await conn.execute(
                    """
                    INSERT INTO advisor_pending_actions (
                        token, user_id, surface, pending_kind, intent, parameters, options_json, consumed, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, false, %s)
                    ON CONFLICT (token) DO NOTHING
                    """,
                    (
                        str(token),
                        int(user_id),
                        norm_surf,
                        norm_kind,
                        str(intent),
                        json.dumps(parameters, default=str),
                        json.dumps(options_json, default=str),
                        expires_at,
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_pending_actions")
            raise

    async def consume_advisor_pending_action(
        self,
        token: str,
        user_id: int,
        *,
        surface: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        if "advisor_pending_actions" in self.missing_tables:
            return None
        now_dt = now_utc or datetime.now(timezone.utc)
        norm_surf = "web" if str(surface).lower() == "webapp" else str(surface)
        try:
            async with self._tx(owner="advisor_pending_consume") as conn:
                cur = await conn.execute(
                    """
                    UPDATE advisor_pending_actions
                    SET consumed = true
                    WHERE token = %s AND user_id = %s AND surface IN (%s, %s) AND consumed = false AND expires_at > %s
                    RETURNING *
                    """,
                    (str(token), int(user_id), str(surface), norm_surf, now_dt),
                )
                row = await cur.fetchone()
                if not row:
                    return None
                item = dict(row)
                if item.get("pending_kind") == "clarification":
                    item["pending_kind"] = "clarify"
                elif item.get("pending_kind") == "confirmation":
                    item["pending_kind"] = "confirm"
                if isinstance(item.get("parameters"), str):
                    try:
                        item["parameters"] = json.loads(item["parameters"])
                    except ValueError:
                        item["parameters"] = {}
                if isinstance(item.get("options_json"), str):
                    try:
                        item["options_json"] = json.loads(item["options_json"])
                    except ValueError:
                        item["options_json"] = []
                return item
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_pending_actions")
                return None
            raise

    async def add_advisor_watch(
        self, user_id: int, event_id: str, *, created_reward_usdt: Any = None
    ) -> dict[str, Any]:
        if "advisor_watches" in self.missing_tables:
            return {"user_id": int(user_id), "event_id": str(event_id)}
        try:
            async with self._tx(owner="advisor_watch_add") as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO advisor_watches (user_id, event_id, created_reward_usdt, last_alerted_reward_usdt)
                    VALUES (%s, %s::uuid, %s, %s)
                    ON CONFLICT (user_id, event_id) DO UPDATE SET
                        created_reward_usdt = COALESCE(advisor_watches.created_reward_usdt, EXCLUDED.created_reward_usdt)
                    RETURNING *
                    """,
                    (int(user_id), str(event_id), created_reward_usdt, created_reward_usdt),
                )
                return dict(await cur.fetchone())
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_watches")
                return {"user_id": int(user_id), "event_id": str(event_id)}
            raise

    async def list_advisor_watches(self, user_id: int) -> list[dict[str, Any]]:
        if "advisor_watches" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_watch_list") as conn:
                cur = await conn.execute(
                    "SELECT * FROM advisor_watches WHERE user_id = %s ORDER BY created_at DESC",
                    (int(user_id),),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_watches")
                return []
            raise

    async def list_all_active_advisor_watches(self) -> list[dict[str, Any]]:
        if "advisor_watches" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_watch_all") as conn:
                cur = await conn.execute(
                    "SELECT * FROM advisor_watches ORDER BY id ASC LIMIT 5000"
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_watches")
                return []
            raise

    async def update_advisor_watch_trigger(
        self,
        watch_id: int,
        *,
        last_alerted_reward_usdt: Any = _UNSET,
        trigger_state: dict[str, Any],
    ) -> None:
        if "advisor_watches" in self.missing_tables:
            return
        try:
            async with self._tx(owner="advisor_watch_upd") as conn:
                if last_alerted_reward_usdt is _UNSET:
                    await conn.execute(
                        "UPDATE advisor_watches SET trigger_state = %s::jsonb WHERE id = %s",
                        (json.dumps(trigger_state, default=str), int(watch_id)),
                    )
                else:
                    await conn.execute(
                        "UPDATE advisor_watches SET last_alerted_reward_usdt = %s, trigger_state = %s::jsonb WHERE id = %s",
                        (last_alerted_reward_usdt, json.dumps(trigger_state, default=str), int(watch_id)),
                    )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_watches")
                return
            raise

    async def remove_advisor_watch(self, user_id: int, event_id: str) -> bool:
        if "advisor_watches" in self.missing_tables:
            return False
        try:
            async with self._tx(owner="advisor_watch_del") as conn:
                cur = await conn.execute(
                    "DELETE FROM advisor_watches WHERE user_id = %s AND event_id = %s::uuid",
                    (int(user_id), str(event_id)),
                )
                return int(cur.rowcount or 0) > 0
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_watches")
                return False
            raise

    async def add_advisor_my_event(self, user_id: int, event_id: str, *, joined_note: str | None = None) -> dict[str, Any]:
        if "advisor_my_events" in self.missing_tables:
            return {"user_id": int(user_id), "event_id": str(event_id)}
        try:
            async with self._tx(owner="advisor_myev_add") as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO advisor_my_events (user_id, event_id, joined_note)
                    VALUES (%s, %s::uuid, %s)
                    ON CONFLICT (user_id, event_id) DO UPDATE SET
                        joined_note = COALESCE(EXCLUDED.joined_note, advisor_my_events.joined_note)
                    RETURNING *
                    """,
                    (int(user_id), str(event_id), joined_note),
                )
                return dict(await cur.fetchone())
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_my_events")
                return {"user_id": int(user_id), "event_id": str(event_id)}
            raise

    async def list_advisor_my_events(self, user_id: int) -> list[dict[str, Any]]:
        if "advisor_my_events" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_myev_list") as conn:
                cur = await conn.execute(
                    "SELECT * FROM advisor_my_events WHERE user_id = %s ORDER BY created_at DESC",
                    (int(user_id),),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_my_events")
                return []
            raise

    async def list_all_advisor_my_events(self) -> list[dict[str, Any]]:
        if "advisor_my_events" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_myev_all") as conn:
                cur = await conn.execute("SELECT * FROM advisor_my_events ORDER BY id ASC LIMIT 5000")
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_my_events")
                return []
            raise

    async def update_advisor_my_event_reminders(self, entry_id: int, claim_reminders_sent: dict[str, Any]) -> None:
        if "advisor_my_events" in self.missing_tables:
            return
        try:
            async with self._tx(owner="advisor_myev_rem") as conn:
                await conn.execute(
                    "UPDATE advisor_my_events SET claim_reminders_sent = %s::jsonb WHERE id = %s",
                    (json.dumps(claim_reminders_sent, default=str), int(entry_id)),
                )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_my_events")
                return
            raise

    async def remove_advisor_my_event(self, user_id: int, event_id: str) -> bool:
        if "advisor_my_events" in self.missing_tables:
            return False
        try:
            async with self._tx(owner="advisor_myev_del") as conn:
                cur = await conn.execute(
                    "DELETE FROM advisor_my_events WHERE user_id = %s AND event_id = %s::uuid",
                    (int(user_id), str(event_id)),
                )
                return int(cur.rowcount or 0) > 0
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_my_events")
                return False
            raise

    async def log_advisor_action(
        self,
        actor_user_id: int,
        actor_role: str,
        action: str,
        *,
        target: str | None = None,
        parameters: dict[str, Any] | None = None,
        before_value: str | None = None,
        after_value: str | None = None,
        surface: str = "bot",
    ) -> None:
        if "advisor_action_log" in self.missing_tables:
            return
        norm_surf = "web" if str(surface).lower() == "webapp" else str(surface)
        try:
            async with self._tx(owner="advisor_action_log") as conn:
                await conn.execute(
                    """
                    INSERT INTO advisor_action_log (
                        actor_user_id, actor_role, action, target, parameters, before_value, after_value, surface
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                    """,
                    (
                        int(actor_user_id),
                        str(actor_role),
                        str(action),
                        target,
                        json.dumps(parameters or {}, default=str),
                        before_value,
                        after_value,
                        norm_surf,
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_action_log")
                return
            raise

    async def list_advisor_action_logs(self, *, limit: int = 25) -> list[dict[str, Any]]:
        if "advisor_action_log" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_action_logs") as conn:
                cur = await conn.execute(
                    "SELECT * FROM advisor_action_log ORDER BY created_at DESC LIMIT %s",
                    (max(1, min(100, int(limit))),),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_action_log")
                return []
            raise

    async def increment_advisor_trending(self, question_type: str, language_bucket: str, day_dhaka: Any) -> None:
        if "advisor_trending_counts" in self.missing_tables:
            return
        try:
            async with self._tx(owner="advisor_trend_inc") as conn:
                await conn.execute(
                    """
                    INSERT INTO advisor_trending_counts (question_type, language_bucket, day_dhaka, answer_count)
                    VALUES (%s, %s, %s, 1)
                    ON CONFLICT (question_type, language_bucket, day_dhaka) DO UPDATE SET
                        answer_count = advisor_trending_counts.answer_count + 1
                    """,
                    (str(question_type), str(language_bucket), day_dhaka),
                )
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_trending_counts")
                return
            raise

    async def list_advisor_trending_rows(self, since_day_dhaka: Any) -> list[dict[str, Any]]:
        if "advisor_trending_counts" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_trend_list") as conn:
                cur = await conn.execute(
                    "SELECT question_type, language_bucket, day_dhaka, answer_count FROM advisor_trending_counts WHERE day_dhaka >= %s",
                    (since_day_dhaka,),
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_trending_counts")
                return []
            raise

    async def get_advisor_recommended_pins(self) -> list[dict[str, Any]]:
        if "advisor_recommended_pins" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_pins_get") as conn:
                cur = await conn.execute("SELECT * FROM advisor_recommended_pins ORDER BY sort_order ASC NULLS LAST, question_type ASC")
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_recommended_pins")
                return []
            raise

    async def set_advisor_recommended_pin(
        self,
        question_type: str,
        *,
        pinned: Any = _UNSET,
        hidden: Any = _UNSET,
        sort_order: Any = _UNSET,
        updated_by: int | None = None,
    ) -> dict[str, Any]:
        cur_rows = await self.get_advisor_recommended_pins()
        existing = next((r for r in cur_rows if r.get("question_type") == question_type), {})
        p_val = bool(existing.get("pinned", False)) if pinned is _UNSET else bool(pinned)
        h_val = bool(existing.get("hidden", False)) if hidden is _UNSET else bool(hidden)
        s_val = existing.get("sort_order") if sort_order is _UNSET else sort_order
        if "advisor_recommended_pins" in self.missing_tables:
            return {"question_type": str(question_type), "pinned": p_val, "hidden": h_val, "sort_order": s_val}
        try:
            async with self._tx(owner="advisor_pins_set") as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO advisor_recommended_pins (question_type, pinned, hidden, sort_order, updated_by, updated_at)
                    VALUES (%s, %s, %s, %s, %s, now())
                    ON CONFLICT (question_type) DO UPDATE SET
                        pinned = EXCLUDED.pinned,
                        hidden = EXCLUDED.hidden,
                        sort_order = EXCLUDED.sort_order,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = now()
                    RETURNING *
                    """,
                    (str(question_type), p_val, h_val, s_val, updated_by),
                )
                return dict(await cur.fetchone())
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_recommended_pins")
                return {"question_type": str(question_type), "pinned": p_val, "hidden": h_val, "sort_order": s_val}
            raise

    async def reset_advisor_trending_counts(self, *, also_clear_pins: bool = False) -> None:
        tables = ("advisor_trending_counts", "advisor_recommended_pins") if also_clear_pins else ("advisor_trending_counts",)
        for tbl in tables:
            if tbl in self.missing_tables:
                continue
            try:
                async with self._tx(owner="advisor_trend_reset") as conn:
                    await conn.execute(f"DELETE FROM {tbl}")
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_table_error(exc):
                    self._record_missing_table(tbl)
                    continue
                raise

    async def list_daily_brief_candidates(self) -> list[dict[str, Any]]:
        if "advisor_profiles" in self.missing_tables:
            return []
        try:
            async with self._tx(owner="advisor_brief_cands") as conn:
                cur = await conn.execute(
                    """
                    SELECT ap.*, u.language, u.is_blocked, u.notifications_on
                    FROM advisor_profiles ap
                    JOIN users u ON u.id = ap.user_id
                    WHERE ap.daily_brief_opt_in = true
                      AND COALESCE(u.is_blocked, false) = false
                      AND COALESCE(u.notifications_on, true) = true
                    """
                )
                return [dict(r) for r in await cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_profiles")
                return []
            raise

    async def mark_daily_brief_sent(self, user_id: int, sent_date_dhaka: Any) -> bool:
        if "advisor_profiles" in self.missing_tables:
            return False
        try:
            async with self._tx(owner="advisor_brief_mark") as conn:
                cur = await conn.execute(
                    """
                    UPDATE advisor_profiles
                    SET daily_brief_last_sent_date = %s, updated_at = now()
                    WHERE user_id = %s AND (daily_brief_last_sent_date IS DISTINCT FROM %s)
                    """,
                    (sent_date_dhaka, int(user_id), sent_date_dhaka),
                )
                return int(cur.rowcount or 0) > 0
        except Exception as exc:  # noqa: BLE001
            if self._is_undefined_table_error(exc):
                self._record_missing_table("advisor_profiles")
                return False
            raise

    async def prune_expired_advisor_data(self, *, now_utc: datetime | None = None) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        total = 0
        queries = (
            ("advisor_session_messages", "DELETE FROM advisor_session_messages WHERE session_expires_at <= %s", (now_dt,)),
            ("advisor_context", "DELETE FROM advisor_context WHERE expires_at <= %s", (now_dt,)),
            ("advisor_pending_actions", "DELETE FROM advisor_pending_actions WHERE expires_at <= %s OR consumed = true", (now_dt - timedelta(hours=1),)),
            ("advisor_daily_usage", "DELETE FROM advisor_daily_usage WHERE usage_date_dhaka < (%s::date - 90)", (now_dt.date(),)),
            ("advisor_trending_counts", "DELETE FROM advisor_trending_counts WHERE day_dhaka < (%s::date - 30)", (now_dt.date(),)),
            ("advisor_action_log", "DELETE FROM advisor_action_log WHERE created_at < %s", (now_dt - timedelta(days=180),)),
        )
        for tbl, sql, params in queries:
            if tbl in self.missing_tables:
                continue
            try:
                async with self._tx(owner="advisor_prune", lane="backfills") as conn:
                    c = await conn.execute(sql, params)
                    total += int(c.rowcount or 0)
            except Exception as exc:  # noqa: BLE001
                if self._is_undefined_table_error(exc):
                    self._record_missing_table(tbl)
                    continue
                raise
        return total
