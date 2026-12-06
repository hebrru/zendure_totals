"""Automatic aggregate sensors for Zendure HA."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import DOMAIN, INTEGRATION_VERSION, SOURCE_DOMAIN

_LOGGER = logging.getLogger(__name__)

LEGACY_ENTITIES: dict[str, str] = {
    "sensor.zendure_batterie_charge_totale": "zendure_batterie_charge_totale",
    "sensor.zendure_puissance_entree_totale": "zendure_puissance_entree_totale",
    "sensor.zendure_puissance_sortie_totale": "zendure_puissance_sortie_totale",
    "sensor.zendure_temps_restant_ui": "zendure_temps_restant_ui",
}

MODEL_CAPACITY_KWH: dict[str, float] = {
    "AB1000": 0.96,
    "AB1000S": 0.96,
    "AB2000": 1.92,
    "AB2000S": 1.92,
    "AB2000X": 1.92,
    "AB3000": 2.88,
    "AB3000L": 2.88,
    "AIO2400": 2.40,
    "I2400": 2.40,
    "I8000": 8.00,
}

UPDATE_GROUPS_BY_UNIQUE_ID: dict[str, tuple[str, ...]] = {
    "zendure_batterie_charge_totale": ("battery",),
    "zendure_puissance_entree_totale": ("power",),
    "zendure_puissance_sortie_totale": ("power",),
    "zendure_temps_restant_ui": ("battery", "power"),
    "zendure_capacite_totale": ("topology",),
    "zendure_energie_stockee_totale": ("battery",),
    "zendure_puissance_nette_totale": ("power",),
    "zendure_batteries_detectees": ("battery", "topology"),
    "zendure_solarflow_detectes": ("topology",),
}


@dataclass(slots=True)
class BatterySource:
    """A battery discovered through the zendure_ha registries."""

    device_id: str
    model: str
    capacity_kwh: float
    soc_entity_id: str
    via_device_id: str | None
    state_entity_id: str | None = None
    power_entity_id: str | None = None


class ZendureTotalsManager:
    """Discover zendure_ha entities and calculate global totals."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.batteries: list[BatterySource] = []
        self.charge_by_hub: dict[str, str] = {}
        self.discharge_by_hub: dict[str, str] = {}
        self.hub_device_ids: set[str] = set()
        self.source_device_ids: set[str] = set()
        self.watched_entity_ids: set[str] = set()
        self.soc_entity_ids: set[str] = set()
        self.power_entity_ids: set[str] = set()
        self.listeners: dict[str, set[Callable[[], None]]] = {
            "battery": set(),
            "power": set(),
            "topology": set(),
        }
        self._unsubs: list[Callable[[], None]] = []
        self._state_unsub: Callable[[], None] | None = None
        self._rediscovery_unsub: Callable[[], None] | None = None
        self._power_notify_unsub: Callable[[], None] | None = None
        self._battery_notify_unsub: Callable[[], None] | None = None
        self._refresh_discovery()

    @callback
    def start(self) -> None:
        """Listen only to relevant Zendure source entities and registry changes."""
        self._unsubs.append(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed
            )
        )
        self._resubscribe_state_changes()
    @callback
    def stop(self) -> None:
        """Stop listeners and pending coalesced updates."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for attr in ("_state_unsub", "_rediscovery_unsub", "_power_notify_unsub", "_battery_notify_unsub"):
            unsub = getattr(self, attr)
            if unsub is not None:
                unsub()
                setattr(self, attr, None)
        for listeners in self.listeners.values():
            listeners.clear()

    @callback
    def add_listener(
        self, groups: tuple[str, ...], listener: Callable[[], None]
    ) -> Callable[[], None]:
        for group in groups:
            self.listeners[group].add(listener)

        @callback
        def remove_listener() -> None:
            for group in groups:
                self.listeners[group].discard(listener)

        return remove_listener

    @callback
    def _notify(self, *groups: str) -> None:
        callbacks: set[Callable[[], None]] = set()
        for group in groups:
            callbacks.update(self.listeners[group])
        for listener in callbacks:
            listener()

    @callback
    def _resubscribe_state_changes(self) -> None:
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        entity_ids = self.soc_entity_ids | self.power_entity_ids
        if entity_ids:
            self._state_unsub = async_track_state_change_event(
                self.hass, entity_ids, self._state_changed
            )

    @callback
    def _state_changed(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        if entity_id in self.soc_entity_ids and self._battery_notify_unsub is None:
            self._battery_notify_unsub = async_call_later(
                self.hass, 0.5, self._flush_battery_updates
            )
        if entity_id in self.power_entity_ids and self._power_notify_unsub is None:
            self._power_notify_unsub = async_call_later(
                self.hass, 0.25, self._flush_power_updates
            )

    @callback
    def _flush_battery_updates(self, _now: Any) -> None:
        self._battery_notify_unsub = None
        self._notify("battery")

    @callback
    def _flush_power_updates(self, _now: Any) -> None:
        self._power_notify_unsub = None
        self._notify("power")

    @callback
    def _registry_changed(self, event: Event) -> None:
        """Rediscover only for relevant Zendure entity creation/removal."""
        action = event.data.get("action")
        entity_id = event.data.get("entity_id")
        if action not in ("create", "remove") or not entity_id:
            return

        if action == "create":
            entry = er.async_get(self.hass).async_get(entity_id)
            if entry is None or entry.platform != SOURCE_DOMAIN:
                return
        elif entity_id not in self.watched_entity_ids:
            return

        if self._rediscovery_unsub is not None:
            self._rediscovery_unsub()
        self._rediscovery_unsub = async_call_later(
            self.hass, 2.0, self._run_rediscovery
        )

    @callback
    def _run_rediscovery(self, _now: Any) -> None:
        """Refresh topology once after add/remove activity has settled."""
        self._rediscovery_unsub = None
        self._refresh_discovery()
        self._resubscribe_state_changes()
        self._notify("battery", "power", "topology")

    def _capacity_for_device(self, device: dr.DeviceEntry) -> float:
        model = (device.model or "").strip().upper()
        if model in MODEL_CAPACITY_KWH:
            return MODEL_CAPACITY_KWH[model]

        # Same serial families as zendure_ha, used only as a fallback.
        sn = (device.serial_number or "").strip().upper()
        if not sn:
            return 0.0
        if sn.startswith(("F", "G")):
            return 2.88
        if sn.startswith("J"):
            return 2.40
        if sn.startswith("C"):
            return 1.92
        if sn.startswith("A"):
            return 2.40 if len(sn) > 3 and sn[3] == "3" else 0.96
        if sn.startswith("B"):
            return 0.96
        return 0.0

    @callback
    def _refresh_discovery(self) -> None:
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)

        soc_by_device: dict[str, str] = {}
        state_by_device: dict[str, str] = {}
        power_by_device: dict[str, str] = {}
        charge_by_hub: dict[str, str] = {}
        discharge_by_hub: dict[str, str] = {}
        source_device_ids: set[str] = set()

        for entry in entity_registry.entities.values():
            if entry.platform != SOURCE_DOMAIN or not entry.device_id:
                continue
            source_device_ids.add(entry.device_id)
            if not entry.entity_id.startswith("sensor."):
                continue

            unique_id = str(entry.unique_id or "")
            if unique_id.endswith("_soc_level"):
                soc_by_device[entry.device_id] = entry.entity_id
            elif unique_id.endswith("_output_pack_power"):
                charge_by_hub[entry.device_id] = entry.entity_id
            elif unique_id.endswith("_pack_input_power"):
                discharge_by_hub[entry.device_id] = entry.entity_id
            elif unique_id.endswith("_state"):
                state_by_device[entry.device_id] = entry.entity_id
            elif unique_id.endswith("_power"):
                power_by_device[entry.device_id] = entry.entity_id

        batteries: list[BatterySource] = []
        soc_watched: set[str] = set()
        power_watched: set[str] = set(charge_by_hub.values()) | set(discharge_by_hub.values())
        hub_device_ids: set[str] = set(charge_by_hub) | set(discharge_by_hub)

        for device_id in source_device_ids:
            device = device_registry.async_get(device_id)
            if device is None:
                continue
            model = (device.model or "").strip().upper()
            if model.startswith("SOLARFLOW"):
                hub_device_ids.add(device_id)

        for device_id, soc_entity_id in soc_by_device.items():
            device = device_registry.async_get(device_id)
            if device is None:
                continue
            capacity = self._capacity_for_device(device)
            if capacity <= 0:
                continue

            model = (device.model or "").strip() or "Unknown"
            source = BatterySource(
                device_id=device_id,
                model=model,
                capacity_kwh=capacity,
                soc_entity_id=soc_entity_id,
                via_device_id=device.via_device_id,
                state_entity_id=state_by_device.get(device_id),
                power_entity_id=power_by_device.get(device_id),
            )
            batteries.append(source)
            soc_watched.add(soc_entity_id)
            if model.strip().upper() == "I2400":
                if source.state_entity_id:
                    power_watched.add(source.state_entity_id)
                if source.power_entity_id:
                    power_watched.add(source.power_entity_id)

        self.batteries = sorted(batteries, key=lambda item: (item.model, item.device_id))
        self.charge_by_hub = charge_by_hub
        self.discharge_by_hub = discharge_by_hub
        self.hub_device_ids = hub_device_ids
        self.source_device_ids = source_device_ids
        self.soc_entity_ids = soc_watched
        self.power_entity_ids = power_watched
        self.watched_entity_ids = soc_watched | power_watched

    def _number(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def battery_info(self) -> dict[str, Any]:
        """Return weighted SOC, stored energy, capacity and battery details."""
        device_registry = dr.async_get(self.hass)
        total_capacity = 0.0
        valid_capacity = 0.0
        stored = 0.0
        valid = 0
        models: dict[str, int] = {}
        details: list[dict[str, Any]] = []

        for battery in self.batteries:
            total_capacity += battery.capacity_kwh
            models[battery.model] = models.get(battery.model, 0) + 1
            soc = self._number(battery.soc_entity_id)
            if soc is not None and 0 <= soc <= 100:
                valid_capacity += battery.capacity_kwh
                stored += battery.capacity_kwh * soc / 100.0
                valid += 1

            device = device_registry.async_get(battery.device_id)
            details.append(
                {
                    "name": (
                        (device.name_by_user or device.name)
                        if device is not None
                        else battery.device_id
                    ),
                    "model": battery.model,
                    "capacity_kwh": round(battery.capacity_kwh, 3),
                    "soc": round(soc, 1) if soc is not None and 0 <= soc <= 100 else None,
                    "soc_entity": battery.soc_entity_id,
                }
            )

        soc_total = (stored / valid_capacity * 100.0) if valid_capacity > 0 else 0.0
        return {
            "soc": round(soc_total, 1),
            "stored_kwh": round(stored, 3),
            "capacity_kwh": round(total_capacity, 3),
            "capacity_valid_kwh": round(valid_capacity, 3),
            "battery_count": len(self.batteries),
            "battery_count_valid": valid,
            "models": models,
            "data_complete": valid == len(self.batteries),
            "batteries": details,
        }

    def power_info(self) -> dict[str, float]:
        """Return raw directional power and the single global net direction."""
        raw_charge = 0.0
        raw_discharge = 0.0

        internal_by_parent: dict[str, list[BatterySource]] = {}
        for battery in self.batteries:
            if battery.model.strip().upper() != "I2400" or not battery.via_device_id:
                continue
            internal_by_parent.setdefault(battery.via_device_id, []).append(battery)

        hub_ids = (
            set(self.hub_device_ids)
            | set(self.charge_by_hub)
            | set(self.discharge_by_hub)
            | set(internal_by_parent)
        )

        for hub_id in hub_ids:
            charge = self._number(self.charge_by_hub.get(hub_id))
            discharge = self._number(self.discharge_by_hub.get(hub_id))

            # Prefer SolarFlow directional sensors. They avoid double-counting packs.
            if charge is not None or discharge is not None:
                raw_charge += max(charge or 0.0, 0.0)
                raw_discharge += max(discharge or 0.0, 0.0)
                continue

            # Fallback for an AC2400+ when only its internal I2400 is usable.
            for battery in internal_by_parent.get(hub_id, []):
                power = self._number(battery.power_entity_id)
                state = self._number(battery.state_entity_id)
                if power is None or state is None:
                    continue
                power = abs(power)
                state_code = int(state)
                if state_code == 1:
                    raw_charge += power
                elif state_code == 2:
                    raw_discharge += power

        net = raw_charge - raw_discharge
        charge_total = max(net, 0.0)
        discharge_total = max(-net, 0.0)
        return {
            "charge_w": round(charge_total, 0),
            "discharge_w": round(discharge_total, 0),
            "net_w": round(net, 0),
            "raw_charge_w": round(raw_charge, 0),
            "raw_discharge_w": round(raw_discharge, 0),
        }

    def hub_info(self) -> dict[str, Any]:
        """Return discovered SolarFlow diagnostics."""
        device_registry = dr.async_get(self.hass)
        hubs: list[dict[str, Any]] = []
        for device_id in sorted(self.hub_device_ids):
            device = device_registry.async_get(device_id)
            hubs.append(
                {
                    "name": (
                        (device.name_by_user or device.name)
                        if device is not None
                        else device_id
                    ),
                    "model": (device.model if device is not None else None),
                    "charge_entity": self.charge_by_hub.get(device_id),
                    "discharge_entity": self.discharge_by_hub.get(device_id),
                }
            )
        return {"solarflow_count": len(self.hub_device_ids), "solarflows": hubs}

    def remaining_info(self) -> dict[str, Any]:
        """Return global remaining-time information."""
        battery = self.battery_info()
        power = self.power_info()
        stored = float(battery["stored_kwh"])

        # If one battery has no valid SOC, do not invent its stored energy.
        if battery["data_complete"]:
            target_capacity = float(battery["capacity_kwh"])
        else:
            target_capacity = float(battery["capacity_valid_kwh"])

        mode = "repos"
        used_power = 0.0
        hours = 0.0
        if power["discharge_w"] > 10 and stored > 0:
            mode = "decharge"
            used_power = power["discharge_w"]
            hours = stored / (used_power / 1000.0)
        elif power["charge_w"] > 10 and target_capacity > stored:
            mode = "charge"
            used_power = power["charge_w"]
            hours = (target_capacity - stored) / (used_power / 1000.0)

        minutes = int(round(hours * 60.0)) if hours > 0 else 0
        if minutes <= 0:
            return {
                "text": "--",
                "mode": mode,
                "power": round(used_power, 0),
                "end_time": "--",
                "minutes": 0,
            }

        days = minutes // 1440
        rem = minutes % 1440
        hrs = rem // 60
        mins = rem % 60
        if days > 0:
            text = f"{days}j {hrs}h"
        elif hrs > 0:
            text = f"{hrs}h {mins:02d}min"
        else:
            text = f"{mins}min"

        end_dt = dt_util.now() + timedelta(minutes=minutes)
        end_time = (
            end_dt.strftime("%d/%m %H:%M")
            if minutes >= 1440
            else end_dt.strftime("%H:%M")
        )
        return {
            "text": text,
            "mode": mode,
            "power": round(used_power, 0),
            "end_time": end_time,
            "minutes": minutes,
        }


def _migrate_legacy_registry_entries(hass: HomeAssistant) -> None:
    """Remove only the four obsolete template entries so their IDs are reused."""
    registry = er.async_get(hass)
    for entity_id, unique_id in LEGACY_ENTITIES.items():
        entry = registry.async_get(entity_id)
        if entry is None:
            continue
        if entry.platform == "template" and entry.unique_id == unique_id:
            _LOGGER.info("Migrating legacy template registry entry %s", entity_id)
            registry.async_remove(entity_id)
        elif entry.platform not in (DOMAIN,):
            _LOGGER.warning(
                "Entity id %s is owned by platform %s; it will not be removed",
                entity_id,
                entry.platform,
            )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Zendure Totals sensors from the integration config entry."""
    from .official_mirror import setup_mirrors
    setup_mirrors(hass, entry, async_add_entities, 'sensor')
    _migrate_legacy_registry_entries(hass)
    manager: ZendureTotalsManager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            ZendureBatteryTotalSensor(manager),
            ZendureChargePowerSensor(manager),
            ZendureDischargePowerSensor(manager),
            ZendureRemainingTimeSensor(manager),
            ZendureCapacitySensor(manager),
            ZendureStoredEnergySensor(manager),
            ZendureNetPowerSensor(manager),
            ZendureBatteryCountSensor(manager),
            ZendureSolarFlowCountSensor(manager),
        ]
    )

    # A missing optional Cloud dependency must not disable local totals.
    try:
        from .cloud_sensor import ZendureCloudStatusSensor
    except ImportError:
        _LOGGER.warning("Optional Zendure Cloud diagnostic unavailable")
    else:
        async_add_entities([ZendureCloudStatusSensor(entry)])

    from .hems_sensor import observation_sensors
    from .recharge import RechargeMonitoringSensor

    async_add_entities(observation_sensors())
    async_add_entities([RechargeMonitoringSensor(manager.recharge_monitoring)], True)
    if entry.options.get("experimental_priority_charge") is True:
        async_add_entities([ChargeReadinessSensor(manager)])




