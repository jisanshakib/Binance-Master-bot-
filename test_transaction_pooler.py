"""Tests proving full Supabase Transaction Pooler compatibility, validation, and transactional safety."""

from __future__ import annotations

import pathlib
import re
from contextlib import asynccontextmanager
from typing import Any

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from bot.config import Settings
from bot.db import REQUIRED_TABLES, Database
from bot.health import HealthState

BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
OWNER_ID = 100001
SECRET_PW = "TopSecretSupaPw98765"


def test_transaction_pooler_session_pooler_and_direct_urls_accepted() -> None:
    tx = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=(
            f"postgresql://postgres.projref123:{SECRET_PW}"
            "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
        ),
    )
    assert tx.db_connection_mode == "transaction_pooler"
    assert SECRET_PW not in tx.safe_db_target()
    assert "6543" in tx.safe_db_target()

    sess = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=(
            f"postgresql://postgres.projref123:{SECRET_PW}"
            "@aws-1-us-east-1.pooler.supabase.com:5432/postgres?sslmode=require"
        ),
    )
    assert sess.db_connection_mode == "session_pooler"

    direct = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=(
            f"postgres://postgres:{SECRET_PW}"
            "@db.projref123.supabase.co:5432/postgres?sslmode=require"
        ),
    )
    assert direct.db_connection_mode == "direct"


@pytest.mark.parametrize(
    "bad_url,expected_fragment",
    [
        # Missing sslmode=require
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres",
            "sslmode=require",
        ),
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=prefer",
            "sslmode=require",
        ),
        # Wrong username form on pooler (missing .<project-ref>)
        (
            f"postgresql://postgres:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres.<project-ref>",
        ),
        (
            f"postgresql://admin.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres.<project-ref>",
        ),
        # Wrong username form on direct host
        (
            f"postgresql://postgres.projref:{SECRET_PW}@db.projref.supabase.co:5432/postgres?sslmode=require",
            "postgres",
        ),
        # Wrong ports
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:5433/postgres?sslmode=require",
            "6543",
        ),
        (
            f"postgresql://postgres:{SECRET_PW}@db.projref.supabase.co:6543/postgres?sslmode=require",
            "5432",
        ),
        # Non-Supabase hosts
        (
            f"postgresql://postgres.projref:{SECRET_PW}@localhost:6543/postgres?sslmode=require",
            "supported Supabase host",
        ),
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com.evil.org:6543/postgres?sslmode=require",
            "supported Supabase host",
        ),
        # Wrong scheme
        (
            f"mysql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres://",
        ),
    ],
)
def test_invalid_database_urls_rejected_without_leaking_password(
    bad_url: str, expected_fragment: str
) -> None:
    with pytest.raises(ValueError) as exc_info:
        Settings(
            bot_token=BOT_TOKEN,
            owner_telegram_id=OWNER_ID,
            database_url=bad_url,
        )
    msg = str(exc_info.value)
    assert expected_fragment.lower() in msg.lower()
    assert SECRET_PW not in msg
    assert bad_url not in msg


def test_psycopg_pool_kwargs_disable_prepared_statements_and_enable_checkout_check() -> None:
    db = Database(
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
        min_size=1,
        max_size=5,
        statement_timeout_ms=30_000,
    )
    conn_kwargs = db.build_connection_kwargs()
    assert conn_kwargs["prepare_threshold"] is None
    assert conn_kwargs["row_factory"] is dict_row
    assert "options" not in conn_kwargs  # No session-level startup -c options!

    pool_kwargs = db.build_pool_kwargs()
    assert pool_kwargs["min_size"] == 1
    assert pool_kwargs["max_size"] == 5
    assert pool_kwargs["kwargs"]["prepare_threshold"] is None
    assert pool_kwargs["check"] is AsyncConnectionPool.check_connection
    assert pool_kwargs["open"] is False


