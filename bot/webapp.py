"""BME Telegram Web App Backend: initData HMAC-SHA256 validation, role-checked REST APIs & static serving."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import gzip
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote

from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE
from bot.formatting import ensure_utc, format_dhaka_event_datetime
from bot.i18n import normalize_lang
from bot.services.subscription import (
    ALL_FEATURE_KEYS,
    BSC_USDT_CONTRACT,
    ChannelApplicationError,
    PaymentVerifyService,
    SubscriptionService,
    compute_days_left,
    format_dhaka_gift_date,
    format_usdt_decimal,
    format_usdt_precise,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "webapp_static"
DEFAULT_INIT_DATA_MAX_AGE_SECONDS = 86_400  # 24 hours
MAX_WEBAPP_BODY_BYTES = 32_768
STATIC_LONG_CACHE_SECONDS = 31_536_000  # 1 year immutable for version-busted assets (?v=...)
STATIC_UNVERSIONED_CACHE_SECONDS = 86_400  # 24h for unversioned static asset requests
SAFE_API_HTTP_MAX_AGE_SECONDS = 15  # Short browser/WebView cache for safe public-config APIs
SAFE_API_SERVER_TTL_SECONDS = 30.0  # Short server-side cache TTL (instantly invalidated on toggle/settings)
GZIP_MIN_BYTES = 512

_NO_CACHE_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _accepts_gzip(req_headers: dict[str, str] | None) -> bool:
    if not req_headers:
        return False
    ae = str(req_headers.get("accept-encoding") or "").lower()
    return "gzip" in ae


def _etag_matches(etag: str, req_headers: dict[str, str] | None) -> bool:
    if not etag or not req_headers:
        return False
    inm = str(req_headers.get("if-none-match") or "").strip()
    if not inm:
        return False
    if inm == "*":
        return True
    clean_target = etag.removeprefix("W/").strip()
    for part in inm.split(","):
        cand = part.strip().removeprefix("W/").strip()
        if cand == clean_target:
            return True
    return False


def _merge_vary(existing: str | None, *tokens: str) -> str:
    seen: list[str] = []
    for raw in ([existing] if existing else []) + list(tokens):
        for piece in str(raw or "").split(","):
            p = piece.strip()
            if p and all(p.lower() != s.lower() for s in seen):
                seen.append(p)
    return ", ".join(seen)


def _best_effort_diag_user_id(init_data: str) -> int | None:
    """Extract numeric Telegram user_id strictly for safe diagnostic logging (never trusted)."""
    try:
        raw = (init_data or "").strip().lstrip("?#")
        if not raw:
            return None
        if "user=" not in raw and ("%3d" in raw.lower() or "%26" in raw.lower()):
            raw = unquote(raw)
        for k, v in parse_qsl(raw, keep_blank_values=True):
            if k == "user" and v:
                obj = json.loads(v)
                if isinstance(obj, dict):
                    uid = obj.get("id")
                    if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                        return int(uid)
                break
    except Exception:  # noqa: BLE001
        return None
    return None


def validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = DEFAULT_INIT_DATA_MAX_AGE_SECONDS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Validate Telegram Web App initData using official HMAC-SHA256 verification.

    Never trusts client-supplied user_id or role; raises ValueError(reason_code) on any
    tampering or expiry using structured reason codes:
      no_init_data | bad_hash | expired_auth_date | bad_user_json | missing_user_id.
    Never logs bot_token, raw initData, or signature hashes.
    """
    raw = (init_data or "").strip().lstrip("?#")
    token = (bot_token or "").strip()
    if not raw or not token:
        raise ValueError("no_init_data")

    # Handle once-encoded initData (e.g. extracted from #tgWebAppData=... URL hash)
    if "hash=" not in raw and ("%3d" in raw.lower() or "%26" in raw.lower()):
        raw = unquote(raw)

    pairs = parse_qsl(raw, keep_blank_values=True)
    if not pairs:
        raise ValueError("no_init_data")

    data_map: dict[str, str] = {}
    received_hash = ""
    for k, v in pairs:
        if k == "hash":
            received_hash = v.strip()
        else:
            data_map[k] = v

    if not received_hash or len(received_hash) != 64:
        raise ValueError("bad_hash")

    # Official Telegram WebApp HMAC: secret_key = HMAC_SHA256("WebAppData", bot_token)
    data_check_string = "\n".join(f"{k}={data_map[k]}" for k in sorted(data_map.keys()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_hash.lower(), received_hash.lower()):
        raise ValueError("bad_hash")

    # Freshness check on auth_date (24h window + 300s clock-skew tolerance)
    auth_date_raw = data_map.get("auth_date")
    if not auth_date_raw or not auth_date_raw.isdigit():
        raise ValueError("expired_auth_date")
    auth_ts = int(auth_date_raw)
    cur_ts = float(now_ts) if now_ts is not None else time.time()
    if max_age_seconds > 0 and (cur_ts - auth_ts) > max_age_seconds:
        raise ValueError("expired_auth_date")
    if (auth_ts - cur_ts) > 300:
        raise ValueError("expired_auth_date")

    user_raw = data_map.get("user")
    if not user_raw:
        raise ValueError("bad_user_json")
    try:
        user_obj = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("bad_user_json") from exc
    if not isinstance(user_obj, dict):
        raise ValueError("bad_user_json")
    raw_uid = user_obj.get("id")
    if isinstance(raw_uid, bool) or not isinstance(raw_uid, int) or raw_uid <= 0:
        raise ValueError("missing_user_id")

    return {
        "user_id": int(raw_uid),
        "username": str(user_obj.get("username") or "").strip() or None,
        "first_name": str(user_obj.get("first_name") or "").strip(),
        "last_name": str(user_obj.get("last_name") or "").strip(),
        "language_code": str(user_obj.get("language_code") or "").strip().lower(),
        "auth_date": auth_ts,
    }


def _iso_or_none(dt: Any) -> str | None:
    if isinstance(dt, datetime):
        return ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _json_response(
    status: int,
    reason: str,
    payload: dict[str, Any],
    *,
    req_headers: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, str, bytes, dict[str, str]]:
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    hdrs = dict(_NO_CACHE_SECURITY_HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    if len(body) >= GZIP_MIN_BYTES and _accepts_gzip(req_headers):
        body = gzip.compress(body, compresslevel=6)
        hdrs["Content-Encoding"] = "gzip"
        hdrs["Vary"] = _merge_vary(hdrs.get("Vary"), "Accept-Encoding")
    return (
        status,
        reason,
        "application/json; charset=utf-8",
        body,
        hdrs,
    )


class WebAppRouter:
    """Serves /webapp frontend + role-protected /api/webapp/* JSON endpoints via HealthServer."""

    def __init__(
        self,
        *,
        db: Any,
        bot_token: str,
        owner_telegram_id: int,
        subscription_service: SubscriptionService,
        payment_verifier: PaymentVerifyService,
        static_dir: Path | None = None,
        advisor_engine: Any | None = None,
        market_data: Any | None = None,
        gemini: Any | None = None,
    ) -> None:
        self.db = db
        self.bot_token = bot_token
        self.owner_telegram_id = int(owner_telegram_id)
        self.subs = subscription_service
        self.verifier = payment_verifier
        self.static_dir = static_dir or STATIC_DIR
        self.advisor_engine = advisor_engine
        self.market_data = market_data
        self.gemini = gemini
        self._html_cache: tuple[int, str, bytes, bytes, str] | None = None
        self._logo_cache: tuple[int, bytes, str] | None = None
        # Short-lived server cache for safe non-sensitive public APIs only: key -> (epoch, ts, raw_bytes, gz_bytes, etag)
        self._safe_api_cache: dict[str, tuple[int, float, bytes, bytes, str]] = {}
        # Bounded HMAC-validated initData cache (<=120s, never exceeds auth_date expiry, max 2048 entries)
        self._auth_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def invalidate_api_cache(self) -> None:
        """Immediately clear short-lived safe API caches (called on every toggle/settings/plan mutation)."""
        self._safe_api_cache.clear()

    def _get_or_build_advisor_engine(self) -> Any:
        if self.advisor_engine is not None:
            return self.advisor_engine
        from bot.services.advisor_engine import AdvisorEngine

        self.advisor_engine = AdvisorEngine(
            db=self.db,
            gemini=self.gemini,
            market_data=self.market_data,
            subscription_service=self.subs,
            owner_telegram_id=self.owner_telegram_id,
        )
        return self.advisor_engine

    def _get_cached_html(self) -> tuple[bytes, bytes, str] | None:
        """Load, version-bust asset URLs, gzip-compress, and ETag-tag index.html in RAM."""
        html_file = self.static_dir / "index.html"
        if not html_file.exists():
            return None
        mtime_ns = html_file.stat().st_mtime_ns
        if (
            self._html_cache is not None
            and self._html_cache[0] == mtime_ns
            and self._html_cache[1] == BOT_VERSION
        ):
            _, _, raw_b, gz_b, etag = self._html_cache
            return raw_b, gz_b, etag
        text = html_file.read_text(encoding="utf-8")
        # Version-bust static asset URLs dynamically on every deploy
        ver_qs = f"/webapp/bme_logo.png?v={BOT_VERSION}"
        rendered = text.replace('"/webapp/bme_logo.png"', f'"{ver_qs}"').replace(
            "__BME_ASSET_VERSION__", BOT_VERSION
        )
        raw_b = rendered.encode("utf-8")
        gz_b = gzip.compress(raw_b, compresslevel=6)
        digest = hashlib.sha256(raw_b).hexdigest()[:12]
        etag = f'"bme-html-{BOT_VERSION}-{digest}"'
        self._html_cache = (mtime_ns, BOT_VERSION, raw_b, gz_b, etag)
        return raw_b, gz_b, etag

    def _get_cached_logo(self) -> tuple[bytes, str] | None:
        """Load & cache transparent BME logo PNG bytes + strong ETag in RAM."""
        logo_file = self.static_dir / "bme_logo.png"
        if not logo_file.exists():
            return None
        mtime_ns = logo_file.stat().st_mtime_ns
        if self._logo_cache is not None and self._logo_cache[0] == mtime_ns:
            return self._logo_cache[1], self._logo_cache[2]
        raw_b = logo_file.read_bytes()
        digest = hashlib.sha256(raw_b).hexdigest()[:12]
        etag = f'"bme-logo-{digest}"'
        self._logo_cache = (mtime_ns, raw_b, etag)
        return raw_b, etag

    def _safe_cached_json_response(
        self,
        cache_key: str,
        payload_builder_result: dict[str, Any] | None,
        *,
        req_headers: dict[str, str],
    ) -> tuple[int, str, str, bytes, dict[str, str]] | None:
        """Serve a short-cached safe API response with ETag/304 & gzip; None on cache miss."""
        epoch = int(getattr(self.subs, "cache_epoch", 1))
        now_m = time.monotonic()
        hit = self._safe_api_cache.get(cache_key)
        if hit is not None and hit[0] == epoch and (now_m - hit[1]) < SAFE_API_SERVER_TTL_SECONDS:
            _, _, raw_b, gz_b, etag = hit
        elif payload_builder_result is not None:
            raw_b = json.dumps(payload_builder_result, separators=(",", ":"), default=str).encode("utf-8")
            gz_b = gzip.compress(raw_b, compresslevel=6) if len(raw_b) >= GZIP_MIN_BYTES else raw_b
            digest = hashlib.sha256(raw_b).hexdigest()[:12]
            etag = f'"bme-{cache_key}-{epoch}-{digest}"'
            self._safe_api_cache[cache_key] = (epoch, now_m, raw_b, gz_b, etag)
        else:
            return None

        base_hdrs = {
            "Cache-Control": f"private, max-age={SAFE_API_HTTP_MAX_AGE_SECONDS}, must-revalidate",
            "ETag": etag,
            "Vary": "X-Telegram-Init-Data, Accept-Encoding",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if _etag_matches(etag, req_headers):
            return (304, "Not Modified", "application/json; charset=utf-8", b"", base_hdrs)
        if len(raw_b) >= GZIP_MIN_BYTES and _accepts_gzip(req_headers):
            base_hdrs["Content-Encoding"] = "gzip"
            return (200, "OK", "application/json; charset=utf-8", gz_b, base_hdrs)
        return (200, "OK", "application/json; charset=utf-8", raw_b, base_hdrs)

    async def _resolve_role(self, user_id: int) -> str:
        uid = int(user_id)
        if uid == self.owner_telegram_id:
            return "owner"
        cache = getattr(self.subs, "cache", None)
        admin_epoch = int(getattr(self.db, "_admin_cache_epoch", 0) or 0)
        if cache is not None and hasattr(cache, "get_admin_role"):
            hit, c_role = cache.get_admin_role(uid, epoch=admin_epoch)
            if hit and c_role in ("owner", "admin", "public"):
                return str(c_role)
        if hasattr(self.db, "get_admin"):
            adm = await self.db.get_admin(uid)
            role = "public"
            if isinstance(adm, dict) and adm.get("role") in ("owner", "admin"):
                role = str(adm["role"])
            if cache is not None and hasattr(cache, "set_admin_role"):
                cache.set_admin_role(uid, role, epoch=admin_epoch)
            return role
        return "public"

    async def _authenticate(
        self, headers: dict[str, str], payload: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str]:
        init_data = headers.get("x-telegram-init-data") or ""
        if not init_data and isinstance(payload, dict):
            init_data = str(payload.get("init_data") or payload.get("initData") or "")
        tg_auth: dict[str, Any] | None = None
        tok_key = ""
        if init_data:
            tok_key = hashlib.sha256(init_data.encode("utf-8", errors="ignore")).hexdigest()
            cached = self._auth_cache.get(tok_key)
            now_wall = time.time()
            if cached is not None:
                exp_wall, cached_auth = cached
                if now_wall < exp_wall:
                    self._auth_cache.move_to_end(tok_key)
                    tg_auth = cached_auth
                else:
                    self._auth_cache.pop(tok_key, None)
        if tg_auth is None:
            tg_auth = validate_telegram_init_data(init_data, self.bot_token)
            if tok_key:
                auth_date = int(tg_auth.get("auth_date") or 0)
                exp_wall = min(
                    time.time() + 120.0,
                    float(auth_date + DEFAULT_INIT_DATA_MAX_AGE_SECONDS) if auth_date > 0 else (time.time() + 60.0),
                )
                if len(self._auth_cache) >= 2048:
                    self._auth_cache.popitem(last=False)
                self._auth_cache[tok_key] = (exp_wall, tg_auth)
        uid = tg_auth["user_id"]
        role = await self._resolve_role(uid)
        return tg_auth, role

    def _serialize_subscription(
        self, sub: dict[str, Any] | None, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        if not sub:
            return {
                "active": False,
                "status": "none",
                "plan": None,
                "unlimited": False,
                "days_left": 0,
                "total_days": 0,
                "starts_at": None,
                "starts_dhaka_en": None,
                "starts_dhaka_bn": None,
                "expires_at": None,
                "expires_dhaka_en": None,
                "expires_dhaka_bn": None,
                "source": None,
            }
        starts = sub.get("starts_at")
        exp = sub.get("expires_at")
        is_unlim = bool(sub.get("unlimited"))
        is_active = sub.get("status") == "active" and (
            is_unlim or (isinstance(exp, datetime) and ensure_utc(exp) > now_dt)
        )
        total_days = 0
        if isinstance(starts, datetime) and isinstance(exp, datetime):
            diff_d = int(round((ensure_utc(exp) - ensure_utc(starts)).total_seconds() / 86400.0))
            total_days = max(1, diff_d)
        return {
            "active": is_active,
            "status": "active" if is_active else (sub.get("status") or "expired"),
            "plan": sub.get("plan"),
            "unlimited": is_unlim,
            "days_left": None if is_unlim else compute_days_left(sub, now_utc=now_dt),
            "total_days": None if is_unlim else total_days,
            "starts_at": _iso_or_none(starts),
            "starts_dhaka_en": format_dhaka_event_datetime(starts, "en") if isinstance(starts, datetime) else None,
            "starts_dhaka_bn": format_dhaka_event_datetime(starts, "bn") if isinstance(starts, datetime) else None,
            "expires_at": _iso_or_none(exp),
            "expires_dhaka_en": format_dhaka_event_datetime(exp, "en") if isinstance(exp, datetime) else None,
            "expires_dhaka_bn": format_dhaka_event_datetime(exp, "bn") if isinstance(exp, datetime) else None,
            "source": sub.get("source"),
        }

    async def _build_user_bootstrap(self, tg_auth: dict[str, Any], role: str) -> dict[str, Any]:
        uid = tg_auth["user_id"]
        cache = getattr(self.subs, "cache", None)

        async def _load_user_row() -> Any:
            u_row = None
            if cache is not None and hasattr(cache, "get_user"):
                hit, cu = cache.get_user(uid)
                if hit and cu is not None:
                    u_row = cu
            if u_row is None and hasattr(self.db, "get_user"):
                u_row = await self.db.get_user(uid)
                if u_row is not None and cache is not None and hasattr(cache, "set_user"):
                    cache.set_user(uid, u_row)
            if hasattr(self.db, "upsert_user") and (
                u_row is None
                or (tg_auth.get("first_name") and not u_row.get("first_name"))
                or (tg_auth.get("last_name") and not u_row.get("last_name"))
                or (tg_auth.get("username") and not u_row.get("username"))
            ):
                try:
                    u_row = await self.db.upsert_user(
                        uid,
                        tg_auth.get("username"),
                        first_name=tg_auth.get("first_name"),
                        last_name=tg_auth.get("last_name"),
                    )
                except TypeError:
                    u_row = await self.db.upsert_user(uid, tg_auth.get("username"))
                if u_row is not None and cache is not None and hasattr(cache, "set_user"):
                    cache.set_user(uid, u_row)
            elif u_row is not None and hasattr(self.db, "touch_user_last_seen_async"):
                self.db.touch_user_last_seen_async(uid)
            return u_row

        async def _load_controlled() -> list[dict[str, Any]]:
            if not hasattr(self.subs, "get_controlled_features_status"):
                return []
            return [
                {
                    "key": item["key"],
                    "name_en": item["name_en"],
                    "name_bn": item["name_bn"],
                    "kind": item["kind"],
                    "is_free": item["is_free"],
                    "effective_free": item["effective_free"],
                    "status": item["status"],
                }
                for item in await self.subs.get_controlled_features_status()
            ]

        async def _load_checkout() -> list[dict[str, Any]]:
            if not hasattr(self.subs, "get_checkout_premium_features"):
                return []
            return await self.subs.get_checkout_premium_features()

        async def _load_app() -> dict[str, Any] | None:
            if not hasattr(self.db, "get_latest_channel_admin_application_for_user"):
                return None
            return await self.db.get_latest_channel_admin_application_for_user(uid)

        u_row, sub, cfg, flags, controlled_features_public, checkout_features, app_row = await asyncio.gather(
            _load_user_row(),
            self.subs.get_subscription(uid, bypass_cache=False),
            self.subs.get_settings(),
            self.subs.get_feature_flags(),
            _load_controlled(),
            _load_checkout(),
            _load_app(),
        )
        lang = normalize_lang(
            (u_row or {}).get("language")
            or ("bn" if (tg_auth.get("language_code") or "").startswith("bn") else "en")
        )
        if app_row and app_row.get("released_at") is not None:
            app_row = None
        fee_dec = cfg["monthly_fee_decimal"]
        plans = [
            {
                "id": "monthly",
                "months": 1,
                "days": 30,
                "amount_usdt": format_usdt_decimal(fee_dec) if fee_dec is not None else None,
            },
            {
                "id": "quarterly",
                "months": 3,
                "days": 90,
                "amount_usdt": format_usdt_decimal(fee_dec * 3) if fee_dec is not None else None,
            },
            {
                "id": "biannual",
                "months": 6,
                "days": 180,
                "amount_usdt": format_usdt_decimal(fee_dec * 6) if fee_dec is not None else None,
            },
            {
                "id": "yearly",
                "months": 12,
                "days": 365,
                "amount_usdt": format_usdt_decimal(fee_dec * 12) if fee_dec is not None else None,
            },
        ]
        return {
            "ok": True,
            "version": BOT_VERSION,
            "build_date": WEBAPP_BUILD_DATE,
            "cache_epoch": int(getattr(self.subs, "cache_epoch", 1)),
            "user": {
                "user_id": uid,
                "username": tg_auth.get("username") or (u_row or {}).get("username"),
                "first_name": tg_auth.get("first_name") or "",
                "last_name": tg_auth.get("last_name") or "",
                "language": lang,
                "role": role,
            },
            "premium_enabled": self.subs.premium_enabled,
            "subscription": self._serialize_subscription(sub),
            "plans": plans,
            "custom_plans": cfg.get("custom_plans") or [],
            "public_config": {
                "monthly_fee_usdt": cfg["monthly_fee_usdt"],
                "payment_wallet": cfg["payment_wallet"],
                "usdt_contract": BSC_USDT_CONTRACT,
                "network": "BSC (BEP-20)",
                "min_months": cfg["min_months"],
                "max_months": cfg["max_months"],
                "min_channel_subs": cfg["min_channel_subs"],
                "support_usernames": cfg["support_usernames"],
                "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                "channel_admins_free_enabled": bool(cfg.get("channel_admins_free_enabled", True)),
                "free_trial_enabled": bool(cfg.get("free_trial_enabled", False)),
            },
            "feature_flags": flags,
            "controlled_features": controlled_features_public,
            "checkout_features": checkout_features,
            "channel_application": (
                {
                    "id": str(app_row["id"]),
                    "username": app_row["username"],
                    "channel_link": app_row["channel_link"],
                    "subs": int(app_row["subs"]),
                    "status": app_row["status"],
                    "review_note": app_row.get("review_note"),
                    "created_at": _iso_or_none(app_row.get("created_at")),
                }
                if app_row
                else None
            ),
        }

    async def handle(
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body_bytes: bytes,
    ) -> tuple[int, str, str, bytes, dict[str, str]]:
        """Dispatch /webapp static pages and /api/webapp/* JSON routes."""
        m = method.upper()
        clean_path = path.rstrip("/") or "/"

        # 1. Static Telegram Web App shell & version-busted assets (fast RAM cache + ETag/304 + gzip)
        if clean_path in ("/webapp", "/webapp/index.html"):
            if m not in ("GET", "HEAD"):
                return _json_response(405, "Method Not Allowed", {"error": "method_not_allowed"})
            cached_html = self._get_cached_html()
            if cached_html is None:
                return _json_response(404, "Not Found", {"error": "webapp_not_found"})
            raw_b, gz_b, etag = cached_html
            html_hdrs = {
                "Cache-Control": "no-cache, must-revalidate",
                "ETag": etag,
                "Vary": "Accept-Encoding",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
            if _etag_matches(etag, headers):
                return (304, "Not Modified", "text/html; charset=utf-8", b"", html_hdrs)
            if _accepts_gzip(headers):
                html_hdrs["Content-Encoding"] = "gzip"
                return (200, "OK", "text/html; charset=utf-8", gz_b, html_hdrs)
            return (200, "OK", "text/html; charset=utf-8", raw_b, html_hdrs)

        if clean_path in ("/webapp/logo.png", "/webapp/bme_logo.png"):
            if m not in ("GET", "HEAD"):
                return _json_response(405, "Method Not Allowed", {"error": "method_not_allowed"})
            cached_logo = self._get_cached_logo()
            if cached_logo is None:
                return _json_response(404, "Not Found", {"error": "asset_not_found"})
            raw_b, etag = cached_logo
            qs_map = dict(parse_qsl(query, keep_blank_values=True))
            has_ver = bool((qs_map.get("v") or "").strip())
            cc_val = (
                f"public, max-age={STATIC_LONG_CACHE_SECONDS}, immutable"
                if has_ver
                else f"public, max-age={STATIC_UNVERSIONED_CACHE_SECONDS}"
            )
            logo_hdrs = {
                "Cache-Control": cc_val,
                "ETag": etag,
                "X-Content-Type-Options": "nosniff",
            }
            if _etag_matches(etag, headers):
                return (304, "Not Modified", "image/png", b"", logo_hdrs)
            return (200, "OK", "image/png", raw_b, logo_hdrs)

        if not (clean_path == "/api/me" or clean_path.startswith("/api/webapp")):
            return _json_response(404, "Not Found", {"error": "not_found"})

        payload: dict[str, Any] = {}
        if body_bytes:
            try:
                parsed = json.loads(body_bytes.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
            except (UnicodeDecodeError, json.JSONDecodeError):
                return _json_response(400, "Bad Request", {"ok": False, "error": "invalid_json"})

        # Authenticate EVERY /api/me & /api/webapp/* endpoint via Telegram initData HMAC-SHA256
        qs_map = dict(parse_qsl(query, keep_blank_values=True))
        if not payload and qs_map.get("init_data"):
            payload = {"init_data": qs_map.get("init_data")}
        raw_init_for_diag = headers.get("x-telegram-init-data") or str(
            payload.get("init_data") or payload.get("initData") or ""
        )
        try:
            tg_auth, role = await self._authenticate(headers, payload)
        except ValueError as exc:
            reason_code = str(exc) or "bad_hash"
            diag_uid = _best_effort_diag_user_id(raw_init_for_diag)
            # Structured auth log — NEVER logs BOT_TOKEN, raw initData, or signature hash!
            logger.warning(
                "WebApp auth reason=%s user_id=%s role=none path=%s",
                reason_code,
                diag_uid,
                clean_path,
            )
            return _json_response(
                401,
                "Unauthorized",
                {"ok": False, "error": reason_code, "reason": reason_code},
            )

        uid = tg_auth["user_id"]
        logger.info(
            "WebApp auth reason=ok user_id=%s role=%s path=%s",
            uid,
            role,
            clean_path,
        )

        # 2. Public authenticated user endpoints (/api/me, /api/webapp/me, /api/webapp/auth, /api/webapp/status)
        # STRICT NO-CACHE: contains user auth, role, and live subscription state
        if clean_path in ("/api/me", "/api/webapp/me", "/api/webapp/auth", "/api/webapp/status"):
            if m not in ("GET", "POST"):
                return _json_response(405, "Method Not Allowed", {"ok": False, "error": "method_not_allowed"})
            try:
                return _json_response(
                    200, "OK", await self._build_user_bootstrap(tg_auth, role), req_headers=headers
                )
            except Exception as exc:  # noqa: BLE001
                err_low = str(exc).lower()
                if "does not exist" in err_low or "undefinedtable" in type(exc).__name__.lower():
                    logger.error("WebApp bootstrap failed: premium DB tables missing (re-run db/schema.sql)")
                    return _json_response(503, "Service Unavailable", {"ok": False, "error": "schema_not_migrated"})
                logger.warning("WebApp bootstrap error: %s", type(exc).__name__)
                return _json_response(500, "Internal Server Error", {"ok": False, "error": "bootstrap_error"})

        # Safe short-cached API endpoints (non-sensitive feature/catalog config; instant invalidation on toggle/settings)
        if clean_path == "/api/webapp/checkout-features" and m == "GET":
            cached_resp = self._safe_cached_json_response("checkout-features", None, req_headers=headers)
            if cached_resp is not None:
                return cached_resp
            cfg = await self.subs.get_settings()
            checkout_features = (
                await self.subs.get_checkout_premium_features()
                if hasattr(self.subs, "get_checkout_premium_features")
                else []
            )
            payload_cf = {
                "ok": True,
                "version": BOT_VERSION,
                "cache_epoch": int(getattr(self.subs, "cache_epoch", 1)),
                "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                "checkout_features": checkout_features,
            }
            resp = self._safe_cached_json_response("checkout-features", payload_cf, req_headers=headers)
            assert resp is not None
            return resp

        if clean_path == "/api/webapp/public-catalog" and m == "GET":
            cached_resp = self._safe_cached_json_response("public-catalog", None, req_headers=headers)
            if cached_resp is not None:
                return cached_resp
            cfg = await self.subs.get_settings()
            checkout_features = (
                await self.subs.get_checkout_premium_features()
                if hasattr(self.subs, "get_checkout_premium_features")
                else []
            )
            fee_dec = cfg["monthly_fee_decimal"]
            plans = [
                {"id": "monthly", "months": 1, "days": 30, "amount_usdt": format_usdt_decimal(fee_dec) if fee_dec is not None else None},
                {"id": "quarterly", "months": 3, "days": 90, "amount_usdt": format_usdt_decimal(fee_dec * 3) if fee_dec is not None else None},
                {"id": "biannual", "months": 6, "days": 180, "amount_usdt": format_usdt_decimal(fee_dec * 6) if fee_dec is not None else None},
                {"id": "yearly", "months": 12, "days": 365, "amount_usdt": format_usdt_decimal(fee_dec * 12) if fee_dec is not None else None},
            ]
            payload_cat = {
                "ok": True,
                "version": BOT_VERSION,
                "build_date": WEBAPP_BUILD_DATE,
                "cache_epoch": int(getattr(self.subs, "cache_epoch", 1)),
                "plans": plans,
                "custom_plans": cfg.get("custom_plans") or [],
                "public_config": {
                    "monthly_fee_usdt": cfg["monthly_fee_usdt"],
                    "min_months": cfg["min_months"],
                    "max_months": cfg["max_months"],
                    "min_channel_subs": cfg["min_channel_subs"],
                    "support_usernames": cfg["support_usernames"],
                    "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                    "channel_admins_free_enabled": bool(cfg.get("channel_admins_free_enabled", True)),
                    "free_trial_enabled": bool(cfg.get("free_trial_enabled", False)),
                },
                "checkout_features": checkout_features,
            }
            resp = self._safe_cached_json_response("public-catalog", payload_cat, req_headers=headers)
            assert resp is not None
            return resp

        if clean_path == "/api/webapp/quote" and m == "POST":
            try:
                months_val = payload.get("months")
                days_val = payload.get("days")
                plan_id_val = str(payload.get("plan_id") or "").strip() or None
                q = await self.subs.quote_subscription(
                    months=int(months_val) if months_val is not None else None,
                    days=int(days_val) if days_val is not None else None,
                    plan_id=plan_id_val,
                )
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "plan": q["plan"],
                        "plan_id": q.get("plan_id"),
                        "months": q["months"],
                        "days": q["days"],
                        "monthly_fee_usdt": q["monthly_fee_usdt"],
                        "required_amount_usdt": q["required_amount_usdt"],
                    },
                )
            except (ValueError, TypeError) as exc:
                return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

        if clean_path == "/api/webapp/payment/verify" and m == "POST":
            months_val = payload.get("months")
            days_val = payload.get("days")
            plan_id_val = str(payload.get("plan_id") or "").strip() or None
            try:
                m_int = int(months_val) if months_val is not None else None
                d_int = int(days_val) if days_val is not None else None
            except (TypeError, ValueError):
                return _json_response(400, "Bad Request", {"ok": False, "error": "invalid_duration"})
            outcome = await self.verifier.verify_and_activate(
                user_id=uid,
                sender_wallet=str(payload.get("sender_wallet") or ""),
                tx_hash=str(payload.get("tx_hash") or ""),
                months=m_int,
                days=d_int,
                plan_id=plan_id_val,
            )
            status_code = (
                200
                if outcome.ok
                else (
                    429
                    if outcome.code == "rate_limited"
                    else (409 if outcome.code == "verification_in_progress" else 400)
                )
            )
            reason = (
                "OK"
                if outcome.ok
                else (
                    "Too Many Requests"
                    if status_code == 429
                    else ("Conflict" if status_code == 409 else "Bad Request")
                )
            )
            return _json_response(
                status_code,
                reason,
                {
                    "ok": outcome.ok,
                    "code": outcome.code,
                    "message_en": outcome.message_en,
                    "message_bn": outcome.message_bn,
                    "required_amount": format_usdt_precise(outcome.required_amount) if outcome.required_amount is not None else None,
                    "received_amount": format_usdt_precise(outcome.received_amount) if outcome.received_amount is not None else None,
                    "short_by": format_usdt_precise(outcome.short_by) if outcome.short_by is not None else None,
                    "overpaid_by": format_usdt_precise(outcome.overpaid_by) if outcome.overpaid_by else None,
                    "days_granted": outcome.days_granted,
                    "subscription": self._serialize_subscription(outcome.subscription) if outcome.subscription else None,
                },
            )

        if clean_path == "/api/webapp/channel-admin/apply" and m == "POST":
            try:
                # Contact Telegram username is REQUIRED from the form (never silently fallback to tg_auth!)
                raw_contact = payload.get("contact_username")
                if raw_contact is None:
                    raw_contact = payload.get("username")
                app_row = await self.subs.submit_channel_admin_application(
                    user_id=uid,
                    username=str(tg_auth.get("username") or ""),
                    contact_username=str(raw_contact or ""),
                    channel_link=str(payload.get("channel_link") or ""),
                )
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "application": {
                            "id": str(app_row["id"]),
                            "username": app_row["username"],
                            "channel_link": app_row["channel_link"],
                            "canonical_channel_key": app_row.get("canonical_channel_key"),
                            "subs": int(app_row["subs"]),
                            "member_count_at_submit": int(app_row.get("member_count_at_submit") or app_row["subs"]),
                            "status": app_row["status"],
                        },
                    },
                )
            except ChannelApplicationError as exc:
                sc = 429 if exc.code == "rate_limited" else (409 if exc.code == "channel_already_used" else 400)
                rsn = "Too Many Requests" if sc == 429 else ("Conflict" if sc == 409 else "Bad Request")
                return _json_response(
                    sc,
                    rsn,
                    {
                        "ok": False,
                        "error": exc.code,
                        "message_en": exc.message_en,
                        "message_bn": exc.message_bn,
                        **exc.extra,
                    },
                )
            except (ValueError, TypeError) as exc:
                return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

        # BME Advisor WebApp endpoints (STRICTLY Premium-only on WebApp)
        if clean_path == "/api/webapp/advisor/session" and m in ("GET", "POST"):
            try:
                eng = self._get_or_build_advisor_engine()
                is_prem = await eng.is_premium_user(uid, role)
                if not is_prem:
                    return _json_response(403, "Forbidden", {"ok": False, "error": "premium_required"})
                sess_id = str(payload.get("session_id") or qs_map.get("session_id") or "").strip() or None
                bundle = await eng.get_session_bundle(uid, surface="webapp", session_id=sess_id)
                return _json_response(200, "OK", {"ok": True, **bundle}, req_headers=headers)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WebApp advisor/session failed: %s: %s", type(exc).__name__, exc)
                err_low = str(exc).lower()
                is_schema = "does not exist" in err_low or "undefinedtable" in type(exc).__name__.lower()
                return _json_response(
                    503 if is_schema else 500,
                    "Service Unavailable" if is_schema else "Internal Server Error",
                    {
                        "ok": False,
                        "kind": "error",
                        "error": "schema_not_migrated" if is_schema else "advisor_session_error",
                        "title": "BME Advisor",
                        "body_text": "Advisor database tables are not ready yet — please try again shortly.",
                    },
                    req_headers=headers,
                )

        if clean_path == "/api/webapp/advisor/message" and m == "POST":
            eng = self._get_or_build_advisor_engine()
            is_prem = await eng.is_premium_user(uid, role)
            if not is_prem:
                return _json_response(403, "Forbidden", {"ok": False, "error": "premium_required"})
            sess_id = str(payload.get("session_id") or "").strip() or None
            try:
                if payload.get("non_text"):
                    resp = await eng.handle_non_text_input(uid, surface="webapp")
                else:
                    resp = await eng.process_message(
                        user_id=uid,
                        text=str(payload.get("text") or ""),
                        surface="webapp",
                        session_id=sess_id,
                        is_recommended=bool(payload.get("is_recommended")),
                    )
                out = resp.to_webapp_dict()
                if out.get("chart") and out["chart"].get("token_id"):
                    tid = str(out["chart"]["token_id"])
                    iv = str(out["chart"].get("interval") or "1h")
                    out["chart"]["chart_url"] = f"/api/webapp/advisor/chart?token_id={tid}&interval={iv}&download=0"
                    out["chart"]["download_url"] = f"/api/webapp/advisor/chart?token_id={tid}&interval={iv}&download=1"
                return _json_response(200, "OK", out, req_headers=headers)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WebApp advisor/message failed: %s: %s", type(exc).__name__, exc)
                err_low = str(exc).lower()
                is_schema = "does not exist" in err_low or "undefinedtable" in type(exc).__name__.lower()
                return _json_response(
                    503 if is_schema else 500,
                    "Service Unavailable" if is_schema else "Internal Server Error",
                    {
                        "ok": False,
                        "kind": "error",
                        "error": "schema_not_migrated" if is_schema else "advisor_error",
                        "title": "BME Advisor",
                        "body_text": (
                            "Advisor hit a temporary error processing your question — please try again."
                        ),
                    },
                    req_headers=headers,
                )

        if clean_path == "/api/webapp/advisor/clarify" and m == "POST":
            try:
                eng = self._get_or_build_advisor_engine()
                if not await eng.is_premium_user(uid, role):
                    return _json_response(403, "Forbidden", {"ok": False, "error": "premium_required"})
                resp = await eng.resolve_clarification(
                    user_id=uid,
                    token=str(payload.get("token") or ""),
                    choice_index=int(payload.get("choice_index") or 0),
                    surface="webapp",
                )
                out = resp.to_webapp_dict()
                if out.get("chart") and out["chart"].get("token_id"):
                    tid = str(out["chart"]["token_id"])
                    iv = str(out["chart"].get("interval") or "1h")
                    out["chart"]["chart_url"] = f"/api/webapp/advisor/chart?token_id={tid}&interval={iv}&download=0"
                    out["chart"]["download_url"] = f"/api/webapp/advisor/chart?token_id={tid}&interval={iv}&download=1"
                return _json_response(200, "OK", out, req_headers=headers)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WebApp advisor/clarify failed: %s: %s", type(exc).__name__, exc)
                return _json_response(
                    500,
                    "Internal Server Error",
                    {
                        "ok": False,
                        "kind": "error",
                        "error": "advisor_clarify_error",
                        "title": "BME Advisor",
                        "body_text": "Could not resolve that option right now — please ask again.",
                    },
                    req_headers=headers,
                )

        if clean_path == "/api/webapp/advisor/confirm" and m == "POST":
            try:
                eng = self._get_or_build_advisor_engine()
                if not await eng.is_premium_user(uid, role):
                    return _json_response(403, "Forbidden", {"ok": False, "error": "premium_required"})
                resp = await eng.resolve_confirmation(
                    user_id=uid,
                    token=str(payload.get("token") or ""),
                    confirmed=bool(payload.get("confirmed", False)),
                    surface="webapp",
                )
                return _json_response(200, "OK", resp.to_webapp_dict(), req_headers=headers)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WebApp advisor/confirm failed: %s: %s", type(exc).__name__, exc)
                return _json_response(
                    500,
                    "Internal Server Error",
                    {
                        "ok": False,
                        "kind": "error",
                        "error": "advisor_confirm_error",
                        "title": "BME Advisor",
                        "body_text": "Could not confirm that action right now — please try again.",
                    },
                    req_headers=headers,
                )

        if clean_path == "/api/webapp/advisor/close" and m == "POST":
            try:
                eng = self._get_or_build_advisor_engine()
                sess_id = str(payload.get("session_id") or "").strip() or None
                deleted = await eng.close_session(uid, session_id=sess_id)
                return _json_response(200, "OK", {"ok": True, "deleted": int(deleted)})
            except Exception as exc:  # noqa: BLE001
                logger.warning("WebApp advisor/close failed: %s: %s", type(exc).__name__, exc)
                return _json_response(200, "OK", {"ok": True, "deleted": 0})

        if clean_path == "/api/webapp/advisor/chart" and m in ("GET", "HEAD"):
            eng = self._get_or_build_advisor_engine()
            if not await eng.is_premium_user(uid, role):
                return _json_response(403, "Forbidden", {"ok": False, "error": "premium_required"})
            md = self.market_data or getattr(eng, "market_data", None)
            if md is None:
                return _json_response(503, "Service Unavailable", {"ok": False, "error": "market_data_unavailable"})
            token_id = str(qs_map.get("token_id") or "").strip()
            iv = str(qs_map.get("interval") or "1h").lower()
            if iv not in ("15m", "1h", "4h", "1d"):
                iv = "1h"
            tk, _, _ = await md.get_token_by_id(token_id)
            if tk is None and token_id:
                sr = await md.search_tokens_unified(token_id, feature="tools_chart", limit=1)
                tk = sr.matches[0] if sr.matches else None
            if tk is None:
                return _json_response(404, "Not Found", {"ok": False, "error": "token_not_found"})
            png_bytes, _, _, _ = await md.get_chart_png(tk, iv)
            if not png_bytes:
                return _json_response(404, "Not Found", {"ok": False, "error": "chart_unavailable"})
            sym = re.sub(r"[^a-zA-Z0-9_-]", "", str(tk.get("symbol") or "token")).lower()
            disp = "attachment" if str(qs_map.get("download") or "") == "1" else "inline"
            hdrs = {
                "Cache-Control": "no-store",
                "Content-Disposition": f'{disp}; filename="bme-chart-{sym}-{iv}.png"',
                "X-Content-Type-Options": "nosniff",
            }
            return (200, "OK", "image/png", b"" if m == "HEAD" else bytes(png_bytes), hdrs)

        # 3. Admin & Owner endpoints (STRICT server-side role verification)
        if clean_path.startswith("/api/webapp/admin"):
            if role not in ("owner", "admin"):
                return _json_response(403, "Forbidden", {"ok": False, "error": "admin_required"})

            if clean_path == "/api/webapp/admin/overview" and m == "GET":
                now_dt = datetime.now(timezone.utc)
                subs_list = await self.db.list_subscriptions(limit=500)
                active_rows = [
                    s
                    for s in subs_list
                    if s.get("status") == "active"
                    and (
                        s.get("unlimited")
                        or (isinstance(s.get("expires_at"), datetime) and ensure_utc(s["expires_at"]) > now_dt)
                    )
                ]
                unlim_count = sum(1 for s in active_rows if s.get("unlimited"))
                expiring_soon = sum(
                    1
                    for s in active_rows
                    if not s.get("unlimited")
                    and (compute_days_left(s, now_utc=now_dt) or 0) <= 2
                )
                apps = await self.db.list_channel_admin_applications(limit=100)
                pending_apps = [a for a in apps if a.get("status") == "pending"]
                payments = await self.db.list_recent_payments(limit=30)
                rev_stats = (
                    await self.db.get_payment_revenue_stats(now_utc=now_dt)
                    if hasattr(self.db, "get_payment_revenue_stats")
                    else {"total_revenue_usdt": "0.00", "revenue_last_7_days": []}
                )
                user_stats = (
                    await self.db.get_user_stats()
                    if hasattr(self.db, "get_user_stats")
                    else {"total_users": 0}
                )
                total_bot_users = int(user_stats.get("total_users", 0))
                cfg = await self.subs.get_settings(bypass_cache=True)
                flags = await self.subs.get_feature_flags(bypass_cache=True)
                controlled_features = (
                    await self.subs.get_controlled_features_status(bypass_cache=True, now_utc=now_dt)
                    if hasattr(self.subs, "get_controlled_features_status")
                    else []
                )
                affected_non_prem = (
                    int(controlled_features[0]["affected_users"])
                    if controlled_features
                    else 0
                )
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "role": role,
                        "version": BOT_VERSION,
                        "build_date": WEBAPP_BUILD_DATE,
                        "stats": {
                            "total_revenue_usdt": rev_stats["total_revenue_usdt"],
                            "revenue_last_7_days": rev_stats["revenue_last_7_days"],
                            "total_bot_users": total_bot_users,
                            "total_premium_users": len(subs_list),
                            "active_count": len(active_rows),
                            "unlimited_count": unlim_count,
                            "expiring_soon_count": expiring_soon,
                            "pending_channel_apps": len(pending_apps),
                            "affected_non_premium_users": affected_non_prem,
                        },
                        "settings": {
                            "monthly_fee_usdt": cfg["monthly_fee_usdt"],
                            "payment_wallet": cfg["payment_wallet"],
                            "support_usernames": cfg["support_usernames"],
                            "min_channel_subs": cfg["min_channel_subs"],
                            "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                            "channel_admins_free_enabled": bool(cfg.get("channel_admins_free_enabled", True)),
                            "free_trial_enabled": bool(cfg.get("free_trial_enabled", False)),
                            "custom_plans": cfg.get("custom_plans") or [],
                        },
                        "feature_flags": flags,
                        "controlled_features": controlled_features,
                        "affected_non_premium_users": affected_non_prem,
                        "recent_payments": [
                            {
                                "id": str(p.get("id") or ""),
                                "tx_hash": p["tx_hash"],
                                "user_id": int(p["user_id"]),
                                "username": p.get("username"),
                                "amount": str(p["amount"]),
                                "required_amount": str(p["required_amount"]),
                                "days_granted": int(p["days_granted"]),
                                "sender": p["sender"],
                                "status": p["status"],
                                "verified_at": _iso_or_none(p.get("verified_at")),
                            }
                            for p in payments
                        ],
                    },
                    req_headers=headers,
                )

            if clean_path == "/api/webapp/admin/users" and m == "GET":
                now_dt = datetime.now(timezone.utc)
                qs = dict(parse_qsl(query, keep_blank_values=True))
                search_q = qs.get("search", "").strip()
                status_f = qs.get("filter", "all").strip().lower() or "all"
                try:
                    lim = max(1, min(int(qs.get("limit") or 100), 500))
                except ValueError:
                    lim = 100
                try:
                    off = max(0, int(qs.get("offset") or 0))
                except ValueError:
                    off = 0

                if hasattr(self.db, "list_all_bot_users"):
                    bundle = await self.db.list_all_bot_users(
                        search=search_q,
                        status_filter=status_f,
                        limit=lim,
                        offset=off,
                        now_utc=now_dt,
                    )
                    users_out = []
                    for r in bundle["users"]:
                        sub_dict = (
                            {
                                "plan": r.get("plan"),
                                "starts_at": r.get("starts_at"),
                                "expires_at": r.get("expires_at"),
                                "unlimited": bool(r.get("unlimited", False)),
                                "source": r.get("source"),
                                "status": r.get("sub_status"),
                            }
                            if r.get("sub_status")
                            else None
                        )
                        ser = self._serialize_subscription(sub_dict, now_utc=now_dt)
                        fn = (r.get("first_name") or "").strip()
                        ln = (r.get("last_name") or "").strip()
                        disp_name = f"{fn} {ln}".strip()
                        joined_dt = r.get("created_at")
                        users_out.append(
                            {
                                "user_id": int(r["user_id"]),
                                "username": r.get("username") or None,
                                "first_name": fn or None,
                                "last_name": ln or None,
                                "display_name": disp_name or None,
                                "language": normalize_lang(r.get("language") or "en"),
                                "is_blocked": bool(r.get("is_blocked", False)),
                                "admin_role": r.get("admin_role"),
                                "created_at": _iso_or_none(joined_dt),
                                "joined_dhaka_en": format_dhaka_gift_date(joined_dt) if isinstance(joined_dt, datetime) else None,
                                "joined_dhaka_bn": format_dhaka_gift_date(joined_dt) if isinstance(joined_dt, datetime) else None,
                                **ser,
                            }
                        )
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "role": role,
                            "total": int(bundle["total"]),
                            "active_total": int(bundle["active_total"]),
                            "free_total": int(bundle["free_total"]),
                            "filtered_total": int(bundle["filtered_total"]),
                            "limit": lim,
                            "offset": off,
                            "users": users_out,
                        },
                        req_headers=headers,
                    )

                rows = await self.db.list_subscriptions(limit=500)
                users_out = []
                for s in rows:
                    ser = self._serialize_subscription(s, now_utc=now_dt)
                    users_out.append(
                        {
                            "user_id": int(s["user_id"]),
                            "username": s.get("username"),
                            **ser,
                        }
                    )
                return _json_response(
                    200,
                    "OK",
                    {"ok": True, "role": role, "total": len(users_out), "filtered_total": len(users_out), "users": users_out},
                )

            if clean_path == "/api/webapp/admin/users/gift" and m == "POST":
                try:
                    target_uid = payload.get("user_id")
                    days_raw = payload.get("days")
                    req_id = str(payload.get("request_id") or "").strip() or None
                    is_unlim = bool(payload.get("unlimited", False))
                    res = await self.subs.gift_premium_days(
                        target_uid,
                        days_raw,
                        actor_id=uid,
                        actor_role=role,
                        request_id=req_id,
                        unlimited=is_unlim,
                    )
                    new_exp = res.get("new_expires_at")
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "idempotent_replay": bool(res.get("idempotent_replay", False)),
                            "days": int(res["days"]),
                            "old_expires_at": _iso_or_none(res.get("old_expires_at")),
                            "new_expires_at": _iso_or_none(new_exp),
                            "new_expiry_human": format_dhaka_gift_date(new_exp) if isinstance(new_exp, datetime) else None,
                            "notification_delivered": bool(res.get("notification_delivered", False)),
                            "subscription": self._serialize_subscription(res.get("subscription")),
                        },
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ChannelApplicationError as exc:
                    sc = 429 if exc.code == "rate_limited" else 400
                    rsn = "Too Many Requests" if sc == 429 else "Bad Request"
                    return _json_response(
                        sc,
                        rsn,
                        {
                            "ok": False,
                            "error": exc.code,
                            "message_en": exc.message_en,
                            "message_bn": exc.message_bn,
                            **exc.extra,
                        },
                    )
                except (ValueError, TypeError) as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/users/grant" and m == "POST":
                try:
                    target_uid = int(payload.get("user_id") or 0)
                    if target_uid <= 0:
                        return _json_response(400, "Bad Request", {"ok": False, "error": "invalid_user_id"})
                    is_unlim = bool(payload.get("unlimited", False))
                    days_val = int(payload.get("days") or 30) if not is_unlim else None
                    note_val = str(payload.get("note") or "").strip() or None
                    sub_row = await self.subs.grant_subscription(
                        target_uid,
                        days=days_val,
                        unlimited=is_unlim,
                        actor_id=uid,
                        actor_role=role,
                        note=note_val,
                    )
                    return _json_response(
                        200,
                        "OK",
                        {"ok": True, "subscription": self._serialize_subscription(sub_row)},
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except (ValueError, TypeError) as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/users/cancel" and m == "POST":
                try:
                    target_uid = int(payload.get("user_id") or 0)
                    if target_uid <= 0:
                        return _json_response(400, "Bad Request", {"ok": False, "error": "invalid_user_id"})
                    confirmed = bool(payload.get("confirmed", False))
                    res = await self.subs.cancel_subscription(
                        target_uid,
                        actor_id=uid,
                        actor_role=role,
                        reason=str(payload.get("reason") or "").strip() or None,
                        confirmed=confirmed,
                        release_channels=True,
                    )
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "already_inactive": bool(res.get("already_inactive", False)),
                            "was_unlimited": bool(res.get("was_unlimited", False)),
                            "released_application_ids": list(res.get("released_application_ids") or []),
                            "released_channels": list(res.get("released_channels") or []),
                            "notification_delivered": bool(res.get("notification_delivered", False)),
                            "subscription": self._serialize_subscription(res.get("subscription")),
                        },
                        req_headers=headers,
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ChannelApplicationError as exc:
                    return _json_response(
                        400,
                        "Bad Request",
                        {
                            "ok": False,
                            "error": exc.code,
                            "message_en": exc.message_en,
                            "message_bn": exc.message_bn,
                            **exc.extra,
                        },
                    )

            if clean_path == "/api/webapp/admin/applications" and m == "GET":
                apps = await self.db.list_channel_admin_applications(limit=200)
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "role": role,
                        "applications": [
                            {
                                "id": str(a["id"]),
                                "user_id": int(a["user_id"]),
                                "username": a.get("username") or "",
                                "contact_username": a.get("contact_username") or None,
                                "channel_link": a["channel_link"],
                                "canonical_channel_key": a.get("canonical_channel_key") or None,
                                "subs": int(a["subs"]),
                                "member_count_at_submit": (
                                    int(a["member_count_at_submit"])
                                    if a.get("member_count_at_submit") is not None
                                    else int(a["subs"])
                                ),
                                "checked_at": _iso_or_none(a.get("checked_at")),
                                "status": a["status"],
                                "review_note": a.get("review_note"),
                                "released_by": a.get("released_by"),
                                "released_at": _iso_or_none(a.get("released_at")),
                                "is_legacy_duplicate": bool(a.get("is_legacy_duplicate", False)),
                                "created_at": _iso_or_none(a.get("created_at")),
                                "reviewed_at": _iso_or_none(a.get("reviewed_at")),
                            }
                            for a in apps
                        ],
                    },
                )

            if clean_path == "/api/webapp/admin/applications/review" and m == "POST":
                try:
                    app_id = str(payload.get("application_id") or "").strip()
                    approve = bool(payload.get("approve", False))
                    note = str(payload.get("note") or "").strip()
                    res = await self.subs.review_channel_admin_application(
                        app_id, approve=approve, actor_id=uid, actor_role=role, note=note
                    )
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "status": res["application"]["status"],
                            "subscription": (
                                self._serialize_subscription(res["subscription"])
                                if res.get("subscription")
                                else None
                            ),
                        },
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ChannelApplicationError as exc:
                    return _json_response(
                        400,
                        "Bad Request",
                        {
                            "ok": False,
                            "error": exc.code,
                            "message_en": exc.message_en,
                            "message_bn": exc.message_bn,
                            **exc.extra,
                        },
                    )
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/applications/release" and m == "POST":
                try:
                    app_id = str(payload.get("application_id") or "").strip()
                    reason = str(payload.get("reason") or "").strip()
                    updated = await self.subs.release_channel_application(
                        app_id, actor_id=uid, actor_role=role, reason=reason
                    )
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "application_id": str(updated["id"]),
                            "canonical_channel_key": updated.get("canonical_channel_key"),
                            "released_at": _iso_or_none(updated.get("released_at")),
                        },
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/applications/recheck" and m == "POST":
                try:
                    app_id = str(payload.get("application_id") or "").strip()
                    updated = await self.subs.recheck_channel_application_members(
                        app_id, actor_id=uid, actor_role=role
                    )
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "application_id": str(updated["id"]),
                            "subs": int(updated["subs"]),
                            "checked_at": _iso_or_none(updated.get("checked_at")),
                        },
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ChannelApplicationError as exc:
                    return _json_response(
                        400,
                        "Bad Request",
                        {
                            "ok": False,
                            "error": exc.code,
                            "message_en": exc.message_en,
                            "message_bn": exc.message_bn,
                        },
                    )
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/features" and m == "GET":
                controlled_features = await self.subs.get_controlled_features_status(bypass_cache=True)
                flags = await self.subs.get_feature_flags(bypass_cache=True)
                affected_non_prem = (
                    int(controlled_features[0]["affected_users"])
                    if controlled_features
                    else 0
                )
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "role": role,
                        "affected_non_premium_users": affected_non_prem,
                        "feature_flags": flags,
                        "controlled_features": controlled_features,
                    },
                )

            if clean_path == "/api/webapp/admin/features/toggle" and m == "POST":
                try:
                    feat_key = str(payload.get("feature") or "").strip()
                    if "is_free" not in payload:
                        return _json_response(400, "Bad Request", {"ok": False, "error": "is_free_required"})
                    target_free = bool(payload.get("is_free"))
                    confirmed = bool(payload.get("confirmed", False))
                    dedupe_key = str(payload.get("dedupe_key") or "").strip() or None
                    result = await self.subs.toggle_feature_access(
                        feat_key,
                        target_free,
                        actor_id=uid,
                        actor_role=role,
                        confirmed=confirmed,
                        dedupe_key=dedupe_key,
                    )
                    self.invalidate_api_cache()
                    controlled_features = await self.subs.get_controlled_features_status(bypass_cache=True)
                    checkout_features = await self.subs.get_checkout_premium_features(bypass_cache=True)
                    return _json_response(
                        200,
                        "OK",
                        {
                            **result,
                            "cache_epoch": int(getattr(self.subs, "cache_epoch", 1)),
                            "controlled_features": controlled_features,
                            "checkout_features": checkout_features,
                        },
                        req_headers=headers,
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    err_code = str(exc)
                    extra: dict[str, Any] = {}
                    if err_code == "confirmation_required":
                        extra["affected_users"] = await self.subs.count_affected_users_for_feature_toggle()
                    return _json_response(400, "Bad Request", {"ok": False, "error": err_code, **extra})

            if clean_path == "/api/webapp/admin/settings" and m == "POST":
                try:
                    updated = await self.subs.update_settings(
                        payload, actor_id=uid, actor_role=role
                    )
                    self.invalidate_api_cache()
                    cfg = updated["settings"]
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "cache_epoch": int(getattr(self.subs, "cache_epoch", 1)),
                            "settings": {
                                "monthly_fee_usdt": cfg["monthly_fee_usdt"],
                                "payment_wallet": cfg["payment_wallet"],
                                "support_usernames": cfg["support_usernames"],
                                "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                                "channel_admins_free_enabled": bool(cfg.get("channel_admins_free_enabled", True)),
                                "free_trial_enabled": bool(cfg.get("free_trial_enabled", False)),
                                "custom_plans": cfg.get("custom_plans") or [],
                            },
                            "feature_flags": updated["feature_flags"],
                        },
                        req_headers=headers,
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/plans/create" and m == "POST":
                try:
                    created = await self.subs.create_custom_plan(
                        name=str(payload.get("name") or ""),
                        months=int(payload.get("months") or 0),
                        price_usdt=payload.get("price_usdt"),
                        actor_id=uid,
                        actor_role=role,
                    )
                    self.invalidate_api_cache()
                    return _json_response(
                        200,
                        "OK",
                        {"ok": True, "plan": created["plan"], "custom_plans": created["custom_plans"]},
                        req_headers=headers,
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except (ValueError, TypeError) as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/plans/delete" and m == "POST":
                try:
                    res = await self.subs.delete_custom_plan(
                        str(payload.get("plan_id") or ""),
                        actor_id=uid,
                        actor_role=role,
                    )
                    self.invalidate_api_cache()
                    return _json_response(200, "OK", {"ok": True, "custom_plans": res["custom_plans"]}, req_headers=headers)
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/advisor" and m == "GET":
                from bot.services.advisor_engine import dhaka_today

                eng = self._get_or_build_advisor_engine()
                cfg = await self.db.get_advisor_settings()
                stats = await self.db.get_advisor_stats_for_date(dhaka_today())
                pins = await self.db.get_advisor_recommended_pins()
                gem = self.gemini or getattr(eng, "gemini", None)
                gem_sum = gem.status_summary() if gem is not None and hasattr(gem, "status_summary") else {}
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "settings": {
                            "advisor_enabled": bool(cfg.get("advisor_enabled", True)),
                            "daily_brief_hour_dhaka": int(cfg.get("daily_brief_hour_dhaka", 9)),
                            "free_daily_limit": int(cfg.get("free_daily_limit", 3)),
                            "premium_daily_limit": int(cfg.get("premium_daily_limit", 50)),
                        },
                        "stats": stats,
                        "pins": pins,
                        "gemini": gem_sum,
                    },
                    req_headers=headers,
                )

            if clean_path == "/api/webapp/admin/advisor/settings" and m == "POST":
                try:
                    cur = await self.db.get_advisor_settings()
                    kw: dict[str, Any] = {"updated_by": uid}
                    if "advisor_enabled" in payload:
                        kw["advisor_enabled"] = bool(payload["advisor_enabled"])
                    if "free_daily_limit" in payload:
                        v_f = int(payload["free_daily_limit"])
                        if v_f < 0 or v_f > 1000:
                            return _json_response(400, "Bad Request", {"ok": False, "error": "limit_out_of_range"})
                        kw["free_daily_limit"] = v_f
                    if "premium_daily_limit" in payload:
                        v_p = int(payload["premium_daily_limit"])
                        if v_p < 0 or v_p > 1000:
                            return _json_response(400, "Bad Request", {"ok": False, "error": "limit_out_of_range"})
                        kw["premium_daily_limit"] = v_p
                    updated = await self.db.update_advisor_settings(**kw)
                    await self.db.log_audit(uid, "webapp_advisor_settings", None, {"before": cur, "after": updated})
                    await self.db.log_advisor_action(
                        uid,
                        role,
                        "webapp_advisor_settings",
                        parameters=kw,
                        before_value=json.dumps(cur, default=str)[:400],
                        after_value=json.dumps(updated, default=str)[:400],
                        surface="webapp",
                    )
                    self.invalidate_api_cache()
                    return _json_response(200, "OK", {"ok": True, "settings": updated}, req_headers=headers)
                except (ValueError, TypeError) as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/advisor/trending" and m == "POST":
                from bot.db import _UNSET

                act = str(payload.get("action") or "").strip().lower()
                qt = str(payload.get("question_type") or "").strip()
                if act == "reset":
                    await self.db.reset_advisor_trending_counts(also_clear_pins=bool(payload.get("clear_pins", False)))
                elif qt and act in ("pin", "unpin", "hide", "unhide"):
                    await self.db.set_advisor_recommended_pin(
                        qt,
                        pinned=(True if act == "pin" else (False if act == "unpin" else _UNSET)),
                        hidden=(True if act == "hide" else (False if act == "unhide" else _UNSET)),
                        updated_by=uid,
                    )
                else:
                    return _json_response(400, "Bad Request", {"ok": False, "error": "invalid_trending_action"})
                await self.db.log_audit(uid, "webapp_advisor_trending", None, {"action": act, "question_type": qt})
                return _json_response(200, "OK", {"ok": True, "pins": await self.db.get_advisor_recommended_pins()})

        return _json_response(404, "Not Found", {"ok": False, "error": "not_found"})
