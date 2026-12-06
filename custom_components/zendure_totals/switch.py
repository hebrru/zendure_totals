"""SolarFlow switches that open a Zendure account session on demand."""
from __future__ import annotations

import asyncio
import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .hems_account import AccountProvider, CONTROL_ENABLED
from .hems_control import HemsControl, SolarFlow, valid_product_type
from .hems_session import SessionError
from .recharge import RechargeMonitoringSwitch
from .recharge_controls import RechargeRunSwitch

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Discover switches from the local registry without signing into the app."""
    from .official_mirror import setup_mirrors
    setup_mirrors(hass, entry, async_add_entities, 'switch')
    manager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([RechargeMonitoringSwitch(manager.recharge_monitoring)])
    if entry.options.get("experimental_priority_charge") is True:
        async_add_entities([RechargeRunSwitch()])
    if not entry.options.get(CONTROL_ENABLED):
        return
    devices = dr.async_get(hass)
    http = async_get_clientsession(hass)
    seed = hass.data.get(f"{DOMAIN}_pending_membership", {}).pop(entry.entry_id, {})
    command_lock = asyncio.Lock()
    entities = {}
    membership_store = Store(hass, 1, f"{DOMAIN}.hems_membership.{entry.entry_id}")
    last_membership = await membership_store.async_load() or {}

    async def remember_membership(device):
        if type(device.device_type) is not int or device.device_type <= 0 or not valid_product_type(device.product_type):
            raise HomeAssistantError("Zendure ne fournit pas les informations nécessaires au retour dans le HEMS.")
        last_membership[device.serial] = {
            "device_id": device.device_id,
            "hems_id": device.hems_id,
            "device_type": device.device_type,
            "product_type": device.product_type,
        }
        await membership_store.async_save(last_membership)

    async def change(serial, enabled):
        async with command_lock:
            try:
                account = AccountProvider(http, entry.options)
                association = last_membership.get(serial)
                expected = (
                    SolarFlow(
                        serial, association["device_id"], association["hems_id"],
                        association["device_type"], association["product_type"], True,
                    )
                    if enabled and association else None
                )
                return await HemsControl(account).set_device_state(
                    serial, enabled, expected=expected,
                    before_change=None if enabled else remember_membership,
                    restore_missing=expected is not None,
                )
            except (SessionError, OSError) as err:
                _LOGGER.warning("HEMS command not confirmed: %s", err)
                raise HomeAssistantError("Zendure n’a pas confirmé le changement HEMS.") from None

    async def refresh():
        # Local registry refresh only: membership is confirmed by switch actions.
        sync_entities()

    manager.refresh_hems_membership = refresh

    @callback
    def sync_entities():
        sources = {}
        duplicates = set()
        for device_id in manager.hub_device_ids:
            device = devices.async_get(device_id)
            if device is None or not device.serial_number:
                continue
            serial = device.serial_number.strip().upper()
            if serial in sources:
                duplicates.add(serial)
            sources[serial] = device
        active = sources.keys() - duplicates
        new_entities = []
        for serial, entity in entities.items():
            entity.set_present(serial in active)
        for serial in sorted(active - entities.keys()):
            entity = HemsSwitch(change, serial, sources[serial], seed.get(serial))
            entities[serial] = entity
            new_entities.append(entity)
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(manager.add_listener(("topology",), sync_entities))
    sync_entities()


class HemsSwitch(SwitchEntity, RestoreEntity):
    """Show the last confirmed state and verify each explicit command."""

    _attr_has_entity_name = False

    def __init__(self, change, serial, device, initial):
        self._change_membership = change
        self._serial = serial
        self._attr_unique_id = f"hems_membership_{serial}"
        name = " ".join((device.name_by_user or device.name or device.model or "SolarFlow").split())
        self._attr_name = f"{name} · Ajouter au HEMS"
        from .official_mirror import mirror_device_info
        self._attr_device_info = mirror_device_info(device)
        self._attr_is_on = None if initial is None else initial.is_on
        self._confirmed_at = None if initial is None else dt_util.utcnow().isoformat()
        self._set_confirmation_attributes()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._attr_is_on is None:
            state = await self.async_get_last_state()
            if state and state.state in (STATE_ON, STATE_OFF) and (
                confirmed_at := state.attributes.get("derniere_confirmation_hems")
            ):
                self._attr_is_on = state.state == STATE_ON
                self._confirmed_at = confirmed_at
                self._set_confirmation_attributes()

    def _set_confirmation_attributes(self):
        self._attr_extra_state_attributes = {"derniere_confirmation_hems": self._confirmed_at}

    @callback
    def confirm_state(self, value):
        self._attr_is_on = value
        self._confirmed_at = None if value is None else dt_util.utcnow().isoformat()
        self._set_confirmation_attributes()
        if self.hass is not None:
            self.async_write_ha_state()

    @callback
    def set_present(self, present):
        if self._attr_available != present:
            self._attr_available = present
            if self.hass is not None:
                self.async_write_ha_state()

    async def _change(self, enabled):
        if not self.available:
            raise HomeAssistantError("Ce SolarFlow n’est plus détecté.")
        try:
            result = await self._change_membership(self._serial, enabled)
        except HomeAssistantError:
            self.confirm_state(None)
            raise
        self.confirm_state(result.is_on)

    async def async_turn_on(self, **kwargs):
        await self._change(True)

    async def async_turn_off(self, **kwargs):
        await self._change(False)