@pytest.mark.asyncio
async def test_unreachable_db_open_raises_secret_free_error_and_health_reports_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail_open(self: Any, wait: bool = True, timeout: float = 30.0) -> None:
        raise OSError("Network is unreachable")

    async def _noop_close(self: Any) -> None:
        return None

    monkeypatch.setattr(AsyncConnectionPool, "open", _fail_open)
    monkeypatch.setattr(AsyncConnectionPool, "close", _noop_close)

    url = (
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    db = Database(url)
    hs = HealthState()
    with pytest.raises(RuntimeError) as exc_info:
        try:
            await db.open()
        except Exception:
            hs.set_database_status("error")
            raise
    err_msg = str(exc_info.value)
    assert "aws-0-ap-southeast-1.pooler.supabase.com:6543" in err_msg
    assert SECRET_PW not in err_msg
    assert url not in err_msg
    payload = hs.build_payload()
    assert payload["status"] == "degraded"
    assert payload["database"] == "error"


class _SpyCursor:
    def __init__(self, row: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        self._row = row
        self._rows = rows if rows is not None else ([] if row is None else [row])
        self.rowcount = 1

    async def fetchone(self) -> dict[str, Any] | None:
        return self._row

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _SpyConn:
    def __init__(self, log: list[str], responses: list[_SpyCursor]) -> None:
        self._log = log
        self._responses = list(responses)
        self.in_tx = False

    @asynccontextmanager
    async def transaction(self) -> Any:
        self._log.append("BEGIN")
        self.in_tx = True
        try:
            yield
        finally:
            self.in_tx = False
            self._log.append("COMMIT")

    async def execute(self, sql: str, params: Any = None) -> _SpyCursor:
        assert self.in_tx, f"SQL executed outside transaction: {sql[:80]}"
        self._log.append(sql.strip().splitlines()[0])
        if self._responses:
            return self._responses.pop(0)
        return _SpyCursor({"ok": 1})


class _SpyPool:
    def __init__(self, responses: list[_SpyCursor]) -> None:
        self.checkouts = 0
        self.log: list[str] = []
        self._responses = responses

    @asynccontextmanager
    async def connection(self) -> Any:
        self.checkouts += 1
        yield _SpyConn(self.log, self._responses)


@pytest.mark.asyncio
async def test_multi_statement_methods_use_single_checkout_and_single_transaction() -> None:
    """Every multi-statement DB unit must execute on ONE pool checkout inside ONE transaction."""
    url = (
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    db = Database(url)

    # 1. add_admin: owner check + INSERT in 1 checkout, 1 tx
    pool = _SpyPool(
        [
            _SpyCursor(),  # SET LOCAL statement_timeout
            _SpyCursor({"role": "owner"}),
            _SpyCursor({"user_id": 222, "role": "admin"}),
        ]
    )
    db._pool = pool  # type: ignore[assignment]
    res = await db.add_admin(OWNER_ID, 222, "@helper")
    assert res["user_id"] == 222
    assert pool.checkouts == 1
    assert pool.log.count("BEGIN") == 1 and pool.log.count("COMMIT") == 1
    assert any("SET LOCAL statement_timeout = 30000" in s for s in pool.log)

    # 2. remove_admin: owner check + target check + DELETE in 1 checkout, 1 tx
    pool2 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor({"role": "owner"}),
            _SpyCursor({"role": "admin"}),
            _SpyCursor(),
        ]
    )
    db._pool = pool2  # type: ignore[assignment]
    assert await db.remove_admin(OWNER_ID, 222) is True
    assert pool2.checkouts == 1
    assert pool2.log.count("BEGIN") == 1

    # 3. get_event_with_detail: single-JOIN event + detail in 1 checkout, 1 tx, 1 query
    pool3 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor(
                {
                    "id": "00000000-0000-0000-0000-000000000001",
                    "d_language": "en",
                    "d_title": "Test Event",
                    "d_short_title": "Test",
                    "d_how_to_join": "Join",
                    "d_reward_text": "100 BNB",
                    "d_rank_table_json": [],
                    "d_extra_json": {},
                }
            ),
        ]
    )
    db._pool = pool3  # type: ignore[assignment]
    ev, det = await db.get_event_with_detail("00000000-0000-0000-0000-000000000001", "en")
    assert ev["id"] == det["event_id"]
    assert det["language"] == "en"
    assert pool3.checkouts == 1

    # 4. get_error_logs_summary: error_logs aggregate + checker_state in 1 checkout, 1 tx
    pool4 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor({"critical_24h": 0, "error_24h": 1, "warning_24h": 0, "info_24h": 0, "last_critical_at": None, "total_rows": 1}),
            _SpyCursor(rows=[{"checker_name": "announcements"}]),
        ]
    )
    db._pool = pool4  # type: ignore[assignment]
    summary = await db.get_error_logs_summary()
    assert summary["total_rows"] == 1 and len(summary["checkers"]) == 1
    assert pool4.checkouts == 1

    # 5. clear_error_logs: owner check + DELETE in 1 checkout, 1 tx
    pool5 = _SpyPool([_SpyCursor(), _SpyCursor({"role": "owner"}), _SpyCursor()])
    db._pool = pool5  # type: ignore[assignment]
    assert await db.clear_error_logs(OWNER_ID) == 1
    assert pool5.checkouts == 1

    # 6. verify_connection_and_schema: SELECT 1 + all required tables in 1 checkout, 1 tx
    pool6 = _SpyPool(
        [_SpyCursor(), _SpyCursor({"ok": 1})]
        + [_SpyCursor({"reg": t}) for t in REQUIRED_TABLES]
    )
    db._pool = pool6  # type: ignore[assignment]
    await db.verify_connection_and_schema()
    assert pool6.checkouts == 1


def test_no_session_level_sql_or_forbidden_pooler_features_in_bot_codebase() -> None:
    """Static AST audit: zero LISTEN/NOTIFY, cross-tx advisory locks, temp tables, or non-LOCAL SET in bot/."""
    import ast

    bot_dir = pathlib.Path(__file__).resolve().parent.parent / "bot"
    forbidden_sql_patterns = [
        re.compile(r"(?:^|[;\n\r])\s*LISTEN\s+[a-zA-Z_]", re.IGNORECASE),
        re.compile(r"(?:^|[;\n\r])\s*NOTIFY\s+[a-zA-Z_]", re.IGNORECASE),
        re.compile(r"pg_advisory_", re.IGNORECASE),
        re.compile(r"\bCREATE\s+(?:TEMP|TEMPORARY)\s+TABLE\b", re.IGNORECASE),
        re.compile(r"-c\s+statement_timeout", re.IGNORECASE),
        re.compile(r"\bSET\s+(?:SESSION\s+)?statement_timeout\b", re.IGNORECASE),
        re.compile(r"\bSET\s+TIME\s+ZONE\b", re.IGNORECASE),
    ]

    violations: list[str] = []
    for py_file in sorted(bot_dir.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        # Collect docstring node ids so we don't flag explanatory docstrings
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_nodes
            ):
                for pat in forbidden_sql_patterns:
                    if pat.search(node.value):
                        violations.append(
                            f"{py_file.name}:{node.lineno}: matched {pat.pattern!r}"
                        )
    assert violations == [], f"Found session-level SQL incompatible with transaction pooling: {violations}"

    # Verify db.py only checks out pool.connection() inside _tx()
    db_src = (bot_dir / "db.py").read_text(encoding="utf-8")
    assert db_src.count("self.pool.connection()") == 1
    assert "prepare_threshold" in db_src
    assert "SET LOCAL statement_timeout" in db_src
