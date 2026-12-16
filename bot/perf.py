"""Zero-dependency monotonic performance instrumentation for BME v2.1.2.

Captures per-tap and per-job timing breakdowns safely (never logs secrets,
never leaks metrics to users, never raises inside a handler on telemetry errors).
"""

from __future__ import annotations

import contextvars
import hashlib
import logging
import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("bot.perf")

SLOW_TAP_THRESHOLD_MS = 1000.0


@dataclass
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
    send_ms: float = 0.0
    delete_ms: float = 0.0
    singleflight_ms: float = 0.0
    resolve_ms: float = 0.0
    stale_check_ms: float = 0.0
    outcome: str = "ok"
    _stage_marks: dict[str, float] = field(default_factory=dict)

    def mark(self, stage: str) -> None:
        self._stage_marks[stage] = time.monotonic()

    def total_ms(self) -> float:
        return max(0.0, (time.monotonic() - self.started_mono) * 1000.0)


@dataclass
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


_CURRENT_TAP: contextvars.ContextVar[TapMetrics | None] = contextvars.ContextVar("bme_tap_metrics", default=None)


def hash_user_id(user_id: int | None) -> str:
    if user_id is None:
        return "-"
    return hashlib.sha256(f"bme:{int(user_id)}".encode("utf-8")).hexdigest()[:8]


def get_current_tap() -> TapMetrics | None:
    return _CURRENT_TAP.get()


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
        self._upstream_times_by_source: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=500)
        )
        self._jobs: dict[str, JobStats] = {}
        self.recent_tap_records: deque[dict[str, Any]] = deque(maxlen=100)
        self._user_latest_gen: dict[int, int] = {}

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

    def record_cache(self, layer_outcome: str, *, age_s: int | None = None) -> None:
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.cache_outcome = layer_outcome
            if age_s is not None:
                tm.cache_age_s = max(0, int(age_s))
        if layer_outcome in ("memory_hit", "db_hit", "stale_hit", "file_id_hit"):
            self._hit_counts[layer_outcome] += 1
        elif layer_outcome == "cold_miss":
            self._miss_counts["cold_miss"] += 1

    def record_db(self, *, pool_wait_ms: float = 0.0, db_ms: float = 0.0, queries: int = 1) -> None:
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.db_queries += int(queries)
            tm.pool_wait_ms += max(0.0, float(pool_wait_ms))
            tm.db_ms += max(0.0, float(db_ms))

    def record_upstream(self, source: str, duration_ms: float) -> None:
        now_m = time.monotonic()
        self._upstream_times_by_source[str(source)].append(now_m)
        tm = _CURRENT_TAP.get()
        if tm is not None:
            tm.upstream_calls += 1
            if str(source) not in tm.upstream_sources:
                tm.upstream_sources.append(str(source))
            _ = duration_ms  # captured inside total_ms

    def finish_tap(
        self, tm: TapMetrics, tok: contextvars.Token[TapMetrics | None] | None = None, *, outcome: str | None = None
    ) -> dict[str, Any]:
        if tok is not None:
            try:
                _CURRENT_TAP.reset(tok)
            except ValueError:
                pass
        if outcome is not None:
            tm.outcome = outcome
        tot_ms = tm.total_ms()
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
                "db_queries": tm.db_queries,
                "pool_wait_ms": round(tm.pool_wait_ms, 1),
                "db_ms": round(tm.db_ms, 1),
                "parse_ms": round(tm.parse_ms, 1),
                "render_ms": round(tm.render_ms, 1),
                "send_ms": round(tm.send_ms, 1),
                "delete_ms": round(tm.delete_ms, 1),
                "total_ms": round(tot_ms, 1),
                "outcome": tm.outcome,
            }
            self.recent_tap_records.append(rec)
            msg = (
                "perf tap feature=%s lang=%s uid=%s cache=%s age_s=%s "
                "upstream_calls=%d db_queries=%d pool_wait_ms=%.1f db_ms=%.1f "
                "parse_ms=%.1f render_ms=%.1f send_ms=%.1f total_ms=%.1f outcome=%s"
            )
            args = (
                tm.feature,
                tm.lang,
                tm.user_hash,
                tm.cache_outcome,
                tm.cache_age_s if tm.cache_age_s is not None else "-",
                tm.upstream_calls,
                tm.db_queries,
                tm.pool_wait_ms,
                tm.db_ms,
                tm.parse_ms,
                tm.render_ms,
                tm.send_ms,
                tot_ms,
                tm.outcome,
            )
            if tot_ms > SLOW_TAP_THRESHOLD_MS:
                logger.warning(msg, *args)
            else:
                logger.info(msg, *args)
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
            js.running = False
            js.current_stage = "idle"
            log_fn = logger.warning if dur_ms > 20_000.0 else logger.info
            log_fn(
                "perf job id=%s name=%s duration_ms=%.1f items=%d upstream_calls=%d db_queries=%d deliveries=%d outcome=%s",
                job_id,
                job_name,
                dur_ms,
                items,
                upstream_calls,
                db_queries,
                deliveries,
                outcome,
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

        hits = sum(self._hit_counts.values())
        misses = sum(self._miss_counts.values())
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
                "outcome": js.last_outcome,
                "overlap_skips": js.overlap_skips,
                "stage": js.current_stage,
            }

        return {
            "features": features_stats,
            "cache_hit_rate_pct": hit_rate,
            "cache_hits": hits,
            "cache_misses": misses,
            "upstream_calls_1m": upstream_per_min,
            "jobs": jobs_out,
        }


GLOBAL_PERF = PerfTracker()
