"""Home Assistant bridge for read-only Cloud discovery."""
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud import CloudError, SOURCE_DOMAIN, read_device_count, resolve_key


async def check_cloud(hass, mode, options):
    key = resolve_key(mode, options, hass.config_entries.async_entries(SOURCE_DOMAIN))
    if key is None:
        return None
    try:
        # Use the public Zendure-HA protocol constant; no new MQTT session.
        from custom_components.zendure_ha.const import CONF_HAKEY
    except ImportError:
        raise CloudError("source_unavailable") from None
    return await read_device_count(async_get_clientsession(hass), key, CONF_HAKEY)
