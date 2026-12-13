"""Audit tests for ONE complete, idempotent, non-destructive db/schema.sql + startup checks."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bot.config import BOT_VERSION
from bot.db import (
    REQUIRED_COLUMNS_BY_TABLE,
    REQUIRED_TABLES,
    Database,
    find_missing_columns,
)
from bot.health import HealthState
from bot.services.error_log import VALID_COMPONENTS

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "db" / "schema.sql"


def _strip_sql_comments(sql: str) -> str:
    """Remove -- single-line and /* ... */ block SQL comments for static DDL auditing."""
    no_block = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    return "\n".join(
        line.split("--", 1)[0] for line in no_block.splitlines()
    )


def test_single_schema_sql_contains_all_tables_columns_constraints_indexes_and_header() -> None:
    """Audit code vs db/schema.sql: every required table, column, component, and unique/dedupe index is present."""
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"
    assert SCHEMA_PATH.exists()

    raw_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    ddl_sql = _strip_sql_comments(raw_sql)

    # 1. Clear owner-friendly header comment with version, date, safe re-run, no data loss
    header = "\n".join(raw_sql.splitlines()[:25])
    assert "1.11.1" in header
    assert "2026-12-13" in header
    assert "Supabase" in header
    assert "NO DATA LOSS" in header or "no data loss" in header.lower()
    assert "RE-RUN" in header.upper()

    # 2. Every required table has CREATE TABLE IF NOT EXISTS
    for table in REQUIRED_TABLES:
        assert re.search(
            rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(?:public\.)?{re.escape(table)}\b",
            ddl_sql,
            re.IGNORECASE,
        ), f"Missing CREATE TABLE IF NOT EXISTS for {table}"

    # 3. Every required column for every table appears in schema.sql
    for table, cols in REQUIRED_COLUMNS_BY_TABLE.items():
        for col in cols:
            assert re.search(rf"\b{re.escape(col)}\b", ddl_sql), (
                f"Column {table}.{col} not found in db/schema.sql"
            )

    # 4. Every component used in bot/ AND every VALID_COMPONENTS value (incl. 'gemini')
    #    appears in BOTH CREATE TABLE error_logs AND idempotent ALTER TABLE constraint refresh
    used_components: set[str] = set()
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for m in re.finditer(r'component\s*=\s*"([a-z0-9_]+)"', src):
            used_components.add(m.group(1))
    assert "gemini" in used_components
    all_expected = sorted(set(VALID_COMPONENTS) | used_components)

    # Locate the ALTER TABLE public.error_logs ADD CONSTRAINT error_logs_component_check block
    m_alter = re.search(
        r"ALTER\s+TABLE\s+public\.error_logs\s+ADD\s+CONSTRAINT\s+error_logs_component_check\s+CHECK\s*\((.*?)\);",
        ddl_sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert m_alter is not None, "Missing idempotent ALTER TABLE error_logs_component_check in db/schema.sql"
    alter_block = m_alter.group(1)
    for comp in all_expected:
        assert f"'{comp}'" in alter_block, (
            f"Component {comp!r} missing from ALTER TABLE error_logs_component_check in db/schema.sql"
        )

    # 5. Key unique constraints and dedupe indexes present
    assert "UNIQUE (source, source_event_id)" in ddl_sql
    assert "log_id text NOT NULL UNIQUE" in ddl_sql
    assert "idx_notifications_log_unique_dedupe" in ddl_sql
    assert "idx_leaderboard_event_fetched" in ddl_sql
    assert "idx_leaderboard_event_hash" in ddl_sql


def test_single_schema_sql_is_idempotent_non_destructive_and_no_separate_migration_instructions() -> None:
    """Verify idempotency statements, ZERO destructive DDL/DML, and single-file owner instructions."""
    raw_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    ddl_sql = _strip_sql_comments(raw_sql)

    # Required idempotency constructs
    assert "CREATE EXTENSION IF NOT EXISTS" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS" in ddl_sql
    assert "ADD COLUMN IF NOT EXISTS" in ddl_sql
    assert "DROP CONSTRAINT IF EXISTS" in ddl_sql
    assert "CREATE INDEX IF NOT EXISTS" in ddl_sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS" in ddl_sql
    assert "ON CONFLICT (key) DO UPDATE" in ddl_sql

    # ZERO destructive statements (no DROP TABLE, TRUNCATE, DELETE, DROP COLUMN, DROP SCHEMA)
    for forbidden_pat, label in (
        (r"\bDROP\s+TABLE\b", "DROP TABLE"),
        (r"\bTRUNCATE\b", "TRUNCATE"),
        (r"\bDELETE\s+FROM\b", "DELETE FROM"),
        (r"\bDROP\s+COLUMN\b", "DROP COLUMN"),
        (r"\bDROP\s+SCHEMA\b", "DROP SCHEMA"),
    ):
        assert not re.search(forbidden_pat, ddl_sql, re.IGNORECASE), (
            f"Destructive statement {label} found in db/schema.sql!"
        )

    # Runtime code and README must point owner ONLY to db/schema.sql (no separate migration snippet)
    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "db/schema.sql" in readme_txt
    assert "20261213_add_gemini_error_log_component" not in readme_txt
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "20261213_add_gemini_error_log_component" not in src, (
            f"{py_file} still tells owner to run a separate migration file instead of db/schema.sql"
        )


@pytest.mark.asyncio
async def test_startup_verification_warns_clearly_on_missing_column_and_constraint_without_crashing() -> None:
    """Startup verify_connection_and_schema() logs clear db/schema.sql warnings for missing columns
    and missing constraint values without crashing the worker.
    """
    # Direct unit test of find_missing_columns
    partial_cols = {t: set(cs) for t, cs in REQUIRED_COLUMNS_BY_TABLE.items()}
    partial_cols["events"].discard("leaderboard_url")
    partial_cols["notifications_log"].discard("dedupe_key")
    assert find_missing_columns(partial_cols) == [
        "events.leaderboard_url",
        "notifications_log.dedupe_key",
    ]

    # Simulate DB missing events.leaderboard_url AND missing 'gemini' in error_logs_component_check
    col_rows = [
        {"table_name": t, "column_name": c}
        for t, cs in partial_cols.items()
        for c in cs
    ]
    old_constraint_def = (
        "CHECK ((component = ANY (ARRAY['announcements'::text, 'alpha'::text, 'web3'::text, "
        "'leaderboard'::text, 'onchain'::text, 'notify'::text, 'telegram'::text, 'db'::text, "
        "'admin'::text, 'wizard'::text, 'cache'::text, 'health'::text, 'main'::text])))"
    )

    class _FakeCur:
        def __init__(self, one: Any = None, many: list[Any] | None = None) -> None:
            self._one = one
            self._many = many if many is not None else []

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[Any]:
            return self._many

    cursors = (
        [_FakeCur(), _FakeCur({"ok": 1})]
        + [_FakeCur({"reg": t}) for t in REQUIRED_TABLES]
        + [_FakeCur(many=col_rows), _FakeCur({"def": old_constraint_def})]
    )

    class _FakeConn:
        def __init__(self, queue: list[_FakeCur]) -> None:
            self._q = list(queue)

        async def execute(self, sql: str, params: Any = None) -> _FakeCur:
            return self._q.pop(0)

        @asynccontextmanager
        async def transaction(self):
            yield

    class _FakePool:
        @asynccontextmanager
        async def connection(self):
            yield _FakeConn(cursors)

    db = Database("postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require")
    db._pool = _FakePool()  # type: ignore[assignment]

    # Must NOT raise/crash — records exact missing columns, missing components, and db/schema.sql warnings!
    await db.verify_connection_and_schema()
    assert db.missing_columns == ["events.leaderboard_url", "notifications_log.dedupe_key"]
    assert db.missing_error_log_components == ["gemini"]
    assert len(db.schema_warnings) == 2
    assert all("db/schema.sql" in w for w in db.schema_warnings)
