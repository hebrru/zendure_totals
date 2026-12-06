"""Plan calibration observation from reported status and estimated due dates."""
from datetime import datetime, timedelta

LOOKAHEAD = timedelta(hours=24)
WARNING_FRACTION = 0.8


def assess_calibrations(rows, *, now, imported_w, subscribed_kva):
    """Return a queue and an advisory threshold in active power."""
    queue = []
    for row in rows:
        status = row.get("calibration")
        estimate = row.get("next_calibration_estimate")
        try:
            due = datetime.fromisoformat(estimate) if estimate else None
        except (TypeError, ValueError):
            due = None
        if status != "active" and not (
            due is not None and due.tzinfo is not None and due <= now + LOOKAHEAD
        ):
            continue
        queue.append({
            "solarflow": row["name"],
            "calibrage": status,
            "date_estimee": estimate,
            "soc": row.get("soc_percent"),
        })
    queue.sort(key=lambda row: (
        row["calibrage"] != "active", row["date_estimee"] or "", row["solarflow"]
    ))
    active = sum(row["calibrage"] == "active" for row in queue)
    warning_w = round(subscribed_kva * 1000 * WARNING_FRACTION)
    if active and imported_w is None:
        alert = "Mesure 3CT indisponible pendant le calibrage"
    elif queue and imported_w is not None and imported_w >= warning_w:
        alert = "Soutirage élevé pendant ou à l’approche d’un calibrage"
    elif active > 1:
        alert = "Plusieurs SolarFlow se calibrent en même temps"
    else:
        alert = None
    return queue, warning_w, alert
