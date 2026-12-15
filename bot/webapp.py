"""BME Telegram Web App Backend: initData HMAC-SHA256 validation, role-checked REST APIs & static serving."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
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
    PaymentVerifyService,
    SubscriptionService,
    compute_days_left,
    format_usdt_decimal,
    format_usdt_precise,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "webapp_static"
DEFAULT_INIT_DATA_MAX_AGE_SECONDS = 86_400  # 24 hours
MAX_WEBAPP_BODY_BYTES = 32_768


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
) -> tuple[int, str, str, bytes, dict[str, str]]:
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    return (
        status,
        reason,
        "application/json; charset=utf-8",
        body,
        {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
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
    ) -> None:
        self.db = db
        self.bot_token = bot_token
        self.owner_telegram_id = int(owner_telegram_id)
        self.subs = subscription_service
        self.verifier = payment_verifier
        self.static_dir = static_dir or STATIC_DIR

    async def _resolve_role(self, user_id: int) -> str:
        uid = int(user_id)
        if uid == self.owner_telegram_id:
            return "owner"
        if hasattr(self.db, "get_admin"):
            adm = await self.db.get_admin(uid)
            if isinstance(adm, dict) and adm.get("role") in ("owner", "admin"):
                return str(adm["role"])
        return "public"

    async def _authenticate(
        self, headers: dict[str, str], payload: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str]:
        init_data = headers.get("x-telegram-init-data") or ""
        if not init_data and isinstance(payload, dict):
            init_data = str(payload.get("init_data") or payload.get("initData") or "")
        tg_auth = validate_telegram_init_data(init_data, self.bot_token)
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
        u_row = await self.db.get_user(uid) if hasattr(self.db, "get_user") else None
        if u_row is None and hasattr(self.db, "upsert_user"):
            u_row = await self.db.upsert_user(uid, tg_auth.get("username"))
        lang = normalize_lang(
            (u_row or {}).get("language")
            or ("bn" if (tg_auth.get("language_code") or "").startswith("bn") else "en")
        )
        sub = await self.subs.get_subscription(uid, bypass_cache=True)
        cfg = await self.subs.get_settings(bypass_cache=True)
        flags = await self.subs.get_feature_flags(bypass_cache=True)
        controlled_features_public = (
            [
                {
                    "key": item["key"],
                    "name_en": item["name_en"],
                    "name_bn": item["name_bn"],
                    "kind": item["kind"],
                    "is_free": item["is_free"],
                    "effective_free": item["effective_free"],
                    "status": item["status"],
                }
                for item in await self.subs.get_controlled_features_status(bypass_cache=True)
            ]
            if hasattr(self.subs, "get_controlled_features_status")
            else []
        )
        checkout_features = (
            await self.subs.get_checkout_premium_features(bypass_cache=True)
            if hasattr(self.subs, "get_checkout_premium_features")
            else []
        )
        app_row = (
            await self.db.get_latest_channel_admin_application_for_user(uid)
            if hasattr(self.db, "get_latest_channel_admin_application_for_user")
            else None
        )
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

        # 1. Static Telegram Web App assets
        if clean_path in ("/webapp", "/webapp/index.html"):
            if m not in ("GET", "HEAD"):
                return _json_response(405, "Method Not Allowed", {"error": "method_not_allowed"})
            html_file = self.static_dir / "index.html"
            if not html_file.exists():
                return _json_response(404, "Not Found", {"error": "webapp_not_found"})
            data = html_file.read_bytes()
            return (
                200,
                "OK",
                "text/html; charset=utf-8",
                data,
                {
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                },
            )

        if clean_path in ("/webapp/logo.png", "/webapp/bme_logo.png"):
            if m not in ("GET", "HEAD"):
                return _json_response(405, "Method Not Allowed", {"error": "method_not_allowed"})
            logo_file = self.static_dir / "bme_logo.png"
            if not logo_file.exists():
                return _json_response(404, "Not Found", {"error": "asset_not_found"})
            data = logo_file.read_bytes()
            return (
                200,
                "OK",
                "image/png",
                data,
                {
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                    "X-Content-Type-Options": "nosniff",
                },
            )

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
        if clean_path in ("/api/me", "/api/webapp/me", "/api/webapp/auth", "/api/webapp/status"):
            if m not in ("GET", "POST"):
                return _json_response(405, "Method Not Allowed", {"ok": False, "error": "method_not_allowed"})
            try:
                return _json_response(200, "OK", await self._build_user_bootstrap(tg_auth, role))
            except Exception as exc:  # noqa: BLE001
                err_low = str(exc).lower()
                if "does not exist" in err_low or "undefinedtable" in type(exc).__name__.lower():
                    logger.error("WebApp bootstrap failed: premium DB tables missing (re-run db/schema.sql)")
                    return _json_response(503, "Service Unavailable", {"ok": False, "error": "schema_not_migrated"})
                logger.warning("WebApp bootstrap error: %s", type(exc).__name__)
                return _json_response(500, "Internal Server Error", {"ok": False, "error": "bootstrap_error"})

        if clean_path == "/api/webapp/checkout-features" and m == "GET":
            cfg = await self.subs.get_settings(bypass_cache=True)
            checkout_features = (
                await self.subs.get_checkout_premium_features(bypass_cache=True)
                if hasattr(self.subs, "get_checkout_premium_features")
                else []
            )
            return _json_response(
                200,
                "OK",
                {
                    "ok": True,
                    "version": BOT_VERSION,
                    "free_for_everyone": bool(cfg.get("free_for_everyone", False)),
                    "checkout_features": checkout_features,
                },
            )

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
                raw_subs = payload.get("subs")
                subs_arg = int(raw_subs) if raw_subs is not None and str(raw_subs).strip() != "" else None
                app_row = await self.subs.submit_channel_admin_application(
                    user_id=uid,
                    username=str(payload.get("username") or tg_auth.get("username") or ""),
                    channel_link=str(payload.get("channel_link") or ""),
                    subs=subs_arg,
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
                            "subs": int(app_row["subs"]),
                            "status": app_row["status"],
                        },
                    },
                )
            except (ValueError, TypeError) as exc:
                return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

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
                    else {"total_users": len(subs_list)}
                )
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
                            "total_bot_users": int(user_stats.get("total_users") or len(subs_list)),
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
                )

            if clean_path == "/api/webapp/admin/users" and m == "GET":
                now_dt = datetime.now(timezone.utc)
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
                return _json_response(200, "OK", {"ok": True, "role": role, "users": users_out})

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
                    updated = await self.subs.cancel_subscription(
                        target_uid,
                        actor_id=uid,
                        actor_role=role,
                        reason=str(payload.get("reason") or "").strip() or None,
                    )
                    return _json_response(
                        200,
                        "OK",
                        {"ok": True, "subscription": self._serialize_subscription(updated)},
                    )
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})

            if clean_path == "/api/webapp/admin/applications" and m == "GET":
                apps = await self.db.list_channel_admin_applications(limit=200)
                return _json_response(
                    200,
                    "OK",
                    {
                        "ok": True,
                        "applications": [
                            {
                                "id": str(a["id"]),
                                "user_id": int(a["user_id"]),
                                "username": a["username"],
                                "channel_link": a["channel_link"],
                                "subs": int(a["subs"]),
                                "status": a["status"],
                                "review_note": a.get("review_note"),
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
                    controlled_features = await self.subs.get_controlled_features_status(bypass_cache=True)
                    checkout_features = await self.subs.get_checkout_premium_features(bypass_cache=True)
                    return _json_response(
                        200,
                        "OK",
                        {
                            **result,
                            "controlled_features": controlled_features,
                            "checkout_features": checkout_features,
                        },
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
                    cfg = updated["settings"]
                    return _json_response(
                        200,
                        "OK",
                        {
                            "ok": True,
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
                    return _json_response(
                        200,
                        "OK",
                        {"ok": True, "plan": created["plan"], "custom_plans": created["custom_plans"]},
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
                    return _json_response(200, "OK", {"ok": True, "custom_plans": res["custom_plans"]})
                except PermissionError as exc:
                    return _json_response(403, "Forbidden", {"ok": False, "error": str(exc)})
                except ValueError as exc:
                    return _json_response(400, "Bad Request", {"ok": False, "error": str(exc)})

        return _json_response(404, "Not Found", {"ok": False, "error": "not_found"})
