"""Zendure Totals custom integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

DOMAIN = "zendure_totals"
SOURCE_DOMAIN = "zendure_ha"
INTEGRATION_VERSION = "1.1.4"
PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Zendure Totals from a config entry."""
    from .sensor import ZendureTotalsManager

    manager = ZendureTotalsManager(hass)
    manager.start()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Zendure Totals config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    manager = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if manager is not None:
        manager.stop()
    return True
