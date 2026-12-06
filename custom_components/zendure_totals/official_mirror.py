"""Event-driven proxies of the official Zendure HA entities.

No extra MQTT connection, account login or power-control loop is created.
Commands are delegated to the exact official entity, never to an inferred ID.
"""
from __future__ import annotations

from datetime import date, datetime
from math import isfinite

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from . import DOMAIN, SOURCE_DOMAIN

def mirror_identifier(device):
    # Source registry identity is local and stable across reloads, and cannot
    # collide with identifiers owned by the official integration.
    return (DOMAIN, "official_" + device.id)


def mirror_device_info(device, parent=None):
    info = DeviceInfo(
        identifiers={mirror_identifier(device)},
        name=device.name_by_user or device.name or device.model or "Zendure",
        manufacturer=device.manufacturer or "Zendure",
        model=device.model,
        sw_version=device.sw_version,
        hw_version=device.hw_version,
    )
    if parent is not None:
        info["via_device"] = mirror_identifier(parent)
    return info


class MirrorBase:
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, source, device, parent=None):
        self._source = source
        self._present = True
        self._unsub_source = None
        self._attr_unique_id = "official_" + source.unique_id
        self._attr_device_info = mirror_device_info(device, parent)
        self._attr_name = source.name or getattr(source, 'original_name', None) or source.translation_key or source.entity_id.split(".", 1)[1]
        self._attr_icon = source.icon or getattr(source, 'original_icon', None)
        self._attr_entity_category = source.entity_category
        self._attr_suggested_object_id = "zt_" + source.entity_id.split(".", 1)[1]
        self._attr_extra_state_attributes = {"source_entity": source.entity_id}

    @property
    def source_state(self):
        return self.hass.states.get(self._source.entity_id) if getattr(self, 'hass', None) is not None else None

    @property
    def source_value(self):
        state = self.source_state
        return state.state if state else None

    def attr(self, key, default=None):
        state = self.source_state
        if state is not None and key in state.attributes:
            return state.attributes[key]
        return (self._source.capabilities or {}).get(key, default)

    @property
    def available(self):
        return self._present and self.source_value not in (None, "unavailable", "unknown")

    @property
    def device_class(self):
        return self.attr("device_class", self._source.device_class or getattr(self._source, 'original_device_class', None))

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._subscribe()
        self.async_on_remove(self._unsubscribe)

    @callback
    def _unsubscribe(self):
        if self._unsub_source:
            self._unsub_source()
            self._unsub_source = None

    @callback
    def _subscribe(self):
        self._unsubscribe()
        self._unsub_source = async_track_state_change_event(
            self.hass, [self._source.entity_id], self._source_changed
        )

    @callback
    def _source_changed(self, event):
        self.async_write_ha_state()

    @callback
    def bind(self, source):
        renamed = source.entity_id != self._source.entity_id
        self._source = source
        self._present = True
        self._attr_extra_state_attributes = {"source_entity": source.entity_id}
        if getattr(self, 'hass', None) is not None and self._unsub_source is not None:
            if renamed:
                self._subscribe()
            self.async_write_ha_state()

    @callback
    def set_missing(self):
        self._present = False
        if getattr(self, 'hass', None) is not None and self._unsub_source is not None:
            self.async_write_ha_state()

    async def _command(self, service, **data):
        registry = er.async_get(self.hass)
        source = registry.async_get(self._source.entity_id)
        if (not self.available or source is None or source.platform != SOURCE_DOMAIN
                or source.unique_id != self._source.unique_id or source.disabled_by is not None):
            raise HomeAssistantError("La commande Zendure officielle est indisponible.")
        await self.hass.services.async_call(
            source.domain, service, {"entity_id": source.entity_id, **data}, blocking=True
        )


class MirrorSensor(MirrorBase, SensorEntity):
    @property
    def native_unit_of_measurement(self):
        return self.attr("unit_of_measurement", getattr(self._source, 'unit_of_measurement', None))

    @property
    def options(self):
        return self.attr("options") if self.device_class == "enum" else None

    @property
    def native_value(self):
        value = self.source_value
        if value in (None, "unknown", "unavailable"):
            return None
        try:
            if self.device_class == "timestamp":
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            if self.device_class == "date":
                return date.fromisoformat(value)
            if self.device_class == "enum":
                return value
            if self.native_unit_of_measurement or self.device_class:
                number = float(value)
                if not isfinite(number):
                    return None
                return int(number) if number.is_integer() else number
        except (ValueError, TypeError):
            return None if self.native_unit_of_measurement or self.device_class else value
        return value


