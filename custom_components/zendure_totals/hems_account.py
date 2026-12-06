"""Experimental account authentication, read-only HEMS capability check.

User credentials are supplied directly in HA. No extracted app credentials,
shared client secret, session scraping, or device writes. An authorization
failure stops the probe; the installed Cloud Key connection is independent.
"""
from __future__ import annotations

from base64 import b64encode
import logging
from time import monotonic

import aiohttp

from .hems_session import AuthorizationDenied, Session, TemporaryUnavailable

_LOGGER = logging.getLogger(__name__)

CONTROL_ENABLED = "hems_control_enabled"
ACCOUNT_ENABLED = "hems_account_enabled"
ACCOUNT_REGION = "hems_account_region"
ACCOUNT_USER = "hems_account_user"
ACCOUNT_PASSWORD = "hems_account_password"
ACCOUNT_FIELDS = (ACCOUNT_ENABLED, ACCOUNT_REGION, ACCOUNT_USER, ACCOUNT_PASSWORD)
REGIONS = ("eu", "v2")
# Public login metadata used by RP-Develop/Zendure (FHEM 0.0.6).
_FHEM_APP_ID = "121c83f761305d6cf7b"
_FHEM_APP_VERSION = "4.3.1"
_CLIENT_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "de-DE",
    "appVersion": _FHEM_APP_VERSION,
    "User-Agent": f"Zendure/{_FHEM_APP_VERSION} (iPhone; iOS 14.4.2; Scale/3.00)",
}


def safe_error_reason(result):
    """Classify known validation hints; never log raw server text or credentials."""
    if not isinstance(result, dict):
        return "unspecified"
    messages = (result.get(field) for field in ("msg", "message", "detail", "error"))
    text = " ".join(message.casefold() for message in messages if isinstance(message, str))
    if any(w in text for w in ("captcha", "verification code", "mfa", "two-factor")):
        return "verification_required"
    if any(w in text for w in ("signature", "missing sign", "invalid sign", "签名")):
        return "request_signature"
    if any(w in text for w in ("appid", "app id", "apptype", "app type", "client id", "client_id",
                               "appversion", "app version", "user-agent", "client version")):
        return "client_metadata"
    if any(w in text for w in ("granttype", "grant_type", "grant type")):
        return "grant_type"
    if any(w in text for w in ("too many", "rate limit")):
        return "rate_limited"
    if any(w in text for w in ("password", "credential", "account", "username")):
        return "account_or_credentials"
    if any(w in text for w in ("invalid token", "token expired", "unauthorized", "permission denied", "forbidden")):
        return "session_or_permission"
    if any(w in text for w in ("parameter", "request body", "payload", "malformed json", "content-type", "参数")):
        return "request_payload"
    return "unspecified"



def _reject(stage, result, *, http_status=None):
    """Keep request validation errors distinct from permission errors."""
    code = result.get("code") if isinstance(result, dict) else None
    numeric_code = code if type(code) is int and 0 <= code <= 99999 else None
    log_code = numeric_code if numeric_code is not None else "unknown"
    reason = safe_error_reason(result)
    if http_status is None:
        _LOGGER.warning("HEMS account %s refused: application code %s; category=%s",
                        stage, log_code, reason)
    else:
        _LOGGER.warning("HEMS account %s refused: HTTP %s; code=%s; category=%s",
                        stage, http_status, log_code, reason)

    status = http_status if http_status is not None else numeric_code
    if reason == "verification_required":
        raise AuthorizationDenied("hems_verification_required")
    if status == 429:
        raise AuthorizationDenied("hems_rate_limited")
    if status == 400:
        raise AuthorizationDenied("hems_login_bad_request" if stage == "login" else "hems_read_bad_request")
    raise AuthorizationDenied("hems_login_refused" if stage == "login" else "hems_access_refused")


def _credentials(options):
    region = options.get(ACCOUNT_REGION, "eu")
    user = options.get(ACCOUNT_USER, "")
    password = options.get(ACCOUNT_PASSWORD, "")
    if region not in REGIONS or not isinstance(user, str) or not user.strip() or ":" in user or not isinstance(password, str) or not password:
        raise AuthorizationDenied("hems_credentials_missing")
    return region, user.strip(), password


class AccountProvider:
    """Read-only account probe using the FHEM password login format."""

    def __init__(self, http, options):
        region, self._user, self._password = _credentials(options)
        self._http = http
        self._base = "https://app.zendure.tech/" + region

    async def _post(self, path, body, *, headers=None, hems_control=False):
        allowed = ("/auth/app/token", "/hems/system/list")
        control_routes = (
            "/hems/system/detail", "/hems/device/list",
            "/hems/device/save", "/hems/device/delete",
        )
        if path not in allowed and not (hems_control and path in control_routes):
            raise AuthorizationDenied("endpoint_not_allowed")
        stage = "login" if path == "/auth/app/token" else "access"
        try:
            async with self._http.post(
                self._base + path,
                json=body,
                headers={**_CLIENT_HEADERS, **(headers or {})},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status in (400, 401, 403, 429):
                    try:
                        rejected = await response.json()
                    except Exception:
                        rejected = {}
                    _reject(stage, rejected, http_status=response.status)
                if response.status != 200:
                    raise TemporaryUnavailable("connection_failed")
                result = await response.json()
        except (AuthorizationDenied, TemporaryUnavailable):
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
            raise TemporaryUnavailable("connection_failed") from None
        if not isinstance(result, dict):
            raise TemporaryUnavailable("invalid_response")
        # Older account responses can contain a status code without a success flag.
        if result.get("code") != 200 or result.get("success", stage == "login") is not True:
            _reject(stage, result)
        return result.get("data")

    async def login(self):
        basic_credentials = f"{self._user}:{self._password}".encode("utf-8")
        body = {
            "account": self._user,
            "password": self._password,
            "grantType": "password",
            "tenantId": "",
            "appId": _FHEM_APP_ID,
            "appType": "iOS",
        }
        headers = {
            "Authorization": "Basic " + b64encode(basic_credentials).decode("ascii"),
            "Blade-Auth": "bearer (null)",
        }
        data = await self._post("/auth/app/token", body, headers=headers)
        if not isinstance(data, dict):
            raise AuthorizationDenied("hems_invalid_login_response")
        token = data.get("accessToken")
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise AuthorizationDenied("hems_invalid_login_response")
        ttl = data.get("expiresIn")
        expires_at = monotonic() + ttl if type(ttl) is int and ttl > 0 else None
        return Session(token, expires_at)

    async def hems_request(self, session, path, body):
        return await self._post(
            path, body, headers={"Blade-Auth": "bearer " + session.credential},
            hems_control=True,
        )

    async def read_hems(self, session):
        data = await self.hems_request(session, "/hems/system/list", {})
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise TemporaryUnavailable("invalid_response")
        return {"system_count": len(data)}


async def probe_account(http, options):
    """Distinguish login and HEMS permission without retaining a session."""
    provider = AccountProvider(http, options)
    session = await provider.login()
    try:
        return await provider.read_hems(session)
    except TemporaryUnavailable:
        raise TemporaryUnavailable("hems_unavailable_after_login") from None
