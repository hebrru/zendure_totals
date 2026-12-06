"""Home Assistant controls for observing calibration and grid power."""
from __future__ import annotations

from math import isfinite

from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .calibration_guard import assess_calibrations

from . import DOMAIN

LIMITS = ["6 kVA", "9 kVA", "12 kVA"]
METER_INPUTS = {
    "soutirage_w": "sensor.grid_import_power",
    "injection_w": "sensor.grid_export_power",
}


class RechargeMonitoring:
    """Track configuration without an account session or electrical commands."""

    enabled = False
    subscribed_power = LIMITS[0]


class RechargeEntity:
    _attr_has_entity_name = True
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, "totals")}, name="Zendure Totals")

    def __init__(self, monitoring):
        self.monitoring = monitoring


class RechargeMonitoringSwitch(RechargeEntity, SwitchEntity, RestoreEntity):
    _attr_unique_id = "recharge_monitoring_enabled"
    _attr_name = "Surveiller les calibrages"
    _attr_extra_state_attributes = {"surveillance_configuree": True}

    @property
    def is_on(self):
        return self.monitoring.enabled

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        previous = await self.async_get_last_state()
        # Enable the requested observation once. Subsequent choices are restored.
        self.monitoring.enabled = (
            previous is None
            or not previous.attributes.get("surveillance_configuree")
            or previous.state == STATE_ON
        )

    async def async_turn_on(self, **kwargs):
        self.monitoring.enabled = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        self.monitoring.enabled = False
        self.async_write_ha_state()


class SubscribedPowerSelect(RechargeEntity, SelectEntity, RestoreEntity):
    _attr_unique_id = "recharge_subscribed_power"
    _attr_name = "Puissance souscrite EDF"
    _attr_options = LIMITS

    @property
    def current_option(self):
        return self.monitoring.subscribed_power

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        previous = await self.async_get_last_state()
        if previous is not None and previous.state in LIMITS:
            self.monitoring.subscribed_power = previous.state

    async def async_select_option(self, option):
        self.monitoring.subscribed_power = option
        self.async_write_ha_state()


class RechargeMonitoringSensor(RechargeEntity, SensorEntity):
    _attr_unique_id = "recharge_monitoring_state"
    _attr_name = "Suivi de la recharge"
    _attr_should_poll = True

    _last_alert = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        registry = er.async_get(self.hass)
        watched = []
        meter = self._meter_id()
        if meter:
            watched.append(meter)
        for domain, unique_id in (
            ("sensor", "zendure_totals_calibration_active"),
            ("switch", "recharge_monitoring_enabled"),
            ("select", "recharge_subscribed_power"),
        ):
            if entity_id := registry.async_get_entity_id(domain, DOMAIN, unique_id):
                watched.append(entity_id)
        self.async_on_remove(
            async_track_state_change_event(self.hass, watched, self._source_updated)
        )

    @callback
    def _source_updated(self, event):
        self.async_schedule_update_ha_state(force_refresh=True)

    async def async_update(self):
        calibration_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, "zendure_totals_calibration_active"
        )
        calibration = self.hass.states.get(calibration_id) if calibration_id else None
        active = None
        if calibration is not None and calibration.state.isdigit():
            active = int(calibration.state)
        self._attr_native_value = (
            "Désactivé" if not self.monitoring.enabled
            else "Mesure indisponible" if active is None
            else "Calibrages simultanés" if active > 1
            else "Un calibrage en cours" if active == 1
            else "Aucun calibrage signalé"
        )
        meter_id = self._meter_id()
        meter = self.hass.states.get(meter_id) if meter_id else None
        measured = None
        if meter is not None and meter.attributes.get("unit_of_measurement") == "W":
            try:
                value = float(meter.state)
            except (TypeError, ValueError):
                pass
            else:
                measured = value if isfinite(value) else None

        if measured is not None:
            source = "Zendure Smart Meter 3CT-S"
            grid = {"soutirage_w": max(measured, 0), "injection_w": max(-measured, 0)}
        else:
            source = None
            grid = {name: None for name in METER_INPUTS}
        rows = calibration.attributes.get("devices", []) if calibration is not None else []
        queue, warning_w, alert = assess_calibrations(
            rows,
            now=dt_util.utcnow(),
            imported_w=max(measured, 0) if measured is not None else None,
            subscribed_kva=int(self.monitoring.subscribed_power.split()[0]),
        )
        if self.monitoring.enabled and alert:
            self._attr_native_value = alert
            if alert != self._last_alert:
                names = ", ".join(item["solarflow"] for item in queue)
                power = f"{max(measured, 0):.0f} W" if measured is not None else "indisponible"
                await self.hass.services.async_call(
                    "persistent_notification", "create",
                    {
                        "notification_id": "zendure_calibration_guard",
                        "title": "Zendure : surveiller le calibrage",
                        "message": f"{alert}. SolarFlow concernés : {names}. Soutirage 3CT : {power}.",
                    },
                )
            self._last_alert = alert
        else:
            self._last_alert = None
            if self.monitoring.enabled and active == 0 and queue:
                self._attr_native_value = "Calibrage à surveiller"

        self._attr_extra_state_attributes = {
            "ordre_de_passage_indicatif": queue,
            "seuil_alerte_actif_w": warning_w,
            "abonnement": self.monitoring.subscribed_power,
            "calibrages_signales": active,
            "origine_puissance": source,
            **grid,
        }

    def _meter_id(self):
        entries = self.hass.config_entries.async_entries(DOMAIN)
        configured = entries[0].options.get("charge_grid_fast") if len(entries) == 1 else None
        return configured if isinstance(configured, str) and configured.startswith("sensor.") else None

    def _active_power(self, entity_id):
        state = self.hass.states.get(entity_id)
        if state is None or state.attributes.get("unit_of_measurement") != "W":
            return None
        try:
            value = float(state.state)
        except (ValueError, TypeError):
            return None
        return value if isfinite(value) and value >= 0 else None
