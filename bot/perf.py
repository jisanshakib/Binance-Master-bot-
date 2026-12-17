"""Zero-dependency monotonic performance instrumentation for BME v2.1.2.

Captures per-tap and per-job timing breakdowns safely (never logs secrets,
never leaks metrics to users, never raises inside a handler on telemetry errors).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import heapq
import logging
import math
import os
import sys
import threading
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

logger = logging.getLogger("bot.perf")

SLOW_TAP_THRESHOLD_MS = 800.0
FAST_TAP_LOG_SAMPLE_EVERY = 25
LOOP_LAG_INTERVAL_SECONDS = 0.25
LOOP_LAG_WARN_MS = 50.0
LOOP_LAG_ERROR_MS = 200.0
LAG_CAPTURE_COOLDOWN_SECONDS = 5.0
PRESSURE_LOOP_LAG_MS = 100.0
PRIORITY_P1 = 1
PRIORITY_P2 = 2
PRIORITY_P3 = 3
PRIORITY_P4 = 4


def get_process_rss_mb() -> float:
    """Return current process resident set size (MB) with zero external dependencies."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=False)
            k32.GetCurrentProcess.argtypes = []
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=False)
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            handle = k32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 1)
            return 0.0
        proc_status = "/proc/self/status"
        if os.path.exists(proc_status):
            with open(proc_status, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return round(float(parts[1]) / 1024.0, 1)
        import resource

        ru_max = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        # Linux reports KB, macOS reports bytes
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        return round(ru_max / divisor, 1)
    except Exception:  # noqa: BLE001
        return 0.0


class EventLoopLagWatchdog:
    """Lightweight periodic timer measuring asyncio event-loop scheduling lag."""

    def __init__(
        self,
        *,
        interval_seconds: float = LOOP_LAG_INTERVAL_SECONDS,
        warn_ms: float = LOOP_LAG_WARN_MS,
        error_ms: float = LOOP_LAG_ERROR_MS,
    ) -> None:
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.warn_ms = float(warn_ms)
        self.error_ms = float(error_ms)
        self._samples_ms: deque[float] = deque(maxlen=240)
        self.last_lag_ms: float = 0.0
        self.max_lag_ms: float = 0.0
        self.warn_count: int = 0
        self.error_count: int = 0
        self._running: bool = False
        self._handle: asyncio.TimerHandle | None = None
        self._expected_mono: float = 0.0
        self._last_capture_mono: float = 0.0
        self._capture_counts: OrderedDict[str, int] = OrderedDict()

    def _capture_blocker_context(self, lag_ms: float) -> None:
        """Sample runnable/task counts and top frame once every >=5s on >=200ms loop lag."""
        now_m = time.monotonic()
        if (now_m - self._last_capture_mono) < LAG_CAPTURE_COOLDOWN_SECONDS:
            return
        self._last_capture_mono = now_m
        try:
            all_tasks = asyncio.all_tasks()
            total_tasks = len(all_tasks)
        except RuntimeError:
            all_tasks = set()
            total_tasks = 0

        top_frame = "unknown"
        task_name = "none"
        coro_qual = "none"
        runnable_est = 0
        main_tid = threading.main_thread().ident
        for t in all_tasks:
            try:
                if not t.done():
                    coro = t.get_coro()
                    frame = getattr(coro, "cr_frame", None) or getattr(coro, "ag_frame", None)
                    if frame is not None:
                        runnable_est += 1
                    # Pick first non-watchdog background task or current task
                    tname = t.get_name() or ""
                    if task_name == "none" and not tname.startswith("bme-health"):
                        task_name = tname
                        coro_qual = getattr(coro, "__qualname__", type(coro).__name__)
                        if frame is not None:
                            top_frame = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}"
            except Exception:  # noqa: BLE001
                pass

        # Also inspect worker executor threads (e.g., RegistrySnapshot GIL holder) — no locals!
        worker_frame = ""
        try:
            frames = sys._current_frames()
            for tid, fr in frames.items():
                if tid != main_tid and fr is not None:
                    worker_frame = f"{os.path.basename(fr.f_code.co_filename)}:{fr.f_lineno}:{fr.f_code.co_name}"
                    break
        except Exception:  # noqa: BLE001
            pass

        agg_key = f"{coro_qual}@{top_frame}" if not worker_frame else f"{coro_qual}@{top_frame}|thr:{worker_frame}"
        self._capture_counts[agg_key] = self._capture_counts.get(agg_key, 0) + 1
        self._capture_counts.move_to_end(agg_key)
        while len(self._capture_counts) > 64:
            self._capture_counts.popitem(last=False)

        logger.warning(
            "event_loop_lag_capture lag_ms=%.1f task=%s coro=%s frame=%s worker_frame=%s total_tasks=%d active_coros=%d seen=%d",
            lag_ms,
            task_name,
            coro_qual,
            top_frame,
            worker_frame or "-",
            total_tasks,
            runnable_est,
            self._capture_counts[agg_key],
        )

    def record_sample(self, lag_ms: float) -> None:
        val = max(0.0, float(lag_ms))
        self.last_lag_ms = val
        if val > self.max_lag_ms:
            self.max_lag_ms = val
        self._samples_ms.append(val)
        if val >= self.error_ms:
            self.error_count += 1
            logger.error("event_loop_lag lag_ms=%.1f max_ms=%.1f", val, self.max_lag_ms)
            self._capture_blocker_context(val)
        elif val >= self.warn_ms:
            self.warn_count += 1
            logger.warning("event_loop_lag lag_ms=%.1f max_ms=%.1f", val, self.max_lag_ms)

    def _tick(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self._running or loop.is_closed():
            return
        now_m = loop.time()
        lag_ms = max(0.0, (now_m - self._expected_mono) * 1000.0)
        self.record_sample(lag_ms)
        self._expected_mono = now_m + self.interval_seconds
        try:
            self._handle = loop.call_later(self.interval_seconds, self._tick, loop)
        except RuntimeError:
            self._running = False

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self._running:
            return
        eff_loop = loop or asyncio.get_running_loop()
        self._running = True
        self._expected_mono = eff_loop.time() + self.interval_seconds
        self._handle = eff_loop.call_later(self.interval_seconds, self._tick, eff_loop)

    def stop(self) -> None:
        self._running = False
        if self._handle is not None:
            try:
                self._handle.cancel()
            except Exception:  # noqa: BLE001
                pass
            self._handle = None

    def snapshot(self) -> dict[str, Any]:
        vals = sorted(self._samples_ms)
        p50 = vals[len(vals) // 2] if vals else 0.0
        p95 = vals[min(len(vals) - 1, max(0, int(math.ceil(0.95 * len(vals))) - 1))] if vals else 0.0
        recent_vals = list(self._samples_ms)[-20:]
        short_p95 = sorted(recent_vals)[min(len(recent_vals) - 1, max(0, int(math.ceil(0.95 * len(recent_vals))) - 1))] if recent_vals else 0.0
        return {
            "last_lag_ms": round(self.last_lag_ms, 1),
            "p50_lag_ms": round(p50, 1),
            "p95_lag_ms": round(p95, 1),
            "short_p95_lag_ms": round(short_p95, 1),
            "max_lag_ms": round(self.max_lag_ms, 1),
            "loop_lag_max_ms": round(self.max_lag_ms, 1),
            "stall_count_gt_200ms": int(self.error_count),
            "warn_count": self.warn_count,
            "error_count": self.error_count,
            "samples": len(vals),
            "capture_top": dict(list(self._capture_counts.items())[-5:]),
            "running": self._running,
        }

    def stats(self) -> dict[str, Any]:
        """Backward/heartbeat alias returning current loop lag statistics."""
        return self.snapshot()


GLOBAL_LAG_WATCHDOG = EventLoopLagWatchdog()


@dataclass(slots=True)
class TapMetrics:
    feature: str
    lang: str = "en"
    user_hash: str = "-"
    user_id_int: int | None = None
    tap_gen: int = 0
    started_mono: float = field(default_factory=time.monotonic)
    cache_outcome: str = "none"  # memory_hit | db_hit | stale_hit | cold_miss | skipped | none
    cache_age_s: int | None = None
    upstream_calls: int = 0
    upstream_sources: list[str] = field(default_factory=list)
    db_queries: int = 0
    pool_wait_ms: float = 0.0
    db_ms: float = 0.0
    parse_ms: float = 0.0
    render_ms: float = 0.0
    send_queue_wait_ms: float = 0.0
    send_rtt_ms: float = 0.0
    send_retry_ms: float = 0.0
    send_attempts: int = 0
    send_ms: float = 0.0
    delete_ms: float = 0.0
    lock_wait_ms: float = 0.0
    lock_name: str = ""
    loop_lag_ms: float = 0.0
    queue_wait_ms: float = 0.0
    singleflight_ms: float = 0.0
    resolve_ms: float = 0.0
    stale_check_ms: float = 0.0
    rate_limit_ms: float = 0.0
    upstream_ms: float = 0.0
    prep_ms: float = 0.0
    outcome: str = "ok"
    _stage_marks: dict[str, float] = field(default_factory=dict)

    def total_ms(self) -> float:
        return max(0.0, (time.monotonic() - self.started_mono) * 1000.0)


@dataclass(slots=True)
class JobStats:
    job_id: str
    job_name: str
    last_started_mono: float | None = None
    last_finished_mono: float | None = None
    last_duration_ms: float = 0.0
    last_items: int = 0
    last_upstream_calls: int = 0
    last_db_queries: int = 0
    last_deliveries: int = 0
    last_outcome: str = "never"
    overlap_skips: int = 0
    running: bool = False
    current_stage: str = "idle"
    last_wait_reason: str = ""
    last_gate_wait_ms: float = 0.0
    stage_timings: dict[str, float] = field(default_factory=dict)


_CURRENT_TAP: contextvars.ContextVar[TapMetrics | None] = contextvars.ContextVar("bme_tap_metrics", default=None)
_CURRENT_JOB_COUNTERS: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar("bme_job_counters", default=None)


def hash_user_id(user_id: int | None) -> str:
    if user_id is None:
        return "-"
    return hashlib.sha256(f"bme:{int(user_id)}".encode("utf-8")).hexdigest()[:8]


def get_current_tap() -> TapMetrics | None:
    return _CURRENT_TAP.get()


def bind_job_counters() -> tuple[contextvars.Token[dict[str, int] | None], dict[str, int]]:
    jc: dict[str, int] = {"items": 0, "db_queries": 0, "upstream_calls": 0, "deliveries": 0}
    tok = _CURRENT_JOB_COUNTERS.set(jc)
    return tok, jc


def reset_job_counters(tok: contextvars.Token[dict[str, int] | None] | None) -> None:
    if tok is not None:
        try:
            _CURRENT_JOB_COUNTERS.reset(tok)
        except ValueError:
            pass


def record_job_items(count: int = 1) -> None:
    jc = _CURRENT_JOB_COUNTERS.get()
    if jc is not None:
        jc["items"] = jc.get("items", 0) + int(count)


def record_job_deliveries(count: int = 1) -> None:
    jc = _CURRENT_JOB_COUNTERS.get()
    if jc is not None:
        jc["deliveries"] = jc.get("deliveries", 0) + int(count)


def record_job_upstream_call(source: str, duration_ms: float = 0.0) -> None:
    GLOBAL_PERF.record_upstream(source, duration_ms)


def is_in_background_job() -> bool:
    return _CURRENT_JOB_COUNTERS.get() is not None


class PerfTracker:
    """In-memory bounded telemetry tracker feeding structured logs & Admin Source Health."""

    def __init__(self, max_samples_per_feature: int = 200) -> None:
        self._max_samples = max(20, int(max_samples_per_feature))
        self._samples_by_feature: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=self._max_samples)
        )
        self._last_ms_by_feature: dict[str, float] = {}
        self._hit_counts: dict[str, int] = defaultdict(int)
        self._miss_counts: dict[str, int] = defaultdict(int)
        self._surface_hits: dict[str, int] = defaultdict(int)
        self._surface_misses: dict[str, int] = defaultdict(int)
        self._pool_wait_samples_ms: deque[float] = deque(maxlen=500)
        self._fast_tap_counter: int = 0
        self._upstream_times_by_source: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=500)
        )
        self._jobs: dict[str, JobStats] = {}
        self.recent_tap_records: deque[dict[str, Any]] = deque(maxlen=100)
        self._user_latest_gen: dict[int, int] = {}
        self._started_mono: float = time.monotonic()
        self.active_interactive_taps: int = 0
        self.tg_in_flight: dict[str, int] = {
            "interactive": 0,
            "notification": 0,
            "delete": 0,
            "getUpdates": 0,
        }
        self.price_races_in_flight: int = 0
        self.bg_delete_backlog: int = 0
        self.bg_delete_dropped: int = 0
        self.error_log_queue_depth: int = 0
        self.write_behind_queue_depth: int = 0

    def tg_enter(self, purpose: str) -> None:
        key = purpose if purpose in self.tg_in_flight else "interactive"
        self.tg_in_flight[key] = self.tg_in_flight.get(key, 0) + 1

    def tg_exit(self, purpose: str) -> None:
        key = purpose if purpose in self.tg_in_flight else "interactive"
        self.tg_in_flight[key] = max(0, self.tg_in_flight.get(key, 1) - 1)

    @contextlib.contextmanager
    def measure_tap_span(self, field_name: str):
        """Measure outer handler work into `field_name` while subtracting inner recorded sub-stages."""
        tm = _CURRENT_TAP.get()
        if tm is None:
            yield
            return
        t0 = time.monotonic()
        base_inner = (
            tm.pool_wait_ms
            + tm.db_ms
            + tm.lock_wait_ms
            + tm.singleflight_ms
            + tm.upstream_ms
            + tm.send_ms
            + tm.parse_ms
            + tm.render_ms
        )
        base_other_self = float(getattr(tm, field_name, 0.0) or 0.0)
        try:
            yield
        finally:
            elapsed = max(0.0, (time.monotonic() - t0) * 1000.0)
            after_inner = (
                tm.pool_wait_ms
                + tm.db_ms
                + tm.lock_wait_ms
                + tm.singleflight_ms
                + tm.upstream_ms
                + tm.send_ms
                + tm.parse_ms
                + tm.render_ms
            )
            inner_delta = max(0.0, after_inner - base_inner)
            self_delta = max(0.0, float(getattr(tm, field_name, 0.0) or 0.0) - base_other_self)
            net_ms = max(0.0, elapsed - max(0.0, inner_delta - self_delta))
            setattr(tm, field_name, float(getattr(tm, field_name, 0.0) or 0.0) + net_ms)

    def next_user_gen(self, user_id: int | None) -> int:
        if user_id is None:
            return 0
        uid = int(user_id)
        gen = self._user_latest_gen.get(uid, 0) + 1
        self._user_latest_gen[uid] = gen
        if len(self._user_latest_gen) > 5000:
            # Keep memory bounded while preserving latest generations for active users
            first_key = next(iter(self._user_latest_gen))
            self._user_latest_gen.pop(first_key, None)
        return gen

    def is_tap_superseded(self, tm: TapMetrics | None = None) -> bool:
        cur = tm if tm is not None else _CURRENT_TAP.get()
        if cur is None or cur.user_id_int is None or cur.tap_gen <= 0:
            return False
        return self._user_latest_gen.get(int(cur.user_id_int), 0) > cur.tap_gen

    def start_tap(
        self, feature: str, *, lang: str = "en", user_id: int | None = None
    ) -> tuple[TapMetrics, contextvars.Token[TapMetrics | None]]:
        self.active_interactive_taps += 1
        gen = self.next_user_gen(user_id)
        tm = TapMetrics(
            feature=feature,
            lang=lang,
            user_hash=hash_user_id(user_id),
            user_id_int=int(user_id) if user_id is not None else None,
            tap_gen=gen,
        )
        tok = _CURRENT_TAP.set(tm)
        return tm, tok

    def record_cache(self, layer_outcome: str, *, age_s: int | None = None, namespace: str | None = None) -> None:
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.cache_outcome = layer_outcome
            if age_s is not None:
                tm.cache_age_s = max(0, int(age_s))
        if layer_outcome in ("memory_hit", "db_hit", "stale_hit", "file_id_hit"):
            self._hit_counts[layer_outcome] += 1
            if namespace:
                self._hit_counts[f"ns:{namespace}"] += 1
        elif layer_outcome == "cold_miss":
            self._miss_counts["cold_miss"] += 1
            if namespace:
                self._miss_counts[f"ns:{namespace}"] += 1

    def record_surface_cache(self, surface: str, *, hit: bool) -> None:
        key = str(surface or "unknown").strip() or "unknown"
        if hit:
            self._surface_hits[key] += 1
        else:
            self._surface_misses[key] += 1

    def surface_cache_stats(self) -> dict[str, dict[str, Any]]:
        surfaces = sorted(set(self._surface_hits) | set(self._surface_misses))
        out: dict[str, dict[str, Any]] = {}
        for s in surfaces:
            h = self._surface_hits.get(s, 0)
            m = self._surface_misses.get(s, 0)
            tot = h + m
            out[s] = {
                "hits": h,
                "misses": m,
                "hit_rate_pct": round((h / tot) * 100.0, 1) if tot > 0 else 100.0,
            }
        return out

    def record_db(self, *, pool_wait_ms: float = 0.0, db_ms: float = 0.0, queries: int = 1) -> None:
        pw = max(0.0, float(pool_wait_ms))
        self._pool_wait_samples_ms.append(pw)
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.db_queries += int(queries)
            tm.pool_wait_ms += pw
            tm.db_ms += max(0.0, float(db_ms))
        jc = _CURRENT_JOB_COUNTERS.get()
        if jc is not None:
            jc["db_queries"] = jc.get("db_queries", 0) + int(queries)

    def record_upstream(self, source: str, duration_ms: float) -> None:
        now_m = time.monotonic()
        self._upstream_times_by_source[str(source)].append(now_m)
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.upstream_calls += 1
            tm.upstream_ms += max(0.0, float(duration_ms))
            if str(source) not in tm.upstream_sources:
                tm.upstream_sources.append(str(source))
        jc = _CURRENT_JOB_COUNTERS.get()
        if jc is not None:
            jc["upstream_calls"] = jc.get("upstream_calls", 0) + 1

    def finish_tap(
        self, tm: TapMetrics, tok: contextvars.Token[TapMetrics | None] | None = None, *, outcome: str | None = None
    ) -> dict[str, Any]:
        self.active_interactive_taps = max(0, self.active_interactive_taps - 1)
        if tok is not None:
            try:
                _CURRENT_TAP.reset(tok)
            except ValueError:
                pass
        if outcome is not None:
            tm.outcome = outcome
        tot_ms = tm.total_ms()
        tm.loop_lag_ms = max(tm.loop_lag_ms, GLOBAL_LAG_WATCHDOG.last_lag_ms)
        accounted = (
            tm.queue_wait_ms
            + tm.rate_limit_ms
            + tm.lock_wait_ms
            + tm.resolve_ms
            + tm.prep_ms
            + tm.pool_wait_ms
            + tm.db_ms
            + tm.singleflight_ms
            + tm.upstream_ms
            + tm.parse_ms
            + tm.render_ms
            + tm.send_ms
            + tm.delete_ms
        )
        eff_accounted = min(tot_ms, accounted)
        other_ms = max(0.0, tot_ms - eff_accounted)
        accounted_pct = round((eff_accounted / tot_ms) * 100.0, 1) if tot_ms > 0.0 else 100.0
        try:
            self._samples_by_feature[tm.feature].append(tot_ms)
            self._last_ms_by_feature[tm.feature] = tot_ms
            rec = {
                "feature": tm.feature,
                "lang": tm.lang,
                "uid_h": tm.user_hash,
                "cache": tm.cache_outcome,
                "age_s": tm.cache_age_s,
                "upstream_calls": tm.upstream_calls,
                "upstream_ms": round(tm.upstream_ms, 1),
                "db_queries": tm.db_queries,
                "pool_wait_ms": round(tm.pool_wait_ms, 1),
                "db_ms": round(tm.db_ms, 1),
                "rate_limit_ms": round(tm.rate_limit_ms, 1),
                "resolve_ms": round(tm.resolve_ms, 1),
                "prep_ms": round(tm.prep_ms, 1),
                "parse_ms": round(tm.parse_ms, 1),
                "render_ms": round(tm.render_ms, 1),
                "send_ms": round(tm.send_ms, 1),
                "send_queue_wait_ms": round(tm.send_queue_wait_ms, 1),
                "send_rtt_ms": round(tm.send_rtt_ms, 1),
                "send_retry_ms": round(tm.send_retry_ms, 1),
                "send_attempts": int(tm.send_attempts),
                "delete_ms": round(tm.delete_ms, 1),
                "lock_wait_ms": round(tm.lock_wait_ms, 1),
                "lock_name": tm.lock_name or "-",
                "loop_lag_ms": round(tm.loop_lag_ms, 1),
                "queue_wait_ms": round(tm.queue_wait_ms, 1),
                "other_ms": round(other_ms, 1),
                "accounted_pct": accounted_pct,
                "total_ms": round(tot_ms, 1),
                "outcome": tm.outcome,
            }
            self.recent_tap_records.append(rec)
            is_slow = tot_ms > SLOW_TAP_THRESHOLD_MS
            self._fast_tap_counter += 1
            should_log = is_slow or logger.isEnabledFor(logging.DEBUG) or (self._fast_tap_counter % FAST_TAP_LOG_SAMPLE_EVERY == 0)
            if should_log:
                log_fn = logger.warning if is_slow else logger.info
                log_fn(
                    "perf tap feature=%s lang=%s uid=%s cache=%s age_s=%s "
                    "upstream_calls=%d upstream_ms=%.1f db_queries=%d pool_wait_ms=%.1f db_ms=%.1f "
                    "queue_wait_ms=%.1f rate_ms=%.1f resolve_ms=%.1f prep_ms=%.1f lock_ms=%.1f lock=%s "
                    "parse_ms=%.1f render_ms=%.1f send_ms=%.1f send_q=%.1f send_rtt=%.1f send_ret=%.1f "
                    "delete_ms=%.1f other_ms=%.1f accounted_pct=%.1f loop_lag_ms=%.1f total_ms=%.1f outcome=%s",
                    tm.feature,
                    tm.lang,
                    tm.user_hash,
                    tm.cache_outcome,
                    tm.cache_age_s if tm.cache_age_s is not None else "-",
                    tm.upstream_calls,
                    tm.upstream_ms,
                    tm.db_queries,
                    tm.pool_wait_ms,
                    tm.db_ms,
                    tm.queue_wait_ms,
                    tm.rate_limit_ms,
                    tm.resolve_ms,
                    tm.prep_ms,
                    tm.lock_wait_ms,
                    tm.lock_name or "-",
                    tm.parse_ms,
                    tm.render_ms,
                    tm.send_ms,
                    tm.send_queue_wait_ms,
                    tm.send_rtt_ms,
                    tm.send_retry_ms,
                    tm.delete_ms,
                    other_ms,
                    accounted_pct,
                    tm.loop_lag_ms,
                    tot_ms,
                    tm.outcome,
                )
            return rec
        except Exception:  # noqa: BLE001
            return {"feature": tm.feature, "total_ms": round(tot_ms, 1), "outcome": tm.outcome}

    def start_job(self, job_id: str, job_name: str, *, stage: str = "running") -> float:
        js = self._jobs.get(job_id)
        if js is None:
            js = JobStats(job_id=job_id, job_name=job_name)
            self._jobs[job_id] = js
        now_m = time.monotonic()
        js.last_started_mono = now_m
        js.running = True
        js.current_stage = stage
        return now_m

    def set_job_stage(self, job_id: str, stage: str) -> None:
        js = self._jobs.get(job_id)
        if js is not None:
            js.current_stage = stage

    def finish_job(
        self,
        job_id: str,
        job_name: str,
        started_mono: float,
        *,
        items: int = 0,
        upstream_calls: int = 0,
        db_queries: int = 0,
        deliveries: int = 0,
        outcome: str = "ok",
        wait_reason: str = "",
        gate_wait_ms: float = 0.0,
        stage_timings: dict[str, float] | None = None,
        manual: bool = False,
    ) -> None:
        dur_ms = max(0.0, (time.monotonic() - started_mono) * 1000.0)
        try:
            js = self._jobs.get(job_id)
            if js is None:
                js = JobStats(job_id=job_id, job_name=job_name)
                self._jobs[job_id] = js
            js.last_finished_mono = time.monotonic()
            js.last_duration_ms = dur_ms
            js.last_items = int(items)
            js.last_upstream_calls = int(upstream_calls)
            js.last_db_queries = int(db_queries)
            js.last_deliveries = int(deliveries)
            js.last_outcome = str(outcome)
            js.last_wait_reason = str(wait_reason or "")
            js.last_gate_wait_ms = max(0.0, float(gate_wait_ms))
            js.stage_timings = dict(stage_timings or {})
            js.running = False
            js.current_stage = "idle"
            log_fn = logger.warning if (dur_ms > 20_000.0 or outcome.startswith("err:")) else logger.info
            extra_parts: list[str] = []
            if manual:
                extra_parts.append("manual=true")
            if js.last_gate_wait_ms > 0.0:
                extra_parts.append(f"gate_wait_ms={js.last_gate_wait_ms:.1f}")
            if js.last_wait_reason:
                extra_parts.append(f"wait={js.last_wait_reason}")
            if js.stage_timings:
                st_str = ",".join(f"{k}:{v:.0f}ms" for k, v in sorted(js.stage_timings.items()))
                extra_parts.append(f"stages={{{st_str}}}")
            extra_txt = (" " + " ".join(extra_parts)) if extra_parts else ""
            log_fn(
                "perf job id=%s name=%s duration_ms=%.1f items=%d upstream_calls=%d db_queries=%d deliveries=%d outcome=%s%s",
                job_id,
                job_name,
                dur_ms,
                items,
                upstream_calls,
                db_queries,
                deliveries,
                outcome,
                extra_txt,
            )
        except Exception:  # noqa: BLE001
            pass

    def record_job_overlap(self, job_id: str, job_name: str) -> None:
        try:
            js = self._jobs.get(job_id)
            if js is None:
                js = JobStats(job_id=job_id, job_name=job_name)
                self._jobs[job_id] = js
            js.overlap_skips += 1
            running_for = (
                max(0.0, time.monotonic() - js.last_started_mono)
                if js.running and js.last_started_mono is not None
                else 0.0
            )
            logger.warning(
                "perf job_overlap id=%s name=%s running_for_s=%.1f stage=%s total_skips=%d",
                job_id,
                job_name,
                running_for,
                js.current_stage,
                js.overlap_skips,
            )
        except Exception:  # noqa: BLE001
            pass

    def summary_for_admin(self) -> dict[str, Any]:
        """Secret-free performance snapshot for Admin Source Health (Section 5.2)."""
        features_stats: dict[str, dict[str, float]] = {}
        for feat, dq in self._samples_by_feature.items():
            if not dq:
                continue
            vals = sorted(dq)
            p95_idx = min(len(vals) - 1, max(0, int(math.ceil(0.95 * len(vals))) - 1))
            features_stats[feat] = {
                "last_ms": round(self._last_ms_by_feature.get(feat, vals[-1]), 1),
                "avg_ms": round(sum(vals) / len(vals), 1),
                "p95_ms": round(vals[p95_idx], 1),
                "count": len(vals),
            }

        hits = sum(v for k, v in self._hit_counts.items() if not k.startswith("ns:"))
        misses = sum(v for k, v in self._miss_counts.items() if not k.startswith("ns:"))
        hit_rate = round((hits / (hits + misses)) * 100.0, 1) if (hits + misses) > 0 else 100.0

        now_m = time.monotonic()
        upstream_per_min: dict[str, int] = {}
        for src, dq in self._upstream_times_by_source.items():
            recent = sum(1 for ts in dq if (now_m - ts) <= 60.0)
            if recent > 0:
                upstream_per_min[src] = recent

        jobs_out: dict[str, dict[str, Any]] = {}
        for jid, js in self._jobs.items():
            jobs_out[jid] = {
                "name": js.job_name,
                "last_duration_ms": round(js.last_duration_ms, 1),
                "last_items": js.last_items,
                "outcome": js.last_outcome,
                "overlap_skips": js.overlap_skips,
                "stage": js.current_stage,
                "wait_reason": js.last_wait_reason,
                "gate_wait_ms": round(js.last_gate_wait_ms, 1),
            }

        pw_vals = sorted(self._pool_wait_samples_ms)
        pw_p95 = pw_vals[min(len(pw_vals) - 1, max(0, int(math.ceil(0.95 * len(pw_vals))) - 1))] if pw_vals else 0.0

        return {
            "features": features_stats,
            "cache_hit_rate_pct": hit_rate,
            "cache_hits": hits,
            "cache_misses": misses,
            "surface_caches": self.surface_cache_stats(),
            "pool_wait_p95_ms": round(pw_p95, 1),
            "upstream_calls_1m": upstream_per_min,
            "jobs": jobs_out,
            "event_loop_lag": GLOBAL_LAG_WATCHDOG.snapshot(),
            "rss_mb": get_process_rss_mb(),
            "uptime_seconds": int(max(0, time.monotonic() - self._started_mono)),
        }

    def self_stats_snapshot(
        self,
        *,
        db_pool_metrics: dict[str, Any] | None = None,
        cache_sizes: dict[str, Any] | None = None,
        executor_stats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compact operational self-stats snapshot (§4.6, 60s/300s/600s cadence)."""
        task_count = 0
        runnable_est = 0
        try:
            all_t = asyncio.all_tasks()
            task_count = len(all_t)
            for t in all_t:
                if not t.done():
                    c = t.get_coro()
                    if getattr(c, "cr_frame", None) is not None or getattr(c, "ag_frame", None) is not None:
                        runnable_est += 1
        except RuntimeError:
            pass
        now_m = time.monotonic()
        running_jobs = {
            jid: {"stage": js.current_stage, "age_s": round(max(0.0, now_m - (js.last_started_mono or now_m)), 1)}
            for jid, js in self._jobs.items()
            if js.running
        }
        lag = GLOBAL_LAG_WATCHDOG.snapshot()
        return {
            "uptime_s": int(max(0, now_m - self._started_mono)),
            "rss_mb": get_process_rss_mb(),
            "tasks": task_count,
            "runnable_tasks": runnable_est,
            "pool": db_pool_metrics or {},
            "cache_sizes": cache_sizes or {},
            "surface_caches": self.surface_cache_stats(),
            "bg_running_jobs": running_jobs,
            "tg_in_use": dict(self.tg_in_flight),
            "price_races_in_flight": int(self.price_races_in_flight),
            "delete_backlog": int(self.bg_delete_backlog),
            "delete_dropped": int(self.bg_delete_dropped),
            "error_log_queue_depth": int(self.error_log_queue_depth),
            "write_behind_queue_depth": int(self.write_behind_queue_depth),
            "executors": executor_stats or {},
            "loop_lag_p50_ms": lag.get("p50_lag_ms", 0.0),
            "loop_lag_p95_ms": lag.get("p95_lag_ms", 0.0),
            "loop_lag_max_ms": lag.get("max_lag_ms", 0.0),
            "lag_captures_top": lag.get("capture_top", {}),
        }


GLOBAL_PERF = PerfTracker()


class BackgroundPriorityGate:
    """Global priority-ordered heavy-job gate (§6.1–6.4): at most 1 heavy job runs at once.

    Waiters wake in strict priority order (P2 before P3 before P4), with FIFO tie-break
    and aging against starvation.
    """

    def __init__(self, *, pressure_lag_ms: float = PRESSURE_LOOP_LAG_MS) -> None:
        self.pressure_lag_ms = float(pressure_lag_ms)
        self._busy_job_id: str | None = None
        self._busy_priority: int | None = None
        self._waiters: list[tuple[int, int, asyncio.Future[None], str]] = []
        self._seq: int = 0
        self._deferred_since: dict[str, float] = {}
        self.gate_skips_by_job: dict[str, int] = defaultdict(int)
        self._db_pressure_fn: Any | None = None

    def set_db_pressure_fn(self, fn: Any | None) -> None:
        self._db_pressure_fn = fn

    @property
    def active_job_id(self) -> str | None:
        return self._busy_job_id

    @property
    def waiting_count(self) -> int:
        return len(self._waiters)

    def is_under_pressure(self) -> tuple[bool, str]:
        if GLOBAL_PERF.active_interactive_taps > 0:
            return True, "interactive_tap"
        if GLOBAL_PERF.tg_in_flight.get("interactive", 0) > 0:
            return True, "interactive_send"
        if self._db_pressure_fn is not None:
            try:
                if self._db_pressure_fn():
                    return True, "interactive_db"
            except Exception:  # noqa: BLE001
                pass
        snap = GLOBAL_LAG_WATCHDOG.snapshot()
        if float(snap.get("short_p95_lag_ms", 0.0) or 0.0) >= self.pressure_lag_ms:
            return True, "loop_lag"
        return False, ""

    def should_defer(
        self,
        job_id: str,
        priority: int,
        *,
        max_deferral_seconds: float | None = None,
    ) -> tuple[bool, str]:
        pressed, reason = self.is_under_pressure()
        if not pressed:
            self._deferred_since.pop(job_id, None)
            return False, ""
        now_m = time.monotonic()
        since = self._deferred_since.setdefault(job_id, now_m)
        default_cap = 90.0 if priority <= PRIORITY_P2 else (300.0 if priority == PRIORITY_P3 else 600.0)
        cap = float(max_deferral_seconds) if max_deferral_seconds is not None else default_cap
        if cap > 0 and (now_m - since) >= cap:
            self._deferred_since.pop(job_id, None)
            logger.warning(
                "Background job %s (P%d) reached max deferral %.1fs under pressure (%s); running bounded",
                job_id,
                priority,
                cap,
                reason,
            )
            return False, ""
        if priority >= PRIORITY_P3:
            return True, reason
        return (reason in ("interactive_tap", "interactive_send", "interactive_db")), reason

    @contextlib.asynccontextmanager
    async def acquire(
        self,
        job_id: str,
        *,
        priority: int = PRIORITY_P3,
        timeout: float | None = None,
    ) -> AsyncIterator[float]:
        """Acquire exclusive heavy-job execution slot in priority order; yields gate_wait_ms."""
        t0 = time.monotonic()
        while True:
            if self._busy_job_id is None:
                self._busy_job_id = str(job_id)
                self._busy_priority = int(priority)
                wait_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
                break
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            entry = (int(priority), self._seq, fut, str(job_id))
            heapq.heappush(self._waiters, entry)
            try:
                if timeout is not None:
                    rem = max(0.05, float(timeout) - (time.monotonic() - t0))
                    await asyncio.wait_for(fut, timeout=rem)
                else:
                    await fut
            except BaseException:
                if not fut.done():
                    fut.cancel()
                raise
        try:
            yield wait_ms
        finally:
            if self._busy_job_id == str(job_id):
                self._busy_job_id = None
                self._busy_priority = None
            while self._waiters:
                _pri, _sq, nxt_fut, _jid = heapq.heappop(self._waiters)
                if not nxt_fut.done():
                    nxt_fut.set_result(None)
                    break

    async def yield_unit_if_pressure(
        self,
        job_id: str,
        *,
        priority: int = PRIORITY_P3,
        max_deferral_seconds: float | None = None,
    ) -> tuple[bool, str]:
        """Between work units: always yield event loop (`sleep(0)`), pause/yield on pressure."""
        await asyncio.sleep(0)
        defer, reason = self.should_defer(job_id, priority, max_deferral_seconds=max_deferral_seconds)
        if not defer:
            return False, ""
        if priority >= PRIORITY_P3:
            return True, reason
        for _ in range(3):
            await asyncio.sleep(0.05)
            still, _ = self.is_under_pressure()
            if not still:
                return False, ""
        return True, reason


GLOBAL_BG_GATE = BackgroundPriorityGate()
