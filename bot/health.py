"""Lightweight stdlib asyncio HTTP health server for Render/Railway keep-awake & monitoring."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from bot.config import BOT_VERSION
from bot.formatting import ensure_utc
from bot.perf import GLOBAL_LAG_WATCHDOG, GLOBAL_PERF

logger = logging.getLogger(__name__)

APP_VERSION = BOT_VERSION
SERVICE_NAME = "binance-events-bot"
HEALTH_PATHS = frozenset({"/healthz", "/health", "/"})
DEFAULT_HEALTH_CACHE_TTL = 8.0
DB_REFRESH_TIMEOUT_SECONDS = 1.0
HEALTHZ_REQUEST_WAIT_CAP_SECONDS = 0.35
CHECKER_STATE_REFRESH_INTERVAL_SECONDS = 15.0
MAX_REQUEST_BYTES = 4096
MAX_WEBAPP_HEADER_BYTES = 16_384
MAX_CONCURRENT_CONNECTIONS = 32
READ_TIMEOUT_SECONDS = 5.0

TYPED_DB_STATUSES = frozenset({
    "ok",
    "unknown",
    "degraded_timeout",
    "degraded_pool_exhausted",
    "degraded_auth",
    "degraded_missing_table",
    "degraded_network",
    "degraded_error",
})


def _classify_db_exc(exc: BaseException) -> str:
    try:
        from bot.db import classify_db_error

        return classify_db_error(exc)
    except Exception:  # noqa: BLE001
        return "degraded_error"


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_health_port() -> int:
    raw = os.environ.get("PORT", "10000").strip()
    try:
        port = int(raw)
        if 0 <= port <= 65535:
            return port
    except ValueError:
        pass
    return 10000


class HealthState:
    """In-memory single-flight cached health snapshot (<500ms /healthz always)."""

    def __init__(
        self,
        *,
        db: Any | None = None,
        cache_ttl_seconds: float = DEFAULT_HEALTH_CACHE_TTL,
        version: str = APP_VERSION,
        active_checkers: set[str] | frozenset[str] | None = None,
    ) -> None:
        self.db = db
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self.version = version
        self._active_checkers: frozenset[str] | None = (
            frozenset(active_checkers) if active_checkers is not None else None
        )
        self._started_monotonic = time.monotonic()
        self.bot_polling: bool = False
        self._polling_probe: Any | None = None
        self._db_status: str = "unknown"  # ok | unknown | degraded_*
        self._last_probe_error: str | None = None
        self._last_ok_monotonic: float = 0.0
        self._checkers: dict[str, dict[str, str | None]] = {}
        self._gemini: Any | None = None
        self._advisor: Any | None = None
        self._last_refresh_monotonic: float = 0.0
        self._last_checkers_monotonic: float = 0.0
        self._refresh_lock = asyncio.Lock()
        self._probe_task: asyncio.Task[None] | None = None

    def set_bot_polling(self, running: bool) -> None:
        self.bot_polling = bool(running)

    def set_polling_probe(self, probe: Any | None) -> None:
        """Optional callable returning live polling liveness boolean (e.g. app.updater.running)."""
        self._polling_probe = probe

    def set_active_checkers(self, names: set[str] | frozenset[str] | None) -> None:
        self._active_checkers = frozenset(names) if names is not None else None

    def set_db(self, db: Any | None) -> None:
        self.db = db

    def set_advisor(self, advisor: Any | None) -> None:
        self._advisor = advisor

    def set_gemini(self, gemini: Any | None) -> None:
        self._gemini = gemini

    def set_database_status(self, status: str, *, error_detail: str | None = None) -> None:
        norm = "degraded_error" if status == "error" else str(status or "unknown")
        if norm not in TYPED_DB_STATUSES:
            norm = "degraded_error" if norm.startswith("degraded") else "unknown"
        self._db_status = norm
        if norm == "ok":
            self._last_ok_monotonic = time.monotonic()
            self._last_probe_error = None
        elif error_detail is not None:
            self._last_probe_error = str(error_detail)[:160]

    async def _execute_single_probe(self) -> None:
        async with self._refresh_lock:
            if self.db is None:
                return
            try:
                if hasattr(self.db, "health_ping"):
                    status, err_detail = await asyncio.wait_for(
                        self.db.health_ping(timeout_seconds=DB_REFRESH_TIMEOUT_SECONDS),
                        timeout=DB_REFRESH_TIMEOUT_SECONDS + 0.25,
                    )
                    self.set_database_status(status, error_detail=err_detail)
                    now_m = time.monotonic()
                    if status == "ok" and (
                        self._last_checkers_monotonic <= 0
                        or (now_m - self._last_checkers_monotonic) >= max(self.cache_ttl_seconds, CHECKER_STATE_REFRESH_INTERVAL_SECONDS)
                    ):
                        try:
                            rows = await asyncio.wait_for(
                                self.db.list_checker_states(),
                                timeout=DB_REFRESH_TIMEOUT_SECONDS,
                            )
                            self._update_checkers_from_rows(rows)
                            self._last_checkers_monotonic = time.monotonic()
                        except Exception as chk_exc:  # noqa: BLE001
                            logger.debug("Health checker_state refresh note: %s", type(chk_exc).__name__)
                else:
                    rows = await asyncio.wait_for(
                        self.db.list_checker_states(),
                        timeout=DB_REFRESH_TIMEOUT_SECONDS,
                    )
                    self.set_database_status("ok")
                    self._update_checkers_from_rows(rows)
                    self._last_checkers_monotonic = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                typed = _classify_db_exc(exc)
                self.set_database_status(typed, error_detail=f"{type(exc).__name__}: {str(exc)[:100]}")
                logger.warning("Health state DB probe degraded (%s): %s", typed, type(exc).__name__)
            finally:
                self._last_refresh_monotonic = time.monotonic()

    def _update_checkers_from_rows(self, rows: list[dict[str, Any]]) -> None:
        parsed: dict[str, dict[str, str | None]] = {}
        for row in rows:
            name = str(row.get("checker_name") or "").strip()
            if not name:
                continue
            if self._active_checkers is not None and name not in self._active_checkers:
                continue
            has_err = bool(row.get("last_error"))
            last_run = row.get("last_run_at")
            last_ok = row.get("last_success_at")
            parsed[name] = {
                "last_success_utc": _iso_utc(last_ok),
                "last_error_utc": _iso_utc(last_run) if has_err else None,
            }
        self._checkers = parsed

    async def refresh_if_stale(
        self,
        *,
        force: bool = False,
        max_wait_seconds: float | None = None,
    ) -> None:
        """Single-flight cached cheap DB probe (never blocks callers past max_wait_seconds)."""
        now = time.monotonic()
        if not force and self._last_refresh_monotonic > 0:
            if (now - self._last_refresh_monotonic) < self.cache_ttl_seconds:
                return
        if self.db is None:
            return

        task = self._probe_task
        if task is None or task.done():
            task = asyncio.create_task(self._execute_single_probe(), name="bme-health-probe")
            self._probe_task = task

        wait_cap = max_wait_seconds if max_wait_seconds is not None else (DB_REFRESH_TIMEOUT_SECONDS + 0.5)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max(0.05, float(wait_cap)))
        except asyncio.TimeoutError:
            # Never stall /healthz beyond wait_cap — return last-known cached state immediately.
            return
        except Exception:  # noqa: BLE001
            return

    def build_payload(self) -> dict[str, Any]:
        """Build public secret-free JSON health payload."""
        now_m = time.monotonic()
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        uptime = int(max(0, now_m - self._started_monotonic))

        live_polling = self.bot_polling
        if self._polling_probe is not None:
            try:
                live_polling = bool(self._polling_probe())
            except Exception:  # noqa: BLE001
                live_polling = self.bot_polling

        any_checker_error = any(
            info.get("last_error_utc") is not None
            for name, info in self._checkers.items()
            if self._active_checkers is None or name in self._active_checkers
        )
        db_degraded = self._db_status != "ok" and self._db_status != "unknown"
        is_degraded = (
            (not live_polling)
            or db_degraded
            or any_checker_error
        )

        gemini_payload: dict[str, Any] = {
            "configured": False,
            "model": None,
            "last_success_utc": None,
            "last_error_utc": None,
        }
        if self._gemini is not None and hasattr(self._gemini, "status_summary"):
            g_sum = self._gemini.status_summary()
            gemini_payload = {
                "configured": bool(g_sum.get("configured")),
                "keys_configured": int(g_sum.get("keys_configured", 0)),
                "model": g_sum.get("model"),
                "last_success_utc": _iso_utc(g_sum.get("last_success_at")),
                "last_error_utc": _iso_utc(g_sum.get("last_error_at")),
            }

        pool_info: dict[str, Any] = {}
        if self.db is not None and hasattr(self.db, "pool_metrics"):
            try:
                pool_info = self.db.pool_metrics()
            except Exception:  # noqa: BLE001
                pool_info = {}

        probe_age = round(now_m - self._last_refresh_monotonic, 1) if self._last_refresh_monotonic > 0 else None
        last_ok_age = round(now_m - self._last_ok_monotonic, 1) if self._last_ok_monotonic > 0 else None
        lag_snap = GLOBAL_LAG_WATCHDOG.snapshot()

        adv_payload: dict[str, Any] = {
            "advisor_gemini_keys_configured": int(gemini_payload.get("keys_configured", 0)) if isinstance(gemini_payload, dict) else 0,
            "advisor_rotations_today": 0,
            "advisor_last_success_at": None,
        }
        if self._advisor is not None and hasattr(self._advisor, "health_snapshot"):
            try:
                adv_payload = self._advisor.health_snapshot()
                if not adv_payload.get("advisor_gemini_keys_configured") and gemini_payload.get("keys_configured"):
                    adv_payload["advisor_gemini_keys_configured"] = int(gemini_payload["keys_configured"])
            except Exception:  # noqa: BLE001
                pass

        missing_tables = list(getattr(self.db, "missing_tables", []) or []) if self.db is not None else []
        missing_cols = list(getattr(self.db, "missing_columns", []) or []) if self.db is not None else []

        return {
            "status": "degraded" if is_degraded else "ok",
            "service": SERVICE_NAME,
            "uptime_seconds": uptime,
            "time_utc": now_utc,
            "bot_polling": live_polling,
            "database": self._db_status,
            "database_detail": {
                "status": self._db_status,
                "probe_age_seconds": probe_age,
                "last_ok_age_seconds": last_ok_age,
                "last_probe_error": self._last_probe_error,
                "missing_tables": missing_tables,
                "missing_columns": missing_cols,
                **pool_info,
            },
            "checkers": dict(self._checkers),
            "source_coverage": {
                "spot_tournament": "announcements (CMS) + leaderboard (growth-paas)",
                "alpha_events": "announcements (CMS) — legacy alpha-trade/airdrop/list retired (HTTP 404)",
                "defi_events": "announcements (CMS) + curated fallback + onchain RPC — legacy wallet-direct/earn retired (HTTP 404)",
                "booster_and_pretge": "booster (Web3 Booster API) + announcements (CMS)",
            },
            "gemini": gemini_payload,
            **adv_payload,
            "loop_lag_p95_ms": lag_snap.get("p95_lag_ms", 0.0),
            "version": self.version,
        }


class HealthServer:
    """Tiny asyncio HTTP server serving GET/HEAD on /healthz, /health, / only."""

    def __init__(
        self,
        state: HealthState,
        *,
        host: str = "0.0.0.0",
        port: int | None = None,
        webapp_router: Any | None = None,
    ) -> None:
        self.state = state
        self.host = host
        self.port = get_health_port() if port is None else int(port)
        self.webapp_router = webapp_router
        self._server: asyncio.AbstractServer | None = None
        self.bound_port: int | None = None
        self._conn_sem = asyncio.Semaphore(MAX_CONCURRENT_CONNECTIONS)
        self._probe_loop_task: asyncio.Task[None] | None = None
        self._stop_probe_event: asyncio.Event | None = None

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def _background_probe_loop(self) -> None:
        stop_ev = self._stop_probe_event
        while stop_ev is not None and not stop_ev.is_set():
            interval = max(5.0, min(15.0, float(getattr(self.state, "cache_ttl_seconds", DEFAULT_HEALTH_CACHE_TTL) or DEFAULT_HEALTH_CACHE_TTL)))
            try:
                await asyncio.wait_for(stop_ev.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            if self.state.db is not None:
                try:
                    await self.state.refresh_if_stale()
                except Exception:  # noqa: BLE001
                    pass

    async def start(self) -> int:
        """Bind and start serving; returns the actual bound port."""
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self.host,
            port=self.port,
            limit=MAX_WEBAPP_HEADER_BYTES,
        )
        sockets = self._server.sockets or []
        self.bound_port = sockets[0].getsockname()[1] if sockets else self.port
        self._stop_probe_event = asyncio.Event()
        self._probe_loop_task = asyncio.create_task(
            self._background_probe_loop(),
            name="bme-health-bg-loop",
        )
        logger.info(
            "Health HTTP server listening on %s:%d (paths: /healthz, /health, /)",
            self.host,
            self.bound_port,
        )
        return self.bound_port

    async def stop(self) -> None:
        if self._stop_probe_event is not None:
            self._stop_probe_event.set()
        if self._probe_loop_task is not None:
            self._probe_loop_task.cancel()
            try:
                await self._probe_loop_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._probe_loop_task = None
        if getattr(self.state, "_probe_task", None) is not None and not self.state._probe_task.done():
            self.state._probe_task.cancel()
            try:
                await self.state._probe_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            self._server = None
            logger.info("Health HTTP server stopped cleanly")

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            async with self._conn_sem:
                try:
                    raw = await asyncio.wait_for(
                        reader.readuntil(b"\r\n\r\n"),
                        timeout=READ_TIMEOUT_SECONDS,
                    )
                    header_cap = (
                        MAX_WEBAPP_HEADER_BYTES
                        if self.webapp_router is not None
                        else MAX_REQUEST_BYTES
                    )
                    if len(raw) > header_cap:
                        await self._write_response(
                            writer, 413, "Payload Too Large", b'{"error":"payload_too_large"}', head=False
                        )
                        return
                except asyncio.LimitOverrunError:
                    await self._write_response(
                        writer, 431, "Request Header Fields Too Large", b'{"error":"headers_too_large"}', head=False
                    )
                    return
                except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                    return

                first_line = raw.split(b"\r\n", 1)[0].decode("ascii", errors="replace").strip()
                parts = first_line.split(" ")
                if len(parts) < 2:
                    await self._write_response(
                        writer, 400, "Bad Request", b'{"error":"bad_request"}', head=False
                    )
                    return

                method = parts[0].upper()
                target = parts[1]
                if "?" in target:
                    path, query = target.split("?", 1)
                else:
                    path, query = target, ""

                # Route /webapp, /api/me, and /api/webapp/* to pluggable WebAppRouter when attached
                if self.webapp_router is not None and (
                    path == "/webapp"
                    or path.startswith("/webapp/")
                    or path == "/api/me"
                    or path.startswith("/api/webapp")
                ):
                    req_headers: dict[str, str] = {}
                    for hline in raw.split(b"\r\n")[1:]:
                        if not hline or b":" not in hline:
                            continue
                        hk, hv = hline.split(b":", 1)
                        req_headers[hk.decode("latin-1", errors="ignore").strip().lower()] = (
                            hv.decode("latin-1", errors="ignore").strip()
                        )
                    content_length = 0
                    if "content-length" in req_headers:
                        try:
                            content_length = max(0, int(req_headers["content-length"]))
                        except ValueError:
                            await self._write_response(
                                writer, 400, "Bad Request", b'{"error":"invalid_content_length"}', head=False
                            )
                            return
                    if content_length > 32_768:
                        await self._write_response(
                            writer, 413, "Payload Too Large", b'{"error":"payload_too_large"}', head=False
                        )
                        return
                    body_bytes = b""
                    if content_length > 0:
                        try:
                            body_bytes = await asyncio.wait_for(
                                reader.readexactly(content_length),
                                timeout=READ_TIMEOUT_SECONDS,
                            )
                        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                            await self._write_response(
                                writer, 400, "Bad Request", b'{"error":"incomplete_body"}', head=False
                            )
                            return
                    st_code, st_reason, ctype, resp_body, x_hdrs = await self.webapp_router.handle(
                        method, path, query, req_headers, body_bytes
                    )
                    await self._write_response(
                        writer,
                        st_code,
                        st_reason,
                        resp_body,
                        head=(method == "HEAD"),
                        content_type=ctype,
                        extra_headers=x_hdrs,
                    )
                    return

                if path not in HEALTH_PATHS:
                    await self._write_response(
                        writer,
                        404,
                        "Not Found",
                        b'{"error":"not_found"}',
                        head=(method == "HEAD"),
                    )
                    return

                if method not in ("GET", "HEAD"):
                    await self._write_response(
                        writer,
                        405,
                        "Method Not Allowed",
                        b'{"error":"method_not_allowed"}',
                        head=False,
                        extra_headers={"Allow": "GET, HEAD"},
                    )
                    return

                await self.state.refresh_if_stale(max_wait_seconds=HEALTHZ_REQUEST_WAIT_CAP_SECONDS)
                body = json.dumps(self.state.build_payload(), separators=(",", ":")).encode("utf-8")
                await self._write_response(
                    writer, 200, "OK", body, head=(method == "HEAD")
                )
        except ConnectionError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("Health request error: %s", type(exc).__name__)
            try:
                await self._write_response(
                    writer, 500, "Internal Server Error", b'{"error":"internal_error"}', head=False
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            await self._close_writer(writer)

    async def _write_response(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        body: bytes,
        *,
        head: bool,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        has_cc = bool(extra_headers and any(k.lower() == "cache-control" for k in extra_headers))
        headers = [f"HTTP/1.1 {status_code} {reason}"]
        if status_code != 304:
            headers.append(f"Content-Type: {content_type}")
            headers.append(f"Content-Length: {len(body)}")
        headers.append("Connection: close")
        if not has_cc:
            headers.append("Cache-Control: no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                headers.append(f"{k}: {v}")
        header_blob = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        writer.write(header_blob)
        if not head and status_code != 304 and body:
            writer.write(body)
        await writer.drain()

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
