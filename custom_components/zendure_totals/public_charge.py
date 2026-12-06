"""Explicit opt-in and registry-based identity for experimental recharge."""
from dataclasses import dataclass
import re
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from . import DOMAIN, SOURCE_DOMAIN

ENABLE = "experimental_priority_charge"
FIELDS = {key: "charge_grid_" + key for key in ("fast", "active", "voltage", "current")}

def charge_options(options):
    if options.get(ENABLE) is not True:
        raise HomeAssistantError("Recharge expérimentale non activée")
    out = {k: options.get(v, "") for k,v in FIELDS.items()}
    if not all(isinstance(v, str) and re.fullmatch(r"sensor\.[a-z0-9_]+", v) for v in out.values()) or len(set(out.values())) != 4:
        raise HomeAssistantError("Configurer quatre capteurs réseau distincts")
    return out

@dataclass(frozen=True)
class SolarFlow:
    stem: str
    serial: str
    hems: str
    soc: str
    draw: str
    limit: str
    maximum_soc: str
    mode: str
    output: str

def discover_units(hass, entry):
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    ids = {e.device_id for e in entities.entities.values()
           if e.platform == SOURCE_DOMAIN and e.translation_key == "input_limit" and not e.disabled_by}
    return sorted(i for i in ids if i and (d := devices.async_get(i)) is not None
                  and (d.model or "").strip().lower() in {"solarflow 2400 ac", "solarflow 2400 ac+"})

def resolve_unit(hass, entry, device_id):
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    dev = devices.async_get(device_id)
    if dev is None or (dev.model or "").strip().lower() not in {"solarflow 2400 ac", "solarflow 2400 ac+"}:
        raise HomeAssistantError("SolarFlow absent ou incompatible")
    serial = (dev.serial_number or "").strip().upper()
    if not serial:
        raise HomeAssistantError("Identité SolarFlow indisponible")
    def entity(domain, key):
        matches = [e.entity_id for e in registry.entities.values()
                   if e.device_id == device_id and e.platform == SOURCE_DOMAIN and e.domain == domain
                   and e.translation_key == key and not e.disabled_by]
        if len(matches) != 1:
            raise HomeAssistantError(f"Entité Zendure manquante ou ambiguë : {key}")
        return matches[0]
    hems = registry.async_get_entity_id("switch", DOMAIN, "hems_membership_" + serial)
    h = registry.async_get(hems) if hems else None
    if not h or h.config_entry_id != entry.entry_id or h.disabled_by:
        raise HomeAssistantError("Interrupteur HEMS non configuré")
    return SolarFlow(device_id, serial, hems, entity("sensor","electric_level"), entity("sensor","grid_input_power"),
                     entity("number","input_limit"), entity("number","soc_set"), entity("select","ac_mode"),
                     entity("number","output_limit"))
