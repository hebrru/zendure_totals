"""Zendure Totals custom integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

DOMAIN = "zendure_totals"
SOURCE_DOMAIN = "zendure_ha"
INTEGRATION_VERSION = "1.2.0-rc.2"
PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SWITCH, Platform.SELECT, Platform.BUTTON, Platform.NUMBER]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Zendure Totals from a config entry."""
    from .sensor import ZendureTotalsManager
    from .recharge import RechargeMonitoring
    from .charge_control import PriorityCharge

    manager = ZendureTotalsManager(hass)
    manager.recharge_monitoring = RechargeMonitoring()
    manager.refresh_hems_membership = None
    manager.start()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager
    entry.async_on_unload(entry.add_update_listener(_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    manager.priority_charge = PriorityCharge(hass, entry)
    await manager.priority_charge.async_setup()
    from .device_cleanup import remove_empty_legacy_devices
    remove_empty_legacy_devices(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Zendure Totals config entry."""
    controller = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    charge = getattr(controller, "priority_charge", None)
    if charge is not None:
        await charge.async_close()
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        if charge is not None:
            await charge.async_setup()
        return False

    manager = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if manager is not None:
        manager.stop()
    return True


async def _reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass, entry):
    """Reuse the already configured Zendure HA Cloud Key once."""
    if entry.version != 1:
        return False
    if entry.minor_version >= 2:
        return True

    from .cloud import CloudError, DISABLED, EXISTING, MODE, resolve_key

    options = dict(entry.options)
    if options.get(MODE, DISABLED) == DISABLED:
        try:
            resolve_key(EXISTING, options, hass.config_entries.async_entries(SOURCE_DOMAIN))
        except CloudError:
            pass
        else:
            options[MODE] = EXISTING
    hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True
