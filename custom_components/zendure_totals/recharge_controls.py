"""Recharge controls attached to the Zendure Totals device."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import PERCENTAGE, STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event

from . import DOMAIN

AUTO = "input_boolean.zendure_tempete_auto"
MANUAL_TARGET = "input_number.zendure_orage_cible"
STORM_TARGET = "input_number.zendure_tempete_cible"
START = "script.zendure_preparer_recharge_orage"
STOP = "script.zendure_recharge_stop"
MANUAL = "Manuel"
AUTOMATIC = "Automatique avant tempête"


class RechargeControl:
    """Mirror an existing helper or dispatch to an existing script."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, "totals")}, name="Zendure Totals")

    def __init__(self, source: str) -> None:
        self._source = source

    @property
    def _source_state(self) -> str | None:
        state = self.hass.states.get(self._source)
        return state.state if state else None

    @property
    def available(self) -> bool:
        return self._source_state not in (None, "unknown", "unavailable")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._source], self._source_updated)
        )

    @callback
    def _source_updated(self, event) -> None:
        self.async_write_ha_state()

    async def _call_source(self, service: str, **data) -> None:
        if not self.available:
            raise HomeAssistantError("La commande de recharge Zendure est indisponible.")
        domain, _ = self._source.split(".", 1)
        await self.hass.services.async_call(
            domain, service, {"entity_id": self._source, **data}, blocking=True,
        )


class RechargeModeSelect(RechargeControl, SelectEntity):
    _attr_name = "Mode de recharge"
    _attr_unique_id = "recharge_mode"
    _attr_icon = "mdi:battery-clock-outline"
    _attr_options = [MANUAL, AUTOMATIC]

    def __init__(self) -> None:
        super().__init__(AUTO)

    @property
    def current_option(self) -> str | None:
        return {STATE_ON: AUTOMATIC, STATE_OFF: MANUAL}.get(self._source_state)

    async def async_select_option(self, option: str) -> None:
        await self._call_source("turn_on" if option == AUTOMATIC else "turn_off")


class RechargeTargetNumber(RechargeControl, NumberEntity):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 5
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging"

    def __init__(self, source: str, key: str, name: str) -> None:
        super().__init__(source)
        self._attr_unique_id = key
        self._attr_name = name

    @property
    def native_value(self) -> float | None:
        return float(self._source_state) if self.available else None

    async def async_set_native_value(self, value: float) -> None:
        await self._call_source("set_value", value=value)


class RechargeButton(RechargeControl, ButtonEntity):
    def __init__(self, source: str, key: str, name: str, icon: str) -> None:
        super().__init__(source)
        self._attr_unique_id = key
        self._attr_name = name
        self._attr_icon = icon

    async def async_press(self) -> None:
        await self._call_source("turn_on")


class RechargeRunSwitch(RechargeControl, SwitchEntity):
    """Show the actual running sequence, not a restored or optimistic command."""
    _attr_name = "Recharge des batteries"
    _attr_unique_id = "recharge_run"
    _attr_icon = "mdi:battery-charging"
    SEQUENCE = "script.zendure_recharge_sequence"

    def __init__(self) -> None:
        super().__init__(self.SEQUENCE)

    @property
    def available(self) -> bool:
        return all(
            (state := self.hass.states.get(entity)) is not None
            and state.state in (STATE_ON, STATE_OFF)
            for entity in (self.SEQUENCE, START, STOP)
        )

    @property
    def is_on(self) -> bool | None:
        return self._source_state == STATE_ON if self.available else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(self.hass, [START, STOP], self._source_updated)
        )

    async def _run_script(self, entity: str) -> None:
        if not self.available:
            raise HomeAssistantError("Les scripts de recharge Zendure sont indisponibles.")
        await self.hass.services.async_call(
            "script", "turn_on", {"entity_id": entity}, blocking=True
        )

    async def async_turn_on(self, **kwargs) -> None:
        if self.is_on is True:
            return
        await self._run_script(START)

    async def async_turn_off(self, **kwargs) -> None:
        if self.is_on is False:
            return
        # The existing stop script requests a controlled stop, including HEMS restoration.
        # Keep the switch on until the actual sequence has finished.
        await self._run_script(STOP)