class MirrorBinarySensor(MirrorBase, BinarySensorEntity):
    @property
    def is_on(self):
        return self.source_value == "on" if self.available else None


class MirrorSwitch(MirrorBase, SwitchEntity):
    @property
    def is_on(self):
        return self.source_value == "on" if self.available else None

    async def async_turn_on(self, **kwargs):
        await self._command("turn_on")

    async def async_turn_off(self, **kwargs):
        await self._command("turn_off")


class MirrorNumber(MirrorBase, NumberEntity):
    @property
    def native_value(self):
        try:
            value = float(self.source_value)
            return value if isfinite(value) else None
        except (ValueError, TypeError):
            return None

    @property
    def native_min_value(self):
        return self.attr("min", 0)

    @property
    def native_max_value(self):
        return self.attr("max", 0)

    @property
    def native_step(self):
        return self.attr("step", 1)

    @property
    def native_unit_of_measurement(self):
        return self.attr("unit_of_measurement", getattr(self._source, 'unit_of_measurement', None))

    @property
    def mode(self):
        return self.attr("mode", "auto")

    async def async_set_native_value(self, value):
        if not isfinite(value) or not self.native_min_value <= value <= self.native_max_value:
            raise HomeAssistantError("Consigne Zendure hors plage.")
        await self._command("set_value", value=value)


class MirrorSelect(MirrorBase, SelectEntity):
    @property
    def options(self):
        return list(self.attr("options", []))

    @property
    def current_option(self):
        return self.source_value if self.source_value in self.options else None

    async def async_select_option(self, option):
        if option not in self.options:
            raise HomeAssistantError("Option Zendure non disponible.")
        await self._command("select_option", option=option)


class MirrorButton(MirrorBase, ButtonEntity):
    @property
    def available(self):
        # A never-pressed button legitimately has the state unknown.
        return self._present and self.source_value not in (None, "unavailable")

    async def async_press(self):
        await self._command("press")


MIRRORS = {
    "sensor": MirrorSensor, "binary_sensor": MirrorBinarySensor,
    "switch": MirrorSwitch, "number": MirrorNumber,
    "select": MirrorSelect, "button": MirrorButton,
}


def setup_mirrors(hass, entry, async_add_entities, domain):
    """Discover once, then only on official registry topology changes."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    entities = {}
    known = set()
    cancel = None
    closed = False

    @callback
    def refresh(_=None):
        nonlocal cancel, known
        cancel = None
        if closed:
            return
        source_entries = [
            item for item in registry.entities.values()
            if item.platform == SOURCE_DOMAIN and item.device_id
        ]
        source_device_ids = {item.device_id for item in source_entries}
        known = {item.entity_id for item in source_entries}
        candidates = {}
        for item in source_entries:
            if item.domain != domain or item.disabled_by is not None:
                continue
            device = devices.async_get(item.device_id)
            if device is None:
                continue
            parent = devices.async_get(device.via_device_id) if device.via_device_id in source_device_ids else None
            candidates[item.unique_id] = (item, device, parent)
        new = []
        for key, entity in entities.items():
            if key in candidates:
                entity.bind(candidates[key][0])
            else:
                entity.set_missing()
        for key in candidates.keys() - entities.keys():
            entity = MIRRORS[domain](*candidates[key])
            entities[key] = entity
            new.append(entity)
        if new:
            async_add_entities(new)

    @callback
    def changed(event):
        nonlocal cancel
        eid = event.data.get("entity_id")
        if not eid:
            return
        item = registry.async_get(eid)
        if eid not in known and (item is None or item.platform != SOURCE_DOMAIN):
            return
        if cancel is None and not closed:
            cancel = async_call_later(hass, 1, refresh)

    @callback
    def stop():
        nonlocal cancel, closed
        closed = True
        if cancel:
            cancel()
            cancel = None

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, changed))
    entry.async_on_unload(stop)
    refresh()
