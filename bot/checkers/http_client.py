"""Official Binance HTTP client: honest headers, SSRF-safe redirects, size cap, ETag/TTL cache, polite backoff (§5)."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import random
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

import httpx

from bot.security import is_official_binance_fetch_host

logger = logging.getLogger(__name__)

# Single honest client User-Agent — NO browser fingerprint spoofing, NO proxy rotation, NO WAF bypass.
HONEST_USER_AGENT = "BinanceEventsTrackerBot/1.2 (+https://www.binance.com; httpx)"

# Exponential backoff schedule in seconds: 1m, 5m, 15m (capped at 15m)
BACKOFF_STEPS = (60, 300, 900)
MAX_BACKOFF_SECONDS = 900
MAX_TRANSIENT_RETRIES = 1
MAX_INLINE_RETRY_AFTER = 5.0

# Hard response size cap (5 MB) and total in-memory HTTP cache cap (24 MB)
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_HTTP_CACHE_ENTRIES = 256
MAX_HTTP_CACHE_BYTES = 24 * 1024 * 1024
MAX_REDIRECTS = 3

# HTTP response cache defaults (seconds)
DEFAULT_CACHE_TTL = 30.0
DEFAULT_STALE_TTL = 120.0
DEFAULT_NEGATIVE_TTL = 15.0
_RETRY_SENTINEL = object()


class FetchError(RuntimeError):
    """Raised when an official Binance source fails (so callers can distinguish error vs empty)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into bounded non-negative seconds."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs >= 0:
            return min(secs, float(MAX_BACKOFF_SECONDS))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(0.0, delta), float(MAX_BACKOFF_SECONDS))
    except (TypeError, ValueError):
        return None


@dataclass
class _HttpCacheEntry:
    body: bytes
    etag: str | None
    last_modified: str | None
    fetched_at: float
    expires_at: float
    stale_until: float


