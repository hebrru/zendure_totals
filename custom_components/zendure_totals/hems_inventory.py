"""Read-only inventory of Zendure HA controls and observations."""
from __future__ import annotations

from datetime import datetime
from collections import defaultdict

# Canonical source translation keys, independent of user-defined entity names.
KEYS = {
    "hems_state": "binary_sensor",
    "soc_status": "sensor",
    "next_calibration": "sensor",
    "connection_status": "sensor",
    "input_limit": "number",
    "output_limit": "number",
    "min_soc": "number",
    "soc_set": "number",
    "ac_mode": "select",
    "fuse_group": "select",
    "electric_level": "sensor",
    "grid_input_power": "sensor",
    "output_home_power": "sensor",
}
CONTROL_KEYS = {"input_limit", "output_limit", "min_soc", "soc_set", "ac_mode", "fuse_group"}


def discover(entries):
    """Discover relevant source devices by registry metadata, not entity ID."""
    groups = defaultdict(dict)
    for entry in entries:
        if entry.platform != "zendure_ha" or not entry.device_id:
            continue
        if entry.disabled_by is not None:
            continue
        key = entry.translation_key
        if key not in KEYS or not entry.entity_id.startswith(KEYS[key] + "."):
            continue
        # Ambiguous capabilities are not presented as controls.
        if key in groups[entry.device_id]:
            groups[entry.device_id][key] = None
        else:
            groups[entry.device_id][key] = entry.entity_id
    return {
        device_id: {k: v for k, v in group.items() if v}
        for device_id, group in groups.items()
        if group.get("soc_status") or group.get("hems_state")
    }


def _state(states, entity_id):
    if not entity_id:
        return None
    state = states.get(entity_id)
    value = getattr(state, "state", None)
    if value in ("unknown", "unavailable", "", None):
        return None
    return str(value)


def snapshot(groups, states, names):
    """No membership inference or control from an absent HEMS message."""
    rows = []
    observed = active = status_unknown = 0
    dates = []
    for device_id, fields in sorted(groups.items(), key=lambda item: (names.get(item[0], ""), item[0])):
        connection = _state(states, fields.get("connection_status"))
        # The source reports connection=0 for unknown/offline, never treat
        # cached calibration/HEMS states as definitive in that case.
        online = connection in {"1", "2", "3", "10", "11", "12"}
        hems = _state(states, fields.get("hems_state")) if online else None
        soc = _state(states, fields.get("soc_status")) if online else None
        calibration = "active" if soc == "1" or connection == "1" else "not_reported" if soc == "0" and online else "unknown"
        if calibration == "active":
            active += 1
        if calibration == "unknown":
            status_unknown += 1
        activity = "observed" if hems == "on" else "not_observed" if hems == "off" else "unknown"
        observed += activity == "observed"
        estimated = _state(states, fields.get("next_calibration"))
        if estimated:
            try:
                parsed = datetime.fromisoformat(estimated.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
                dates.append(parsed)
            except ValueError:
                estimated = None
        controls = {k: v for k, v in fields.items() if k in CONTROL_KEYS}
        rows.append({
            "name": names.get(device_id) or device_id,
            "hems_activity": activity,
            "calibration": calibration,
            "soc_percent": _state(states, fields.get("electric_level")) if online else None,
            "next_calibration_estimate": estimated,
            "connection": connection,
            "controls": controls,
            "source_entities": {k: v for k, v in fields.items() if k not in CONTROL_KEYS},
        })
    return {
        "devices": rows, "device_count": len(rows),
        "hems_observed": observed, "calibration_active": active,
        "calibration_unknown": status_unknown,
        "next_calibration_estimate": min(dates) if dates else None,
    }
