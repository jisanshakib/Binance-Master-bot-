"""Official Binance HTTP client: SSRF-safe redirects, size limits, ETag/TTL cache, backoff (§5)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from bot.security import is_official_binance_host

logger = logging.getLogger(__name__)

# Rotate User-Agent strings strictly on official Binance hosts (§5.2)
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
]

# Backoff schedule in seconds: 1m, 5m, 15m (§5.2)
BACKOFF_STEPS = (60, 300, 900)

# Hard response size cap (5 MB) to protect single-worker memory
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3

# HTTP response cache defaults (seconds)
DEFAULT_CACHE_TTL = 30.0
DEFAULT_STALE_TTL = 120.0
DEFAULT_NEGATIVE_TTL = 15.0


class FetchError(RuntimeError):
    """Raised when an official Binance source fails (so callers can distinguish error vs empty)."""


@dataclass
class _HttpCacheEntry:
    body: bytes
    etag: str | None
    last_modified: str | None
    fetched_at: float
    expires_at: float
    stale_until: float


class OfficialBinanceClient:
    """Read-only HTTP client restricted to official *.binance.com hosts with SSRF + ETag cache."""

    def __init__(
        self,
        timeout: float = 20.0,
        max_bytes: int = MAX_RESPONSE_BYTES,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        stale_ttl: float = DEFAULT_STALE_TTL,
        negative_ttl: float = DEFAULT_NEGATIVE_TTL,
    ) -> None:
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._cache_ttl = cache_ttl
        self._stale_ttl = stale_ttl
        self._negative_ttl = negative_ttl
        self._ua_index = 0
        self._backoff_until: dict[str, float] = {}
        self._failure_count: dict[str, int] = {}
        self._http_cache: dict[str, _HttpCacheEntry] = {}
        self._neg_cache_until: dict[str, float] = {}
        # Disable automatic redirects so EVERY redirect target is host-allowlisted (SSRF guard)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    def clear_cache(self) -> None:
        self._http_cache.clear()
        self._neg_cache_until.clear()

    def _validate_url(self, url: str) -> str:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or not is_official_binance_host(host)
        ):
            raise ValueError(
                f"Blocked non-official host '{host}'. Only official HTTPS *.binance.com hosts are allowed."
            )
        return host

    def _next_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        ua = USER_AGENTS[self._ua_index % len(USER_AGENTS)]
        self._ua_index += 1
        headers = {
            "User-Agent": ua,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if extra:
            headers.update(extra)
        return headers

    def _is_backed_off(self, key: str) -> bool:
        return time.monotonic() < self._backoff_until.get(key, 0.0)

    def _record_backoff(self, key: str, status_code: int) -> None:
        fails = self._failure_count.get(key, 0) + 1
        self._failure_count[key] = fails
        delay = BACKOFF_STEPS[min(fails - 1, len(BACKOFF_STEPS) - 1)]
        self._backoff_until[key] = time.monotonic() + delay
        logger.warning(
            "Binance returned HTTP %d for %s; backing off for %ds (attempt %d)",
            status_code,
            key,
            delay,
            fails,
        )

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
            import json as _json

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
    ) -> bytes | tuple[int, bytes] | None:
        host = self._validate_url(url)
        backoff_key = f"{host}:{urlparse(url).path}"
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
                raise FetchError(f"Endpoint {backoff_key} in rate-limit backoff")
            return None

        req_headers = self._next_headers(headers)
        if method == "POST" and json_body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        if method == "GET" and not bypass_cache and cached:
            if cached.etag:
                req_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                req_headers["If-Modified-Since"] = cached.last_modified

        current_url = url
        current_params = params
        current_method = method
        current_json = json_body
        try:
            for _hop in range(MAX_REDIRECTS + 1):
                self._validate_url(current_url)
                stream_kwargs: dict[str, Any] = {
                    "params": current_params,
                    "headers": req_headers,
                }
                if current_json is not None:
                    stream_kwargs["json"] = current_json
                async with self._client.stream(
                    current_method, current_url, **stream_kwargs
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise FetchError(f"Redirect without Location from {backoff_key}")
                        next_url = urljoin(current_url, loc)
                        # Strictly validate redirect destination against official Binance hosts
                        self._validate_url(next_url)
                        current_url = next_url
                        current_params = None
                        if resp.status_code in (301, 302, 303):
                            current_method = "GET"
                            current_json = None
                        continue

                    if resp.status_code == 304 and cached is not None:
                        self._record_success(backoff_key)
                        cached.expires_at = now + self._cache_ttl
                        cached.stale_until = now + self._stale_ttl
                        return (200, cached.body) if return_status else cached.body

                    if resp.status_code in (403, 429, 503):
                        self._record_backoff(backoff_key, resp.status_code)
                        self._neg_cache_until[cache_key] = now + self._negative_ttl
                        if not bypass_cache and cached and now < cached.stale_until:
                            return (200, cached.body) if return_status else cached.body
                        if raise_on_error:
                            raise FetchError(
                                f"HTTP {resp.status_code} from {backoff_key}"
                            )
                        return None

                    resp.raise_for_status()

                    cl_header = resp.headers.get("Content-Length")
                    if cl_header and cl_header.isdigit() and int(cl_header) > self._max_bytes:
                        raise FetchError(
                            f"Response from {backoff_key} exceeds max size ({self._max_bytes} bytes)"
                        )

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > self._max_bytes:
                            raise FetchError(
                                f"Streaming response from {backoff_key} exceeded {self._max_bytes} bytes"
                            )
                        chunks.append(chunk)
                    body = b"".join(chunks)

                    if resp.status_code == 200:
                        self._record_success(backoff_key)
                        self._neg_cache_until.pop(cache_key, None)
                        self._http_cache[cache_key] = _HttpCacheEntry(
                            body=body,
                            etag=resp.headers.get("ETag"),
                            last_modified=resp.headers.get("Last-Modified"),
                            fetched_at=now,
                            expires_at=now + self._cache_ttl,
                            stale_until=now + self._stale_ttl,
                        )
                        # Keep HTTP cache bounded
                        if len(self._http_cache) > 256:
                            oldest = min(
                                self._http_cache.items(), key=lambda kv: kv[1].fetched_at
                            )[0]
                            del self._http_cache[oldest]
                    return (resp.status_code, body) if return_status else body

            raise FetchError(f"Too many redirects from {backoff_key}")
        except ValueError:
            # Host allowlist violation — always propagate so SSRF attempts are never silently swallowed
            raise
        except FetchError:
            if raise_on_error:
                raise
            return None
        except httpx.HTTPError as exc:
            logger.warning("HTTP error fetching %s: %s", backoff_key, exc)
            self._neg_cache_until[cache_key] = now + self._negative_ttl
            if not bypass_cache and cached and now < cached.stale_until:
                return (200, cached.body) if return_status else cached.body
            if raise_on_error:
                raise FetchError(f"HTTP error fetching {backoff_key}: {exc}") from exc
            return None

    async def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        import json as _json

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
        try:
            return _json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            # Never cache a failed parse as valid data
            self._http_cache.pop(self._cache_key(url, params), None)
            logger.warning("Invalid JSON from %s: %s", urlparse(url).path, exc)
            if raise_on_error:
                raise FetchError(f"Invalid JSON from {urlparse(url).path}") from exc
            return None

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
        import json as _json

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
                    f"HTTP {status_code} from POST {urlparse(url).path}"
                )
            return None
        try:
            return _json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            self._http_cache.pop(
                self._cache_key(url, None, method="POST", json_body=json_body), None
            )
            logger.warning("Invalid JSON from POST %s: %s", urlparse(url).path, exc)
            if raise_on_error:
                raise FetchError(f"Invalid JSON from POST {urlparse(url).path}") from exc
            return None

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
