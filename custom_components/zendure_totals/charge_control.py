"""Supervise SolarFlow charging from the home's measured import."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from math import isfinite
from time import monotonic

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util.dt import utcnow

from .charge_budget import MIN_CHARGE, HEADROOM, EMERGENCY_HEADROOM, allocate, available_charge

_LOGGER = logging.getLogger(__name__)
DOMAIN = "zendure_totals"
REQUEST = "start_priority_charge"
STOP = "input_boolean.zendure_recharge_arret"
STATUS = "input_text.zendure_recharge_statut"
SCRIPT = "script.zendure_recharge_sequence"
from .public_charge import charge_options, discover_units, resolve_unit, SolarFlow


class GridMeasurementUnavailable(HomeAssistantError):
    """The grid reading is missing, invalid or too old to command power."""


class DeviceCloudUnavailable(HomeAssistantError):
    """Individual SolarFlow telemetry or transport is not ready."""


class PriorityCharge:
    """A single transaction shared by both recharge scripts."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.store = Store(hass, 1, f"{DOMAIN}.priority_charge.{entry.entry_id}")
        self.saved: dict[str, dict] = {}
        self.task: asyncio.Task | None = None
        self.recovery_task: asyncio.Task | None = None
        self.cancel_retry = None
        self.wake = asyncio.Event()
        self.stopping = False
        self.closing = False
        self.recovery_attempts = 0

    async def async_setup(self) -> None:
        self.closing = False
        self.recovery_attempts = 0
        self.saved = await self.store.async_load() or {}
        self.hass.services.async_register(
            DOMAIN, REQUEST, self._start,
            schema=vol.Schema({
                vol.Required("target"): vol.All(vol.Coerce(int), vol.Range(min=5, max=100)),
                vol.Required("source"): vol.In({"Manuel", "Vigilance météo"}),
            }),
        )
        if self.saved:
            self._schedule_recovery()

    async def async_close(self) -> None:
        self.closing = True
        self.hass.services.async_remove(DOMAIN, REQUEST)
        if self.cancel_retry:
            self.cancel_retry()
            self.cancel_retry = None
        if self.task and not self.task.done():
            self.stopping = True
            self.wake.set()
            await self.task
        if self.recovery_task:
            await self.recovery_task

    def _device_ids(self):
        return discover_units(self.hass, self.entry)

    def _unit(self, device_id):
        unit = resolve_unit(self.hass, self.entry, device_id)
        saved = self.saved.get(device_id)
        if saved and saved.get("serial") != unit.serial:
            raise HomeAssistantError("Identité du SolarFlow à restaurer non confirmée")
        return unit

    def _value(self, entity: str, *, age: int | None = None) -> float:
        state = self.hass.states.get(entity)
        if state is None or (age is not None and (utcnow() - state.last_reported).total_seconds() > age):
            raise HomeAssistantError(f"Mesure indisponible : {entity}")
        try:
            value = float(state.state)
        except (ValueError, TypeError) as err:
            raise HomeAssistantError(f"Mesure indisponible : {entity}") from err
        if not isfinite(value):
            raise HomeAssistantError(f"Mesure non valide : {entity}")
        return value

    def _state(self, entity: str) -> str:
        state = self.hass.states.get(entity)
        return state.state if state else ""

    def _grid_value(self, entity: str, *, age: int) -> float:
        try:
            return self._value(entity, age=age)
        except HomeAssistantError as err:
            raise GridMeasurementUnavailable(str(err)) from err

    def _grid(self) -> tuple[int, float]:
        from homeassistant.helpers import entity_registry as er
        cfg = charge_options(self.entry.options)
        subscription = er.async_get(self.hass).async_get_entity_id("select", DOMAIN, "recharge_subscribed_power")
        if not subscription:
            raise GridMeasurementUnavailable("Abonnement non configuré")
        raw_ceiling = self._state(subscription).split()
        VOLTS, AMPS, NET, FAST = (cfg[k] for k in ("voltage", "current", "active", "fast"))
        for entity, unit in ((VOLTS, "V"), (AMPS, "A")):
            state = self.hass.states.get(entity)
            if state is None or state.attributes.get("unit_of_measurement") != unit:
                raise GridMeasurementUnavailable("Unité réseau incompatible : " + entity)
        if not raw_ceiling or raw_ceiling[0] not in {"6", "9", "12"}:
            raise HomeAssistantError("Abonnement EDF indisponible")
        voltage = self._grid_value(VOLTS, age=75)
        current = self._grid_value(AMPS, age=75)
        if not 100 <= voltage <= 265 or current < 0:
            raise HomeAssistantError("Mesure Enphase non valide")
        active = self._grid_value(NET, age=75)
        unit = self.hass.states.get(NET).attributes.get("unit_of_measurement")
        if unit not in {"W", "kW"}:
            raise HomeAssistantError("Unité de puissance Enphase inconnue")
        if unit == "kW":
            active *= 1000
        apparent = voltage * current
        fast_watts = self._grid_value(FAST, age=20)
        if self.hass.states.get(FAST).attributes.get("unit_of_measurement") != "W":
            raise HomeAssistantError("Unité de puissance 3CT inconnue")
        adjustment = max(0, apparent - abs(active))
        return int(raw_ceiling[0]) * 1000, max(apparent, abs(fast_watts) + adjustment)

    async def _call(self, domain: str, service: str, entity: str, **data) -> None:
        timeout = 25 if domain == "switch" else 6
        async with asyncio.timeout(timeout):
            await self.hass.services.async_call(
                domain, service, {"entity_id": entity, **data}, blocking=True,
            )

    async def _status(self, message: str) -> None:
        await self._call("input_text", "set_value", STATUS, value=message[:255])

    async def _wait(self, predicate, *, seconds=18) -> None:
        async with asyncio.timeout(seconds):
            while not predicate():
                await asyncio.sleep(0.5)

    def _schedule_recovery(self) -> None:
        if self.closing or self.cancel_retry is not None:
            return
        if self.recovery_attempts >= 1:
            _LOGGER.warning('Restauration Zendure non confirmée : journal conservé, nouvelle tentative automatique suspendue.')
            return

        @callback
        def retry(_):
            self.cancel_retry = None
            self.recovery_task = self.hass.async_create_task(self._retry_restore())

        self.cancel_retry = async_call_later(self.hass, 20, retry)

    async def _retry_restore(self) -> None:
        if self.task and not self.task.done():
            self._schedule_recovery()
            return
        self.recovery_attempts += 1
        try:
            await self._restore()
            if self.saved:
                self._schedule_recovery()
            else:
                await self._status("Recharge interrompue. Réglages HEMS rétablis.")
        except (HomeAssistantError, TimeoutError, OSError):
            self._schedule_recovery()

    async def _start(self, call) -> None:
        if self.closing:
            raise HomeAssistantError("Le pilotage Zendure est en cours de rechargement")
        if self.task and not self.task.done():
            raise HomeAssistantError("Une recharge Zendure est déjà en cours")
        if self.saved:
            raise HomeAssistantError("Une restauration Zendure est en attente")
        charge_options(self.entry.options)
        if self._state(SCRIPT) != "on":
            raise HomeAssistantError("Utiliser le script de recharge supervisée fourni")
        if not self._device_ids():
            raise HomeAssistantError("Aucun SolarFlow compatible détecté")
        target = call.data["target"]
        self.stopping = False
        self.recovery_attempts = 0
        self.task = self.hass.async_create_task(self._run(target, str(call.data["source"])))
        await asyncio.shield(self.task)

    def _stopped(self) -> bool:
        return self.stopping or self._state(STOP) == "on" or self._state(SCRIPT) == "off"

    async def _run(self, target: int, source: str) -> None:
        @callback
        def update(_):
            self.wake.set()

        cfg = charge_options(self.entry.options)
        unsubscribe = async_track_state_change_event(
            self.hass, [*cfg.values(), STOP, SCRIPT], update,
        )
        message = "Recharge arrêtée."
        try:
            await self._call("input_boolean", "turn_off", STOP)
            complete = await self._control(target, source)
            if complete:
                message = f"Cible de {target} % atteinte."
        except (HomeAssistantError, TimeoutError, OSError, ValueError, AttributeError, ImportError) as err:
            _LOGGER.warning("Arrêt de la recharge Zendure : %s", err)
            message = f"Recharge interrompue. {err or 'Délai de réponse dépassé.'}"
        finally:
            unsubscribe()
            try:
                await self._restore()
            except (HomeAssistantError, TimeoutError, OSError) as err:
                _LOGGER.warning("Restauration Zendure interrompue : %s", err)
            if self.saved:
                self._schedule_recovery()
                message += " Restauration en attente."
            else:
                message += " Réglages HEMS rétablis."
            await self._status(message)

    def _cloud_unit(self, unit: SolarFlow, *, require_fresh=True):
        # Reuse the official, already authenticated Cloud transport. Do not
        # create another MQTT session or use the account password for power.
        from homeassistant.helpers import device_registry as dr, entity_registry as er
        from custom_components.zendure_ha.api import Api
        source = er.async_get(self.hass).async_get(unit.limit)
        device = dr.async_get(self.hass).async_get(source.device_id) if source and source.platform == "zendure_ha" else None
        serial = (device.serial_number or "").strip().upper() if device else ""
        matches = [d for d in Api.devices.values()
                   if serial and str(getattr(d, "snNumber", "")).strip().upper() == serial]
        if len(matches) != 1:
            raise HomeAssistantError(f"{unit.stem} : appareil Cloud non identifié")
        cloud = matches[0]
        from datetime import datetime, timedelta
        # The official online flag is false for HEMS members and devices
        # without an assigned fuse group. The raw report deadline is set to
        # now+5 minutes by Zendure-HA 1.4.6 for every properties report.
        if type(cloud).__name__ not in {"SolarFlow2400AC", "SolarFlow2400AC_Plus"}:
            raise HomeAssistantError(f"{unit.stem} : modèle Cloud incompatible")
        if Api.mqttCloud is None or not Api.mqttCloud.is_connected():
            raise HomeAssistantError("Connexion MQTT Cloud commune indisponible")
        if cloud.connection.value != 0 or cloud.mqtt is not Api.mqttCloud:
            raise DeviceCloudUnavailable(f"{unit.stem} : transport Cloud individuel indisponible")
        if require_fresh and cloud.lastseen <= datetime.now() + timedelta(minutes=3):
            raise DeviceCloudUnavailable(f"{unit.stem} : télémétrie Cloud ancienne (plus de 120 s)")
        return cloud

    def _manager_idle(self):
        from custom_components.zendure_ha.const import ManagerMode
        entries = self.hass.config_entries.async_entries("zendure_ha")
        managers = [e.runtime_data for e in entries if getattr(e, "runtime_data", None) is not None]
        if len(managers) != 1 or managers[0].operation != ManagerMode.OFF:
            raise HomeAssistantError("Le gestionnaire Zendure HA doit être sur OFF pour éviter deux pilotes concurrents")

    def _preflight(self, unit: SolarFlow, target: int):
        cloud = self._cloud_unit(unit)
        state = self.hass.states.get(unit.limit)
        soc_state = self.hass.states.get(unit.maximum_soc)
        hems = self._state(unit.hems)
        mode = self._state(unit.mode)
        power = self._value(unit.limit)
        output = self._value(unit.output)
        draw = self._value(unit.draw)
        if state is None or state.attributes.get("min") != 0 or soc_state is None:
            raise HomeAssistantError(f"{unit.stem} : limites indisponibles")
        if hems not in {"on", "off"} or mode not in {"input", "output"}:
            raise HomeAssistantError(f"{unit.stem} : mode ou appartenance HEMS inconnus")
        if draw > 100 or draw < 0 or cloud.pwr_offgrid != 0:
            raise HomeAssistantError(f"{unit.stem} : charge ou sortie hors réseau déjà active")
        # HEMS may report either AC mode and a nonzero standby setpoint.
        # An independently configured charger must already be stopped.
        if hems == "off" and (mode != "output" or power != 0 or output != 0):
            raise HomeAssistantError(f"{unit.stem} : appareil autonome non arrêté")
        limit = min(2400, int(state.attributes["max"]), abs(int(cloud.charge_limit)))
        old_soc = self._value(unit.maximum_soc)
        if limit < MIN_CHARGE or soc_state.attributes.get("max", 0) < target:
            raise HomeAssistantError(f"{unit.stem} : consigne hors plage")
        # Reserve the maximum possible transient draw BEFORE HEMS removal.
        nominal = 3200 if type(cloud).__name__ == "SolarFlow2400AC_Plus" else 2400
        reserve = max(nominal, int(state.attributes["max"]), abs(int(cloud.charge_limit)))
        return limit, {"hems": hems, "mode": mode, "power": power, "output": output, "soc": old_soc}, reserve

    def diagnostic(self, target=80):
        result = {"appareils": [], "restaurations": len(self.saved)}
        if self.task and not self.task.done():
            return {"appareils": [], "session_active": True, "restaurations": 0}
        try:
            charge_options(self.entry.options)
            self._manager_idle()
            ceiling, apparent = self._grid()
            result.update(abonnement_va=ceiling, puissance_va=round(apparent))
        except (HomeAssistantError, AttributeError, ImportError, ValueError) as err:
            result["blocage_global"] = str(err)
            return result
        for stem in self._device_ids():
            try:
                unit = self._unit(stem)
                limit, settings, reserve = self._preflight(unit, target)
                result["appareils"].append({
                    "appareil": stem, "hems": settings["hems"], "mode_ac": settings["mode"],
                    "limite_entree_w": settings["power"], "limite_sortie_w": settings["output"],
                    "soutirage_w": self._value(unit.draw), "soc_pct": self._value(unit.soc),
                    "puissance_max_pilotage_w": limit, "reserve_transition_w": reserve,
                    "transition_autorisee": apparent + reserve <= ceiling - 600,
                })
            except (HomeAssistantError, AttributeError, ImportError, ValueError, TypeError) as err:
                result["appareils"].append({"appareil": stem, "blocage": str(err)})
        return result

    async def _set_power(self, unit: SolarFlow, watts: int) -> None:
        cloud = self._cloud_unit(unit, require_fresh=bool(watts))
        if watts < 0 or watts > 2400 or watts > abs(int(cloud.charge_limit)):
            raise HomeAssistantError("Consigne de charge hors limite")
        if watts:
            charge_options(self.entry.options)
            self._manager_idle()
            ceiling, apparent = self._grid()
            if apparent >= ceiling - EMERGENCY_HEADROOM:
                raise HomeAssistantError("Marge réseau insuffisante avant commande")
            if self._stopped() or self._state(unit.hems) != "off":
                raise HomeAssistantError("Recharge non autorisée : arrêt ou HEMS actif")
            # This is the official full AC command (mode + both limits).
            result = await cloud.charge(-watts)
            if result != -watts:
                raise HomeAssistantError("Consigne Cloud différente de la demande")
        else:
            await cloud.power_off()

    async def _confirm_power(self, unit, watts):
        mode = "input" if watts else "output"
        async with asyncio.timeout(18):
            while True:
                self._cloud_unit(unit)
                if watts:
                    ceiling, apparent = self._grid()
                    if apparent >= ceiling - 600 or self._stopped():
                        await self._set_power(unit, 0)
                        raise HomeAssistantError("Arrêt de sécurité pendant confirmation de charge")
                if (self._state(unit.mode) == mode
                        and (self._value(unit.limit) == watts or (watts == 0 and 0 <= self._value(unit.limit) <= 26))
                        and self._value(unit.output) == 0
                        and 0 <= self._value(unit.draw) <= watts + 100):
                    return
                await asyncio.sleep(0.5)

    async def _zero_group(self, stems) -> None:
        """Try every detached device, even if another device is unreachable."""
        units = []
        unresolved = False
        for stem in stems:
            try:
                unit = self._unit(stem)
                if self._state(unit.hems) != "on":
                    units.append(unit)
            except HomeAssistantError:
                unresolved = True
        results = await asyncio.gather(
            *(self._set_power(unit, 0) for unit in units), return_exceptions=True)
        checks = await asyncio.gather(
            *(self._confirm_power(unit, 0) for unit in units), return_exceptions=True)
        if unresolved or any(isinstance(r, BaseException) for r in (*results, *checks)):
            raise HomeAssistantError("Arrêt de sécurité non confirmé sur tous les SolarFlow")

    async def _pause_for_grid(self, stems, error: GridMeasurementUnavailable) -> bool:
        await self._zero_group(stems)
        await self._status(f"Recharge en pause à 0 W. {error}")
        deadline = monotonic() + 60
        while not self._stopped():
            if any(self._state(self._unit(stem).hems) != "off" for stem in stems):
                raise HomeAssistantError("HEMS réactivé pendant la pause")
            try:
                self._grid()
            except GridMeasurementUnavailable as err:
                if monotonic() >= deadline:
                    raise HomeAssistantError(f"Mesure réseau non rétablie après 60 s. {err}") from err
                await asyncio.sleep(2)
            else:
                return True
        return False

    async def _prepare(self, unit: SolarFlow, target: int) -> int:
        self._manager_idle()
        limit, settings, reserve = self._preflight(unit, target)
        ceiling, apparent = self._grid()
        if apparent + reserve > ceiling - 600:
            raise HomeAssistantError("Marge réseau insuffisante pour transition HEMS")
        if unit.stem in self.saved or self._stopped():
            raise HomeAssistantError("Appareil déjà préparé ou arrêt demandé")
        settings["serial"] = unit.serial
        self.saved[unit.stem] = settings
        await self.store.async_save(self.saved)
        ceiling, apparent = self._grid()
        if self._stopped() or apparent + reserve > ceiling - 600:
            raise HomeAssistantError("Marge réseau modifiée avant sortie HEMS")
        if settings["hems"] == "on":
            await self._call("switch", "turn_off", unit.hems)
        if self._state(unit.hems) != "off":
            raise HomeAssistantError("Sortie HEMS non confirmée")
        # Immediately stop through the full official command, even if a stop
        # was requested during the network operation.
        await self._set_power(unit, 0)
        await self._confirm_power(unit, 0)
        if self._stopped():
            raise HomeAssistantError("Arrêt demandé")
        self._grid()
        if settings["soc"] < target:
            await self._call("number", "set_value", unit.maximum_soc, value=target)
            await self._wait(lambda: self._value(unit.maximum_soc) >= target)
        return limit

    def _feedback_fault(self, stem, watts):
        unit = self._unit(stem)
        limit = self._value(unit.limit)
        draw = self._value(unit.draw)
        mode = self._state(unit.mode)
        output = self._value(unit.output)
        # A stopped unit may report a standby input setpoint (26 W). It
        # must nevertheless be in output mode, with no output command and
        # no significant AC input. Before a positive command the aggregate
        # grid budget and membership are checked again.
        standby = watts == 0 and mode == "output" and 0 <= limit <= 26
        if (not (limit == watts or standby) or draw < 0 or draw > watts + 100
                or mode != ("input" if watts else "output") or output != 0):
            return (f"{stem}: demande {watts} W, limite {limit:g} W, "
                    f"mesure {draw:g} W, mode {mode}, sortie {output:g} W")
        return None

    async def _isolate_fault(self, stem, reason, limits, commanded, idle_since):
        _LOGGER.warning("Retour Zendure incohérent : %s", reason)
        # Freeze the entire charge group during recovery. No positive
        # command until every detached unit is confirmed stopped.
        await self._zero_group(list(self.saved))
        commanded.update(dict.fromkeys(limits, 0))
        idle_since.clear()
        await self._restore(only=stem)
        if stem in self.saved or self._state(self._unit(stem).hems) not in {"on", "off"}:
            raise HomeAssistantError(f"Restauration non confirmée : {stem}")
        limits.pop(stem, None)
        commanded.pop(stem, None)
        await self._status(f"SolarFlow isolé : {reason}. Reprise des autres si marge réseau.")

    def _next_candidate(self, queue, target, apparent, ceiling, measured, commanded):
        # Only defer a device that has not been detached and remains under HEMS.
        # Never ignore an unavailable autonomous or already controlled device.
        baseline = apparent - min(sum(max(0, v) for v in measured.values()), sum(commanded.values()))
        self.waiting_cloud = {}
        for unit in queue:
            try:
                _, _, reserve = self._preflight(unit, target)
            except DeviceCloudUnavailable as err:
                if unit.stem in self.saved or self._state(unit.hems) != "on":
                    raise
                self.waiting_cloud[unit.stem] = str(err)
                continue
            if baseline + reserve <= ceiling - HEADROOM:
                return unit, reserve
        return None, None

    async def _control(self, target: int, source: str) -> bool:
        self._manager_idle()
        self._grid()
        queue = [self._unit(stem) for stem in self._device_ids() if self._value(self._unit(stem).soc) < target]
        queue.sort(key=lambda unit: self._value(unit.soc))
        self.waiting_cloud = {}
        started = monotonic()
        limits: dict[str, int] = {}
        commanded: dict[str, int] = {}
        idle_since = {}
        isolated = []
        last_raise = monotonic() - 5
        last_status = ""
        next_prepare = 0.0
        while (queue or limits) and not self._stopped():
            if monotonic() - started > 24 * 3600:
                raise HomeAssistantError("Durée maximale de recharge atteinte")
            self._manager_idle()
            try:
                ceiling, apparent = self._grid()
                if limits and apparent >= ceiling - EMERGENCY_HEADROOM:
                    await self._zero_group(limits)
                    commanded = dict.fromkeys(limits,0)
                    idle_since.clear()
                    last_raise = monotonic()
                    await self._status("Délestage de sécurité : recharge à 0 W")
                    await asyncio.sleep(2)
                    continue
                for stem in limits:
                    unit = self._unit(stem)
                    self._cloud_unit(unit)
                    if self._state(unit.hems) != "off":
                        raise HomeAssistantError("HEMS réactivé pendant recharge")
                fault = next(((stem, reason) for stem, watts in commanded.items()
                              if (reason := self._feedback_fault(stem, watts))), None)
                if fault:
                    stem, reason = fault
                    await self._isolate_fault(stem, reason, limits, commanded, idle_since)
                    isolated.append(stem)
                    last_raise = monotonic()
                    continue
                # Restore completed units before enrolling more devices.
                for stem in list(limits):
                    unit = self._unit(stem)
                    if self._value(unit.soc) >= target:
                        await self._zero_group(limits)
                        commanded = dict.fromkeys(limits, 0)
                        await self._restore(only=stem)
                        if stem in self.saved:
                            raise HomeAssistantError("Réintégration HEMS non confirmée")
                        limits.pop(stem)
                        commanded.pop(stem)
                        idle_since.pop(stem, None)
                queue = [u for u in queue if self._value(u.soc) < target]
                ceiling, apparent = self._grid()
                measured = {stem: self._value(self._unit(stem).draw) for stem in limits}
                budget = available_charge(ceiling, apparent, sum(max(0, v) for v in measured.values()), sum(commanded.values()))
                # Enrol another unit only if useful. First zero every already
                # detached unit, then reserve the candidate's full nominal
                # transition power; this avoids simultaneous inrush.
                if queue and monotonic() >= next_prepare and (
                    not limits or budget >= sum(limits.values()) + MIN_CHARGE
                ):
                    candidate, reserve = self._next_candidate(queue, target, apparent, ceiling, measured, commanded)
                    if candidate is not None:
                        if limits:
                            await self._zero_group(limits)
                            commanded = dict.fromkeys(limits, 0)
                            idle_since.clear()
                        ceiling, apparent = self._grid()
                        if apparent + reserve <= ceiling - HEADROOM:
                            try:
                                cap = await self._prepare(candidate, target)
                            except DeviceCloudUnavailable as err:
                                if candidate.stem in self.saved or self._state(candidate.hems) != "on":
                                    raise
                                self.waiting_cloud[candidate.stem] = str(err)
                                next_prepare = monotonic() + 15
                                continue
                            except GridMeasurementUnavailable as err:
                                raise HomeAssistantError("Mesure perdue pendant transition HEMS") from err
                            limits[candidate.stem] = cap
                            commanded[candidate.stem] = 0
                            queue.remove(candidate)
                        next_prepare = monotonic() + 15
                        last_raise = monotonic() - 5
                        # Re-measure after transition before any increase.
                        continue
                    next_prepare = monotonic() + 15
                ceiling, apparent = self._grid()
                measured = {stem: self._value(self._unit(stem).draw) for stem in limits}
                fault = next(((stem, reason) for stem, watts in commanded.items()
                              if (reason := self._feedback_fault(stem, watts))), None)
                if fault:
                    stem, reason = fault
                    await self._isolate_fault(stem, reason, limits, commanded, idle_since)
                    isolated.append(stem)
                    last_raise = monotonic()
                    continue
                budget = available_charge(ceiling, apparent, sum(max(0,v) for v in measured.values()), sum(commanded.values()))
                desired = allocate(budget, limits, commanded, allow_increase=monotonic()-last_raise>=5)
                # Reduce first, then confirm. All reductions are sent together
                # so a slow individual cloud command cannot delay the others.
                reductions = {stem: w for stem,w in desired.items() if w < commanded[stem]}
                if reductions:
                    results = await asyncio.gather(*(self._set_power(self._unit(stem), w) for stem,w in reductions.items()), return_exceptions=True)
                    if any(isinstance(r, BaseException) for r in results):
                        raise HomeAssistantError("Délestage non confirmé")
                    await asyncio.gather(*(self._confirm_power(self._unit(stem), w) for stem,w in reductions.items()))
                    commanded.update(reductions)
                    last_raise = monotonic()
                else:
                    # Only one increase in flight, with an independent fresh
                    # budget calculation and aggregate limit before sending.
                    for stem,w in desired.items():
                        if w <= commanded[stem] or self._stopped():
                            continue
                        ceiling, apparent = self._grid()
                        actual = sum(max(0,self._value(self._unit(k).draw)) for k in limits)
                        fresh = available_charge(ceiling, apparent, actual, sum(commanded.values()))
                        if sum(commanded.values())-commanded[stem]+w > fresh:
                            break
                        await self._set_power(self._unit(stem), w)
                        try:
                            await self._confirm_power(self._unit(stem), w)
                        except TimeoutError:
                            reason = self._feedback_fault(stem, w) or f"{stem}: confirmation de {w} W expirée"
                            await self._isolate_fault(stem, reason, limits, commanded, idle_since)
                            isolated.append(stem)
                            last_raise = monotonic()
                            break
                        commanded[stem] = w
                        last_raise = monotonic()
                        break
                fault = next(((stem, reason) for stem, watts in commanded.items()
                              if (reason := self._feedback_fault(stem, watts))), None)
                if fault:
                    stem, reason = fault
                    await self._isolate_fault(stem, reason, limits, commanded, idle_since)
                    isolated.append(stem)
                    last_raise = monotonic()
                    continue
                for stem,w in commanded.items():
                    unit = self._unit(stem)
                    draw = self._value(unit.draw)
                    if w >= MIN_CHARGE and draw < 100:
                        since = idle_since.setdefault(stem, monotonic())
                        if monotonic()-since > 120:
                            raise HomeAssistantError(f"Charge réelle non détectée : {stem}")
                    else:
                        idle_since.pop(stem,None)
            except GridMeasurementUnavailable as err:
                if not limits and not self.saved:
                    await self._status(f"Attente mesure réseau : {err}")
                    await asyncio.sleep(2)
                    continue
                if set(self.saved) != set(limits):
                    raise HomeAssistantError("Transition HEMS incomplète : restauration nécessaire") from err
                if not await self._pause_for_grid(list(self.saved),err):
                    return False
                commanded = dict.fromkeys(limits,0)
                idle_since.clear()
                last_raise = monotonic()
                continue
            if queue and not limits and self.waiting_cloud:
                first = next(iter(self.waiting_cloud.values()))
                status = f"{source} : attente Cloud ({len(self.waiting_cloud)}), {first}"[:240]
            elif queue and not limits:
                status = f"{source} : attente marge réseau pour sortie HEMS ({round(apparent)} VA), cible {target} %"
            else:
                status = f"{source} : {sum(w>0 for w in commanded.values())} SolarFlow, {sum(commanded.values())} W, cible {target} %"
            if status != last_status:
                await self._status(status)
                last_status = status
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=2)
            except TimeoutError:
                pass
        if isolated and not self._stopped():
            raise HomeAssistantError("Cible partielle : appareils isolés " + ", ".join(isolated))
        return not queue and not limits

    async def _restore(self, only=None) -> None:
        # Stop all detached chargers before any potentially slow HEMS request.
        # Never allow one failed stop to suppress attempts on other units.
        try:
            await self._zero_group([stem for stem in self.saved if only is None or stem == only])
        except (HomeAssistantError, TimeoutError, OSError) as err:
            _LOGGER.warning("Arrêt groupé non confirmé : %s", err)
        for stem, settings in list(self.saved.items()):
            if only is not None and stem != only:
                continue
            try:
                unit = self._unit(stem)
                if settings["hems"] == "off" and (settings.get("mode", "output") != "output"
                        or settings.get("power", 0) != 0 or settings.get("output", 0) != 0):
                    raise HomeAssistantError("Journal autonome ancien : restauration manuelle nécessaire")
                # A HEMS member is controlled by Zendure, not by manual power
                # commands. If already returned, do not overwrite its settings.
                if settings["hems"] == "on" and self._state(unit.hems) == "on":
                    if self._value(unit.maximum_soc) != settings["soc"]:
                        raise HomeAssistantError("Cible initiale non confirmée après retour HEMS")
                else:
                    await self._set_power(unit, 0)
                    await self._confirm_power(unit, 0)
                    if self._value(unit.maximum_soc) != settings["soc"]:
                        await self._call("number", "set_value", unit.maximum_soc, value=settings["soc"])
                        await self._wait(lambda: self._value(unit.maximum_soc) == settings["soc"])
                    if settings["hems"] == "on":
                        await self._call("switch", "turn_on", unit.hems)
                        if self._state(unit.hems) != "on":
                            raise HomeAssistantError("Retour HEMS non confirmé")
                    elif self._state(unit.hems) != "off":
                        raise HomeAssistantError("État autonome non confirmé")
                self.saved.pop(stem)
                await self.store.async_save(self.saved)
            except (HomeAssistantError, TimeoutError, OSError, ValueError, AttributeError, ImportError) as err:
                _LOGGER.warning("Restauration en attente pour %s : %s", stem, err)
