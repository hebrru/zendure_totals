"""Validated membership workflow for a future authorized HEMS provider.

This module does not send HTTP requests. It must not be used until an
authorized provider can read membership and the write behavior is verified.
No automatic electrical control, calibration or device deletion is exposed.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol


class MembershipError(Exception):
    """Stable error code, no secrets."""


@dataclass(frozen=True)
class Device:
    device_id: int
    device_type: int
    product_type: str
    kind: str
    online: bool
    calibrating: bool | None


@dataclass(frozen=True)
class Membership:
    hems_id: int
    devices: tuple[Device, ...]
    member_ids: frozenset[int]
    # The provider must attest the response is fresh and complete for this system.
    verified: bool


@dataclass(frozen=True)
class Capabilities:
    authorized: bool = False
    read_verified: bool = False
    remove_verified: bool = False
    add_verified: bool = False

    @property
    def ready(self):
        return all((self.authorized, self.read_verified, self.remove_verified, self.add_verified))


def positive_id(value):
    return type(value) is int and value > 0


def validate_device(device):
    if not positive_id(device.device_id) or not positive_id(device.device_type):
        raise MembershipError("invalid_device")
    if device.kind != "energy_storage" or not isinstance(device.product_type, str) or not device.product_type:
        raise MembershipError("unsupported_device")


def membership_payload(hems_id, device, add):
    """Payload shapes observed in the Android app; not authorization."""
    if not positive_id(hems_id) or type(add) is not bool:
        raise MembershipError("invalid_request")
    validate_device(device)
    payload = {"hemsId": hems_id, "deviceId": device.device_id, "deviceType": device.device_type}
    if add:
        payload["productType"] = device.product_type
    return payload


class Provider(Protocol):
    async def read_membership(self, hems_id: int) -> Membership: ...
    async def change_membership(self, payload: dict, *, add: bool) -> None: ...


class MembershipController:
    """One explicit membership change at a time; verify before and after."""

    def __init__(self, provider: Provider | None = None, capabilities=Capabilities(), *,
                 enabled=False, timeout=15):
        self.provider = provider
        self.capabilities = capabilities
        self.enabled = enabled
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._uncertain = False

    async def _read(self, hems_id):
        value = await asyncio.wait_for(self.provider.read_membership(hems_id), self.timeout)
        if not isinstance(value, Membership) or not value.verified or value.hems_id != hems_id:
            raise MembershipError("membership_unverified")
        ids = [d.device_id for d in value.devices]
        if len(set(ids)) != len(ids) or not value.member_ids.issubset(set(ids)):
            raise MembershipError("membership_unverified")
        return value

    async def change(self, hems_id, device_id, *, add, explicitly_requested=False):
        if not self.enabled or not self.capabilities.ready or self.provider is None:
            raise MembershipError("provider_not_validated")
        if not explicitly_requested or not positive_id(hems_id) or not positive_id(device_id) or type(add) is not bool:
            raise MembershipError("invalid_request")
        async with self._lock:
            if self._uncertain:
                raise MembershipError("reconciliation_required")
            before = await self._read(hems_id)
            device = next((d for d in before.devices if d.device_id == device_id), None)
            if device is None:
                raise MembershipError("unknown_device")
            validate_device(device)
            if (device_id in before.member_ids) == add:
                return before  # idempotent, no write
            # This prototype never interferes with active or unknown calibration.
            if not device.online or device.calibrating is not False:
                raise MembershipError("device_not_ready")
            payload = membership_payload(hems_id, device, add)
            expected = before.member_ids | {device_id} if add else before.member_ids - {device_id}
            self._uncertain = True  # never auto-retry a possibly applied write
            try:
                await asyncio.wait_for(self.provider.change_membership(payload, add=add), self.timeout)
                after = await self._read(hems_id)
            except Exception:
                raise MembershipError("write_outcome_unknown") from None
            if after.member_ids != expected:
                raise MembershipError("membership_mismatch")
            self._uncertain = False
            return after

    async def reconcile(self, hems_id, *, explicitly_requested=False):
        """Read only; user must review before unlocking further changes."""
        if not self.enabled or not self.capabilities.ready or self.provider is None or not explicitly_requested:
            raise MembershipError("provider_not_validated")
        async with self._lock:
            return await self._read(hems_id)
