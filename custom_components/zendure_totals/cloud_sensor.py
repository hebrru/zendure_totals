"""Optional Cloud connection diagnostic."""
from __future__ import annotations

from time import monotonic

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from . import DOMAIN, INTEGRATION_VERSION
from .cloud import CloudError, DISABLED, MODE
from .cloud_ha import check_cloud


class ZendureCloudStatusSensor(SensorEntity):
    """Cloud state separate from local aggregation."""

    _attr_has_entity_name = True
    _attr_translation_key = "cloud_status"
    _attr_unique_id = "zendure_totals_cloud_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cloud-outline"
    _attr_should_poll = True
    _attr_native_value = "disabled"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "disabled", "connected", "missing_key", "malformed_key", "ambiguous_key",
        "source_unavailable", "api_rejected", "cannot_connect", "invalid_response",
        "invalid_mode",
    ]

    def __init__(self, entry):
        self._entry = entry
        self._last_check = None
        self._last_mode = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "totals")},
            name="Zendure Totals",
            sw_version=INTEGRATION_VERSION,
        )
        self._attr_extra_state_attributes = {"mode": DISABLED, "device_count": None}

    async def async_update(self):
        options = self._entry.options
        mode = options.get(MODE, DISABLED)
        now = monotonic()
        if mode == self._last_mode and self._last_check is not None and now - self._last_check < 300:
            return
        self._last_check = now
        self._last_mode = mode
        self._attr_extra_state_attributes = {"mode": mode, "device_count": None}
        try:
            count = await check_cloud(self.hass, mode, options)
        except CloudError as err:
            self._attr_native_value = str(err)
        except Exception:
            self._attr_native_value = "cannot_connect"
        else:
            self._attr_native_value = "disabled" if count is None else "connected"
            self._attr_extra_state_attributes["device_count"] = count
