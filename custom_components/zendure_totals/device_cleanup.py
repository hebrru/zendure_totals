"""Remove only empty legacy SolarFlow duplicates owned by this integration."""
import logging
from homeassistant.helpers import device_registry as dr, entity_registry as er

_LOGGER = logging.getLogger(__name__)


def remove_empty_legacy_devices(hass, entry):
    registry = dr.async_get(hass)
    entities = er.async_get(hass)
    owned_ids = {d.id for d in dr.async_entries_for_config_entry(registry, entry.entry_id)}
    source_ids = {e.entry_id for e in hass.config_entries.async_entries("zendure_ha")}
    devices = list(registry.devices.values())
    used = {e.device_id for e in entities.entities.values() if e.device_id}
    parents = {d.via_device_id for d in devices if d.via_device_id}
    official = [d for d in devices if d.config_entry_id in source_ids and d.id in used]
    for device in devices:
        if (device.id not in owned_ids or device.config_entry_id != entry.entry_id
                or device.id in used or device.id in parents or device.model
                or not (device.name or "").lower().startswith("solarflow")
                or device.connections or device.area_id or device.labels or device.name_by_user
                or not device.identifiers
                or any(domain != "zendure_ha" for domain, _ in device.identifiers)):
            continue
        matches = [source for source in official if device.identifiers <= source.identifiers]
        if len(matches) != 1:
            continue
        mirror_id = ("zendure_totals", "official_" + matches[0].id)
        mirrors = [d for d in devices if d.id in owned_ids and d.id in used and mirror_id in d.identifiers]
        if len(mirrors) != 1:
            continue
        # The registry is accessed synchronously on HA's event loop. There
        # is no yield between the checks and the official removal call.
        registry.async_remove_device(device.id)
        _LOGGER.info("Removed empty legacy SolarFlow duplicate: %s", device.name)
