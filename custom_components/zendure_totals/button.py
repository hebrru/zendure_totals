"""HEMS confirmation and recharge actions for Zendure Totals."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo

from . import DOMAIN
from .hems_account import CONTROL_ENABLED
from .recharge_controls import START, STOP, RechargeButton


async def async_setup_entry(hass, entry, async_add_entities):
    from .official_mirror import setup_mirrors
    setup_mirrors(hass, entry, async_add_entities, 'button')
    from homeassistant.helpers import entity_registry as er
    registry = er.async_get(hass)
    for unique_id in ("recharge_start_manual", "recharge_stop"):
        entity_id = registry.async_get_entity_id("button", DOMAIN, unique_id)
        if entity_id:
            old = registry.async_get(entity_id)
            if old is not None and old.disabled_by is None:
                registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
    entities = []
    if entry.options.get(CONTROL_ENABLED):
        manager = hass.data[DOMAIN][entry.entry_id]
        entities.append(RefreshHemsMembership(manager))
    async_add_entities(entities)


class RefreshHemsMembership(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Actualiser les SolarFlow (Cloud)"
    _attr_unique_id = "hems_membership_refresh"
    _attr_icon = "mdi:refresh"
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, "totals")}, name="Zendure Totals")

    def __init__(self, manager):
        self._manager = manager

    async def async_press(self):
        if self._manager.refresh_hems_membership is None:
            raise HomeAssistantError("La lecture HEMS est en cours de chargement.")
        await self._manager.refresh_hems_membership()
