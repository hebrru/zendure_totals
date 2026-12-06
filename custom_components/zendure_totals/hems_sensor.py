"""HA sensors for observed HEMS activity and estimated calibration."""
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from . import DOMAIN, INTEGRATION_VERSION
from .hems_inventory import discover, snapshot


class ZendureHemsObservationSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = True
    _attr_available = False

    def __init__(self, kind, icon):
        self.kind = kind
        self._attr_translation_key = kind
        self._attr_unique_id = "zendure_totals_" + kind
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "totals")},
            name="Zendure Totals", sw_version=INTEGRATION_VERSION,
        )
        if kind == "next_calibration_estimate":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    async def async_update(self):
        registry = er.async_get(self.hass)
        groups = discover(registry.entities.values())
        devices = dr.async_get(self.hass)
        names = {}
        for device_id in groups:
            device = devices.async_get(device_id)
            if device:
                names[device_id] = device.name_by_user or device.name or device_id
        result = snapshot(groups, self.hass.states, names)
        self._attr_native_value = result[self.kind]
        self._attr_available = bool(result["device_count"])
        if self.kind == "calibration_active":
            self._attr_available = self._attr_available and result["calibration_unknown"] < result["device_count"]
        if self.kind == "hems_observed":
            self._attr_available = self._attr_available and any(row["hems_activity"] != "unknown" for row in result["devices"])
        if self.kind == "next_calibration_estimate":
            self._attr_available = result[self.kind] is not None
        self._attr_extra_state_attributes = {
            "device_count": result["device_count"],
            "calibration_unknown": result["calibration_unknown"],
            "hems_membership_verified": False,
            "devices": result["devices"],
        }


def observation_sensors():
    return [
        ZendureHemsObservationSensor("hems_observed", "mdi:home-lightning-bolt-outline"),
        ZendureHemsObservationSensor("calibration_active", "mdi:battery-clock-outline"),
        ZendureHemsObservationSensor("next_calibration_estimate", "mdi:calendar-clock"),
    ]