class ZendureBaseSensor(SensorEntity):
    """Base sensor attached to the Zendure Totals device."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        manager: ZendureTotalsManager,
        *,
        name: str,
        entity_id: str,
        unique_id: str,
    ) -> None:
        self.manager = manager
        self._attr_name = name
        self.entity_id = entity_id
        self._attr_unique_id = unique_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "totals")},
            name="Zendure Totals",
            manufacturer="Intégration locale",
            model="Agrégateur automatique Zendure HA",
            sw_version=INTEGRATION_VERSION,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        groups = UPDATE_GROUPS_BY_UNIQUE_ID.get(self._attr_unique_id, ("topology",))
        self.async_on_remove(
            self.manager.add_listener(groups, self.async_write_ha_state)
        )


class ZendureBatteryTotalSensor(ZendureBaseSensor):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-sync"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Batterie Charge Totale",
            entity_id="sensor.zendure_batterie_charge_totale",
            unique_id="zendure_batterie_charge_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.battery_info()["soc"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.battery_info()
        return {
            "energy_kwh": info["stored_kwh"],
            "capacity_kwh": info["capacity_kwh"],
            "capacity_valid_kwh": info["capacity_valid_kwh"],
            "battery_count": info["battery_count"],
            "battery_count_valid": info["battery_count_valid"],
            "models": info["models"],
            "data_complete": info["data_complete"],
            "source_domain": SOURCE_DOMAIN,
        }


class ZendureChargePowerSensor(ZendureBaseSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-arrow-down"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Puissance Entree Totale",
            entity_id="sensor.zendure_puissance_entree_totale",
            unique_id="zendure_puissance_entree_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.power_info()["charge_w"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"source_domain": SOURCE_DOMAIN}


class ZendureDischargePowerSensor(ZendureBaseSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-arrow-up"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Puissance Sortie Totale",
            entity_id="sensor.zendure_puissance_sortie_totale",
            unique_id="zendure_puissance_sortie_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.power_info()["discharge_w"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"source_domain": SOURCE_DOMAIN}


class ZendureRemainingTimeSensor(ZendureBaseSensor):
    _attr_icon = "mdi:timer-outline"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Temps Restant UI",
            entity_id="sensor.zendure_temps_restant_ui",
            unique_id="zendure_temps_restant_ui",
        )

    @property
    def native_value(self) -> str:
        return self.manager.remaining_info()["text"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.remaining_info()
        return {
            "mode": info["mode"],
            "power": info["power"],
            "end_time": info["end_time"],
            "minutes": info["minutes"],
        }


class ZendureCapacitySensor(ZendureBaseSensor):
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-multiple"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Capacité Totale",
            entity_id="sensor.zendure_capacite_totale",
            unique_id="zendure_capacite_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.battery_info()["capacity_kwh"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.battery_info()
        return {"models": info["models"], "battery_count": info["battery_count"]}


class ZendureStoredEnergySensor(ZendureBaseSensor):
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-charging-high"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Énergie Stockée Totale",
            entity_id="sensor.zendure_energie_stockee_totale",
            unique_id="zendure_energie_stockee_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.battery_info()["stored_kwh"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.battery_info()
        return {
            "capacity_kwh": info["capacity_kwh"],
            "capacity_valid_kwh": info["capacity_valid_kwh"],
            "data_complete": info["data_complete"],
        }


class ZendureNetPowerSensor(ZendureBaseSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:swap-vertical-bold"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Puissance Nette Totale",
            entity_id="sensor.zendure_puissance_nette_totale",
            unique_id="zendure_puissance_nette_totale",
        )

    @property
    def native_value(self) -> float:
        return self.manager.power_info()["net_w"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.power_info()
        return {
            "sens": "charge" if info["net_w"] > 10 else "decharge" if info["net_w"] < -10 else "repos",
            "raw_charge_w": info["raw_charge_w"],
            "raw_discharge_w": info["raw_discharge_w"],
        }


class ZendureBatteryCountSensor(ZendureBaseSensor):
    _attr_icon = "mdi:battery-multiple-outline"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure Batteries Détectées",
            entity_id="sensor.zendure_batteries_detectees",
            unique_id="zendure_batteries_detectees",
        )

    @property
    def native_value(self) -> int:
        return int(self.manager.battery_info()["battery_count"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.battery_info()
        return {
            "valid_soc": info["battery_count_valid"],
            "models": info["models"],
            "batteries": info["batteries"],
        }


class ZendureSolarFlowCountSensor(ZendureBaseSensor):
    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, manager: ZendureTotalsManager) -> None:
        super().__init__(
            manager,
            name="Zendure SolarFlow Détectés",
            entity_id="sensor.zendure_solarflow_detectes",
            unique_id="zendure_solarflow_detectes",
        )

    @property
    def native_value(self) -> int:
        return int(self.manager.hub_info()["solarflow_count"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.manager.hub_info()
        return {
            "solarflows": info["solarflows"],
            "source_domain": SOURCE_DOMAIN,
            "source_device_count": len(self.manager.source_device_ids),
        }

class ChargeReadinessSensor(SensorEntity):
    """Report recharge preflight without issuing any power or HEMS command."""
    _attr_has_entity_name = True
    _attr_name = "Diagnostic recharge"
    _attr_unique_id = "charge_readiness"
    _attr_icon = "mdi:clipboard-check-outline"
    _attr_should_poll = True
    _attr_native_value = "Initialisation"
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, "totals")}, name="Zendure Totals", sw_version=INTEGRATION_VERSION)

    def __init__(self, manager):
        self.manager = manager

    async def async_update(self):
        controller = getattr(self.manager, "priority_charge", None)
        if controller is None:
            return
        result = controller.diagnostic()
        rows = result.get("appareils", [])
        self._attr_extra_state_attributes = result
        if result.get("session_active"):
            self._attr_native_value = "Session de recharge en cours"
        elif result.get("restaurations"):
            self._attr_native_value = "Restauration en attente"
        elif result.get("blocage_global") or any("blocage" in row for row in rows):
            self._attr_native_value = "Bloqué"
        elif not all(row.get("transition_autorisee") for row in rows):
            self._attr_native_value = "Attente marge réseau"
        else:
            self._attr_native_value = "Prêt"
