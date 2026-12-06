"""Discover and control individual SolarFlow memberships through Zendure."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from time import monotonic

from .hems_session import AuthorizationDenied, SessionError, TemporaryUnavailable


@dataclass(frozen=True)
class SolarFlow:
    serial: str
    device_id: int
    hems_id: int
    device_type: int | None
    product_type: str | int | None
    is_on: bool


def _positive_id(value):
    return type(value) is int and value > 0


def valid_product_type(value):
    # The live Zendure API returns positive integer productType identifiers.
    # Older firmware can return a non-empty textual identifier. Preserve the type.
    return (type(value) is int and value > 0) or (isinstance(value, str) and bool(value.strip()))


def _inventory(data):
    if not isinstance(data, dict) or not isinstance(data.get("energys"), list):
        raise TemporaryUnavailable("hems_inventory_invalid")
    if not all(isinstance(item, dict) and _positive_id(item.get("deviceId"))
               for item in data["energys"]):
        raise TemporaryUnavailable("hems_inventory_invalid")
    return data["energys"]


class HemsControl:
    """Serialize account activity and confirm commands using fresh membership."""

    def __init__(self, account, session=None):
        self._account = account
        self._session = session
        self._lock = asyncio.Lock()
        self._authorization_denied = False

    async def _request(self, path, body):
        if self._authorization_denied:
            raise AuthorizationDenied("hems_authorization_required")
        try:
            if self._session is None or (
                self._session.expires_at is not None and monotonic() >= self._session.expires_at
            ):
                self._session = await self._account.login()
            return await self._account.hems_request(self._session, path, body)
        except AuthorizationDenied:
            self._session = None
            self._authorization_denied = True
            raise

    async def _discover(self, serials, expected=None, *, restore_missing=False):
        systems = await self._request("/hems/system/list", {})
        if not isinstance(systems, list) or not all(
            isinstance(system, dict) and _positive_id(system.get("id")) for system in systems
        ):
            raise TemporaryUnavailable("hems_inventory_invalid")
        candidates = {}
        for system in systems:
            hems_id = system["id"]
            detail = await self._request("/hems/system/detail", {"id": hems_id})
            members = _inventory(detail)
            if detail.get("id") != hems_id:
                raise TemporaryUnavailable("hems_inventory_invalid")
            # During restoration the exact prior association is already stored.
            # Do not depend on the often incomplete eligible-device list.
            if expected is not None and restore_missing:
                eligible = []
            else:
                registered = await self._request(
                    "/hems/device/list", {"hemsId": hems_id, "gridStandard": detail.get("gridStandard")},
                )
                eligible = _inventory(registered)
            on_ids = {row["deviceId"] for row in members}
            if expected is not None and restore_missing and hems_id == expected.hems_id:
                for row in members:
                    if row["deviceId"] == expected.device_id:
                        sn = row.get("snNumber")
                        if not isinstance(sn, str) or sn.strip().upper() != expected.serial:
                            raise TemporaryUnavailable("hems_device_changed")
            for row in (*eligible, *members):
                serial = row.get("snNumber")
                if not isinstance(serial, str) or serial.strip().upper() not in serials:
                    continue
                serial = serial.strip().upper()
                device = SolarFlow(
                    serial, row["deviceId"], hems_id, row.get("deviceType"),
                    row.get("productType"), row["deviceId"] in on_ids,
                )
                candidates.setdefault(serial, {})[(hems_id, device.device_id)] = device
        devices = {}
        for serial, matches in candidates.items():
            active = [device for device in matches.values() if device.is_on]
            if len(active) == 1:
                devices[serial] = active[0]
            elif not active and expected is not None and serial == expected.serial:
                key = (expected.hems_id, expected.device_id)
                if key in matches:
                    devices[serial] = matches[key]
            elif len(matches) == 1:
                devices[serial] = next(iter(matches.values()))
        # Zendure may omit a detached unit from the eligible list. A saved
        # membership can only return to the exact group verified before removal.
        if (
            restore_missing and expected is not None
            and expected.serial not in candidates
            and any(system["id"] == expected.hems_id for system in systems)
        ):
            devices[expected.serial] = replace(expected, is_on=False)
        return devices

    async def discover(self, serials):
        async with self._lock:
            return await self._discover(serials)

    async def set_state(self, expected, enabled):
        return await self.set_device_state(expected.serial, enabled, expected=expected)

    async def set_device_state(
        self, serial, enabled, *, expected=None, before_change=None, restore_missing=False,
    ):
        async with self._lock:
            current = (
                await self._discover({serial}, expected, restore_missing=enabled and restore_missing)
            ).get(serial)
            if current is None or (
                expected is not None
                and (current.device_id, current.hems_id) != (expected.device_id, expected.hems_id)
            ):
                raise TemporaryUnavailable("hems_device_changed")
            if current.is_on == enabled:
                return current
            if before_change is not None:
                await before_change(current)
            body = {"deviceId": current.device_id, "hemsId": current.hems_id}
            if enabled:
                if not _positive_id(current.device_type) or not valid_product_type(current.product_type):
                    raise TemporaryUnavailable("hems_inventory_invalid")
                body.update(deviceType=current.device_type, productType=current.product_type)
            path = "/hems/device/save" if enabled else "/hems/device/delete"
            try:
                await self._request(path, body)
                detail = await self._request("/hems/system/detail", {"id": current.hems_id})
                actual = current.device_id in {row["deviceId"] for row in _inventory(detail)}
                if detail.get("id") != current.hems_id or actual != enabled:
                    raise TemporaryUnavailable("hems_command_unconfirmed")
            except SessionError:
                raise TemporaryUnavailable("hems_command_unconfirmed") from None
            return replace(current, is_on=enabled)