class OfficialBinanceClient:
    """Read-only polite HTTP client restricted to official *.binance.com hosts.

    - Honest httpx headers (Accept-Encoding: gzip, deflate; no spoofed browser fingerprints)
    - SSRF-safe manual redirect verification
    - Hard response byte cap & per-request timeout
    - ETag / TTL cache + negative cache
    - Exponential backoff with jitter & Retry-After support on 429/403/202/5xx (no retry storms)
    """

    _supports_cms_budget_kwargs: bool = True

    def __init__(
        self,
        timeout: float = 20.0,
        max_bytes: int = MAX_RESPONSE_BYTES,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        stale_ttl: float = DEFAULT_STALE_TTL,
        negative_ttl: float = DEFAULT_NEGATIVE_TTL,
        max_retries: int = MAX_TRANSIENT_RETRIES,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._cache_ttl = cache_ttl
        self._stale_ttl = stale_ttl
        self._negative_ttl = negative_ttl
        self._max_retries = max(0, min(max_retries, 2))
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._backoff_until: dict[str, float] = {}
        self._failure_count: dict[str, int] = {}
        self._http_cache: OrderedDict[str, _HttpCacheEntry] = OrderedDict()
        self._http_cache_bytes: int = 0
        self._neg_cache_until: dict[str, float] = {}
        # Disable automatic redirects so EVERY redirect target is host-allowlisted (SSRF guard)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            limits=httpx.Limits(
                max_keepalive_connections=16,
                max_connections=32,
                keepalive_expiry=30.0,
            ),
            follow_redirects=False,
            headers={
                "User-Agent": HONEST_USER_AGENT,
                "Accept-Encoding": "gzip, deflate",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    def clear_cache(self) -> None:
        self._http_cache.clear()
        self._http_cache_bytes = 0
        self._neg_cache_until.clear()

    def _put_http_cache(self, cache_key: str, entry: _HttpCacheEntry, now: float) -> None:
        """Insert entry into LRU cache with O(1) eviction and strict byte budget."""
        entry_size = len(entry.body)
        if entry_size > MAX_HTTP_CACHE_BYTES // 2:
            return
        prev = self._http_cache.pop(cache_key, None)
        if prev is not None:
            self._http_cache_bytes = max(0, self._http_cache_bytes - len(prev.body))
        # Opportunistically drop expired entries at LRU head first
        checked = 0
        while self._http_cache and checked < 8:
            first_k = next(iter(self._http_cache))
            if now >= self._http_cache[first_k].stale_until:
                _, evicted = self._http_cache.popitem(last=False)
                self._http_cache_bytes = max(0, self._http_cache_bytes - len(evicted.body))
            else:
                break
            checked += 1
        while self._http_cache and (
            len(self._http_cache) >= MAX_HTTP_CACHE_ENTRIES
            or (self._http_cache_bytes + entry_size) > MAX_HTTP_CACHE_BYTES
        ):
            _, evicted = self._http_cache.popitem(last=False)
            self._http_cache_bytes = max(0, self._http_cache_bytes - len(evicted.body))
        self._http_cache[cache_key] = entry
        self._http_cache_bytes += entry_size

    def _validate_url(self, url: str) -> str:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or not is_official_binance_fetch_host(host)
        ):
            raise ValueError(
                f"Blocked non-official host '{host}'. Only official HTTPS *.binance.com "
                "or data-api.binance.vision hosts are allowed."
            )
        return host

    def _next_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": HONEST_USER_AGENT,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _backoff_key_for_url(url: str) -> str:
        """Share one host resting key across Binance CMS list/detail paths so 429/403 rests both."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host == "www.binance.com" and "/bapi/composite/v1/public/cms/" in path:
            return "www.binance.com:cms"
        return f"{host}:{path}"

    def _is_backed_off(self, key: str) -> bool:
        return time.monotonic() < self._backoff_until.get(key, 0.0)

    def backoff_remaining(self, url: str) -> float:
        key = self._backoff_key_for_url(url)
        rem_shared = max(0.0, self._backoff_until.get(key, 0.0) - time.monotonic())
        parsed = urlparse(url)
        raw_key = f"{(parsed.hostname or '').lower()}:{parsed.path}"
        rem_raw = max(0.0, self._backoff_until.get(raw_key, 0.0) - time.monotonic())
        return max(rem_shared, rem_raw)

    def cms_backoff_remaining(self) -> float:
        """Return remaining backoff seconds for shared www.binance.com CMS endpoints."""
        return max(0.0, self._backoff_until.get("www.binance.com:cms", 0.0) - time.monotonic())

    def negative_cache_remaining(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> float:
        key = self._cache_key(url, params, method=method, json_body=json_body)
        return max(0.0, self._neg_cache_until.get(key, 0.0) - time.monotonic())

    def _record_backoff(
        self, key: str, status_code: int, *, retry_after: float | None = None
    ) -> float:
        fails = self._failure_count.get(key, 0) + 1
        self._failure_count[key] = fails
        base = float(BACKOFF_STEPS[min(fails - 1, len(BACKOFF_STEPS) - 1)])
        jittered = base * self._jitter(0.85, 1.15)
        delay = min(
            float(MAX_BACKOFF_SECONDS),
            max(jittered, retry_after) if retry_after is not None else jittered,
        )
        now_b = time.monotonic()
        self._backoff_until[key] = now_b + delay
        self._prune_tracking_dicts(now_b)
        logger.warning(
            "Binance returned HTTP %d for %s; backing off for %.1fs (attempt %d, retry_after=%s)",
            status_code,
            key,
            delay,
            fails,
            retry_after,
        )
        return delay

    def _prune_tracking_dicts(self, now: float) -> None:
        """Prevent unbounded growth of negative-cache and backoff maps over months of uptime."""
        if len(self._neg_cache_until) > 256:
            expired = [k for k, until in self._neg_cache_until.items() if now >= until]
            for k in expired:
                self._neg_cache_until.pop(k, None)
            if len(self._neg_cache_until) > 256:
                for k in list(self._neg_cache_until.keys())[: len(self._neg_cache_until) - 256]:
                    self._neg_cache_until.pop(k, None)
        if len(self._backoff_until) > 256:
            expired_b = [k for k, until in self._backoff_until.items() if now >= until]
            for k in expired_b:
                self._backoff_until.pop(k, None)
                self._failure_count.pop(k, None)

    def _record_success(self, key: str) -> None:
        self._failure_count.pop(key, None)
        self._backoff_until.pop(key, None)

    def _cache_key(
        self,
        url: str,
        params: dict[str, Any] | None,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> str:
        prefix = "" if method == "GET" else f"{method}:"
        base = url
        if params:
            items = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
            base = f"{base}?{items}"
        if json_body is not None:
            canonical = _json.dumps(json_body, sort_keys=True, separators=(",", ":"))
            base = f"{base}#body={canonical}"
        return f"{prefix}{base}"

    async def _request_bytes(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
        return_status: bool = False,
        max_bytes: int | None = None,
        timeout: float | None = None,
        allow_inline_retry: bool = True,
    ) -> bytes | tuple[int, bytes] | None:
        host = self._validate_url(url)
        backoff_key = self._backoff_key_for_url(url)
        cache_key = self._cache_key(url, params, method=method, json_body=json_body)
        now = time.monotonic()

        cached = self._http_cache.get(cache_key)
        if not bypass_cache and cached and now < cached.expires_at:
            return (200, cached.body) if return_status else cached.body

        if not bypass_cache and now < self._neg_cache_until.get(cache_key, 0.0):
            if cached and now < cached.stale_until:
                return (200, cached.body) if return_status else cached.body
            if raise_on_error:
                raise FetchError(f"Endpoint {backoff_key} recently failed (negative cache)")
            return None

        if self._is_backed_off(backoff_key):
            logger.debug("Skipping %s (in backoff window)", backoff_key)
            if not bypass_cache and cached and now < cached.stale_until:
                return (200, cached.body) if return_status else cached.body
            if raise_on_error:
                raise FetchError(
                    f"Endpoint {backoff_key} in polite rate-limit backoff",
                    retry_after=self.backoff_remaining(url),
                )
            return None

        req_headers = self._next_headers(headers)
        if method == "POST" and json_body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        if method == "GET" and not bypass_cache and cached:
            if cached.etag:
                req_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                req_headers["If-Modified-Since"] = cached.last_modified

        attempt = 0
        req_started = time.monotonic()
        while True:
            current_url = url
            current_params = params
            current_method = method
            current_json = json_body
            retry_sleep: float | None = None
            try:
                for _hop in range(MAX_REDIRECTS + 1):
                    self._validate_url(current_url)
                    stream_kwargs: dict[str, Any] = {
                        "params": current_params,
                        "headers": req_headers,
                    }
                    if timeout is not None:
                        stream_kwargs["timeout"] = float(timeout)
                    if current_json is not None:
                        stream_kwargs["json"] = current_json
                    try:
                        from bot.perf import record_job_upstream_call

                        record_job_upstream_call(backoff_key, 0.0)
                    except Exception:
                        pass
                    async def _do_single_hop() -> bytes | tuple[int, bytes] | None:
                        nonlocal current_url, current_params, current_method, current_json, retry_sleep, attempt
                        async with self._client.stream(
                            current_method, current_url, **stream_kwargs
                        ) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location")
                                if not loc:
                                    raise FetchError(f"Redirect without Location from {backoff_key}")
                                next_url = urljoin(current_url, loc)
                                self._validate_url(next_url)
                                current_url = next_url
                                current_params = None
                                if resp.status_code in (301, 302, 303):
                                    current_method = "GET"
                                    current_json = None
                                return None

                            if resp.status_code == 304 and cached is not None:
                                self._record_success(backoff_key)
                                now_ok = time.monotonic()
                                cached.expires_at = now_ok + self._cache_ttl
                                cached.stale_until = now_ok + self._stale_ttl
                                if cache_key in self._http_cache:
                                    self._http_cache.move_to_end(cache_key)
                                logger.info(
                                    "http_fetch source=%s method=%s status=304 duration_ms=%d bytes=%d outcome=not_modified",
                                    backoff_key,
                                    method,
                                    int((now_ok - req_started) * 1000),
                                    len(cached.body),
                                )
                                return (200, cached.body) if return_status else cached.body

                            # HTTP 202 (WAF challenge) or 403: NEVER retry or fight the block — back off immediately
                            if resp.status_code == 202:
                                self._record_backoff(backoff_key, 202)
                                self._neg_cache_until[cache_key] = time.monotonic() + self._negative_ttl
                                if return_status:
                                    return (202, b"")
                                if raise_on_error:
                                    raise FetchError(
                                        f"HTTP 202 challenge from {backoff_key}", status_code=202
                                    )
                                return None

                            if resp.status_code in (403, 418):
                                retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                                self._record_backoff(
                                    backoff_key, resp.status_code, retry_after=retry_after
                                )
                                self._neg_cache_until[cache_key] = time.monotonic() + self._negative_ttl
                                if not bypass_cache and cached and time.monotonic() < cached.stale_until:
                                    return (200, cached.body) if return_status else cached.body
                                if raise_on_error:
                                    raise FetchError(
                                        f"HTTP {resp.status_code} from {backoff_key}",
                                        status_code=resp.status_code,
                                        retry_after=retry_after,
                                    )
                                return None

                            # HTTP 429 or 5xx: respect Retry-After; at most 1 short polite retry OUTSIDE open stream
                            if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                                retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                                can_inline_retry = (
                                    allow_inline_retry
                                    and attempt < self._max_retries
                                    and (retry_after is None or retry_after <= MAX_INLINE_RETRY_AFTER)
                                )
                                if can_inline_retry:
                                    attempt += 1
                                    retry_sleep = (
                                        retry_after
                                        if retry_after is not None
                                        else self._jitter(0.5, 1.2) * attempt
                                    )
                                    return _RETRY_SENTINEL

                                self._record_backoff(
                                    backoff_key, resp.status_code, retry_after=retry_after
                                )
                                self._neg_cache_until[cache_key] = time.monotonic() + self._negative_ttl
                                if not bypass_cache and cached and time.monotonic() < cached.stale_until:
                                    return (200, cached.body) if return_status else cached.body
                                if raise_on_error:
                                    raise FetchError(
                                        f"HTTP {resp.status_code} from {backoff_key}",
                                        status_code=resp.status_code,
                                        retry_after=retry_after,
                                    )
                                return None

                            resp.raise_for_status()

                            eff_max_bytes = int(max_bytes) if (max_bytes is not None and max_bytes > 0) else self._max_bytes
                            cl_header = resp.headers.get("Content-Length")
                            if cl_header and cl_header.isdigit() and int(cl_header) > eff_max_bytes:
                                raise FetchError(
                                    f"Response from {backoff_key} exceeds max size ({eff_max_bytes} bytes)"
                                )

                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in resp.aiter_bytes():
                                total += len(chunk)
                                if total > eff_max_bytes:
                                    raise FetchError(
                                        f"Streaming response from {backoff_key} exceeded {eff_max_bytes} bytes"
                                    )
                                chunks.append(chunk)
                            body = b"".join(chunks)

                            if resp.status_code == 200:
                                now_ok = time.monotonic()
                                self._record_success(backoff_key)
                                self._neg_cache_until.pop(cache_key, None)
                                if not bypass_cache:
                                    self._put_http_cache(
                                        cache_key,
                                        _HttpCacheEntry(
                                            body=body,
                                            etag=resp.headers.get("ETag"),
                                            last_modified=resp.headers.get("Last-Modified"),
                                            fetched_at=now_ok,
                                            expires_at=now_ok + self._cache_ttl,
                                            stale_until=now_ok + self._stale_ttl,
                                        ),
                                        now_ok,
                                    )
                                logger.debug(
                                    "http_fetch source=%s method=%s status=200 duration_ms=%d bytes=%d outcome=ok",
                                    backoff_key,
                                    method,
                                    int((now_ok - req_started) * 1000),
                                    len(body),
                                )
                            return (resp.status_code, body) if return_status else body

                    hop_coro = _do_single_hop()
                    hop_res = (
                        await asyncio.wait_for(hop_coro, timeout=float(timeout))
                        if timeout is not None and float(timeout) > 0
                        else await hop_coro
                    )
                    if hop_res is _RETRY_SENTINEL:
                        break
                    if hop_res is not None or retry_sleep is None:
                        if current_url != url and hop_res is None:
                            continue  # redirect updated current_url
                        return hop_res  # type: ignore[return-value]
                else:
                    raise FetchError(f"Too many redirects from {backoff_key}")
                if retry_sleep is not None:
                    await self._sleep(retry_sleep)
                    continue
            except ValueError:
                raise
            except FetchError as exc:
                if raise_on_error:
                    raise
                logger.warning("Fetch error on %s: %s", backoff_key, exc)
                return None
            except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
                if allow_inline_retry and attempt < self._max_retries:
                    attempt += 1
                    await self._sleep(self._jitter(0.5, 1.2) * attempt)
                    continue
                logger.warning("Timeout fetching %s after %d retry(s): %s", backoff_key, attempt, exc)
                now_err = time.monotonic()
                self._neg_cache_until[cache_key] = now_err + self._negative_ttl
                self._prune_tracking_dicts(now_err)
                if not bypass_cache and cached and now_err < cached.stale_until:
                    return (200, cached.body) if return_status else cached.body
                if raise_on_error:
                    raise FetchError(f"Timeout fetching {backoff_key}: {exc}") from exc
                return None
            except httpx.HTTPError as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code in (400, 404):
                    logger.debug("Expected HTTP %s for %s: %s", status_code, backoff_key, exc)
                else:
                    logger.warning("HTTP error fetching %s (status=%s): %s", backoff_key, status_code, exc)
                now_err = time.monotonic()
                self._neg_cache_until[cache_key] = now_err + self._negative_ttl
                self._prune_tracking_dicts(now_err)
                if not bypass_cache and cached and now_err < cached.stale_until:
                    return (200, cached.body) if return_status else cached.body
                if raise_on_error:
                    raise FetchError(
                        f"HTTP error fetching {backoff_key}: {exc}",
                        status_code=status_code,
                    ) from exc
                return None

    async def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
        max_bytes: int | None = None,
        timeout: float | None = None,
        allow_inline_retry: bool = True,
    ) -> dict[str, Any] | None:
        raw = await self._request_bytes(
            url,
            params=params,
            headers=headers,
            method="GET",
            bypass_cache=bypass_cache,
            raise_on_error=raise_on_error,
            max_bytes=max_bytes,
            timeout=timeout,
            allow_inline_retry=allow_inline_retry,
        )
        if raw is None or not isinstance(raw, bytes):
            return None
        try:
            if len(raw) >= 32_768:
                parsed = await asyncio.to_thread(lambda: _json.loads(raw.decode("utf-8")))
            else:
                parsed = _json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            evicted = self._http_cache.pop(self._cache_key(url, params), None)
            if evicted is not None:
                self._http_cache_bytes = max(0, self._http_cache_bytes - len(evicted.body))
            logger.warning("Invalid JSON from %s: %s", urlparse(url).path, exc)
            if raise_on_error:
                raise FetchError(f"Invalid JSON from {urlparse(url).path}") from exc
            return None
        if not isinstance(parsed, (dict, list)):
            logger.warning("Unexpected non-container JSON payload from %s", urlparse(url).path)
            if raise_on_error:
                raise FetchError(f"Non-object JSON from {urlparse(url).path}")
            return None
        return parsed

    async def post_json(
        self,
        url: str,
        json_body: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        """Read-only JSON POST against official *.binance.com hosts (e.g. growth-paas)."""
        res = await self._request_bytes(
            url,
            headers=headers,
            method="POST",
            json_body=json_body,
            bypass_cache=bypass_cache,
            raise_on_error=raise_on_error,
            return_status=True,
        )
        if res is None:
            return None
        status_code, raw = res  # type: ignore[misc]
        if status_code != 200:
            if raise_on_error:
                raise FetchError(
                    f"HTTP {status_code} from POST {urlparse(url).path}",
                    status_code=status_code,
                )
            return None
        try:
            if len(raw) >= 32_768:
                parsed = await asyncio.to_thread(lambda: _json.loads(raw.decode("utf-8")))
            else:
                parsed = _json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            evicted = self._http_cache.pop(
                self._cache_key(url, None, method="POST", json_body=json_body), None
            )
            if evicted is not None:
                self._http_cache_bytes = max(0, self._http_cache_bytes - len(evicted.body))
            logger.warning("Invalid JSON from POST %s: %s", urlparse(url).path, exc)
            if raise_on_error:
                raise FetchError(f"Invalid JSON from POST {urlparse(url).path}") from exc
            return None
        if not isinstance(parsed, dict):
            logger.warning("Unexpected non-object JSON payload from POST %s", urlparse(url).path)
            if raise_on_error:
                raise FetchError(f"Non-object JSON from POST {urlparse(url).path}")
            return None
        return parsed

    async def get_text_with_status(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> tuple[int, str] | None:
        res = await self._request_bytes(
            url,
            params=params,
            headers=headers,
            method="GET",
            bypass_cache=bypass_cache,
            raise_on_error=raise_on_error,
            return_status=True,
        )
        if res is None:
            return None
        status_code, raw = res  # type: ignore[misc]
        return status_code, raw.decode("utf-8", errors="replace")

    async def get_text(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> str | None:
        raw = await self._request_bytes(
            url,
            params=params,
            headers=headers,
            method="GET",
            bypass_cache=bypass_cache,
            raise_on_error=raise_on_error,
        )
        if raw is None or not isinstance(raw, bytes):
            return None
        return raw.decode("utf-8", errors="replace")
