"""Read-only Zendure Cloud discovery; no MQTT or HEMS writes."""
from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
import time
from urllib.parse import urlsplit

import aiohttp

MODE = "cloud_mode"
KEY = "cloud_key"
DISABLED = "disabled"
EXISTING = "existing"
MANUAL = "manual"
MODES = (DISABLED, EXISTING, MANUAL)
SOURCE_DOMAIN = "zendure_ha"
# Official Zendure API domains only; no redirects or arbitrary endpoints.
ALLOWED_HOSTS = {"app.zendure.tech", "app.zendure.com", "api.zendure.com", "api.zendure.tech"}


class CloudError(Exception):
    """A stable, non-secret diagnostic code."""


def parse_key(token):
    """Decode and validate the official Home Assistant Cloud Key."""
    if not isinstance(token, str) or not token.strip() or len(token) > 4096:
        raise CloudError("missing_key")
    try:
        raw = base64.b64decode(token.strip(), validate=True).decode("utf-8")
        api_url, app_key = raw.rsplit(".", 1)
        parsed = urlsplit(api_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ALLOWED_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or not app_key
            or not app_key.isascii()
            or any(c.isspace() for c in app_key)
            or any(c in parsed.path for c in ("..", "%", "\\"))
        ):
            raise ValueError
        return api_url.rstrip("/"), app_key
    except (ValueError, UnicodeError, binascii.Error):
        raise CloudError("malformed_key") from None


def resolve_key(mode, options, source_entries):
    """Resolve a key without copying it from another config entry."""
    if mode == DISABLED:
        return None
    if mode == MANUAL:
        key = options.get(KEY)
        parse_key(key)
        return key.strip()
    if mode != EXISTING:
        raise CloudError("invalid_mode")
    keys = set()
    for entry in source_entries:
        if getattr(entry, "disabled_by", None) is not None:
            continue
        key = entry.options.get("token", entry.data.get("token"))
        if isinstance(key, str) and key.strip():
            keys.add(key.strip())
    if not keys:
        raise CloudError("missing_key")
    if len(keys) != 1:
        raise CloudError("ambiguous_key")
    key = keys.pop()
    parse_key(key)
    return key


def signed_request(app_key, signing_key, timestamp, nonce):
    """Official Zendure HA device-list signing protocol."""
    body = {"appKey": app_key}
    params = {**body, "timestamp": timestamp, "nonce": nonce}
    payload = signing_key + "".join(f"{k}{v}" for k, v in sorted(params.items())) + signing_key
    headers = {
        "Content-Type": "application/json",
        "timestamp": str(timestamp),
        "nonce": nonce,
        "clientid": "zenHa",
        "sign": hashlib.sha1(payload.encode("utf-8")).hexdigest().upper(),
    }
    return body, headers


async def read_device_count(session, token, signing_key):
    """Return only the count; never persist response or broker credentials."""
    api_url, app_key = parse_key(token)
    body, headers = signed_request(app_key, signing_key, int(time.time()), str(secrets.randbelow(90000) + 10000))
    try:
        async with session.post(
            f"{api_url}/api/ha/deviceList",
            json=body,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status in (401, 403):
                raise CloudError("api_rejected")
            if response.status != 200:
                raise CloudError("cannot_connect")
            result = await response.json()
        if not isinstance(result, dict) or result.get("code") != 200 or result.get("success") is not True:
            raise CloudError("api_rejected")
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("deviceList"), list):
            raise CloudError("invalid_response")
        return len(data["deviceList"])
    except CloudError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
        raise CloudError("cannot_connect") from None
