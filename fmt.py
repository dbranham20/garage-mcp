"""Turn Fleet API payloads into compact results in miles, psi and Fahrenheit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

PSI_PER_BAR = 14.5038
NOTES = {
    "last_known": "The car is asleep or offline, so this is the last reading. It was not woken.",
    "unavailable": "The car is asleep or offline and there is no earlier reading. It was not woken.",
}
# Addressed to the model, so the wait gets passed on instead of the user retrying into the same answer.
RETRY_NOTE = (
    "Tell the user: after waking the car in the Tesla app, they may need to wait up to {seconds} seconds "
    "before asking again. Asking sooner returns this same answer, so do not retry right away."
)


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {k: _drop_empty(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in (None, {}, "")}
    return value


def _round(value: Any, digits: int = 0) -> Any:
    if value is None:
        return None
    return round(value, digits) if digits else round(value)


def _fahrenheit(celsius: float | None) -> int | None:
    return None if celsius is None else round(celsius * 9 / 5 + 32)


def _header(vehicle: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    fetched = snapshot.get("fetched_at")
    note = NOTES.get(snapshot["source"])
    wait = snapshot.get("retry_after_seconds")
    if note and wait:
        note = f"{note} {RETRY_NOTE.format(seconds=wait)}"
    return {
        "vehicle": vehicle.get("display_name") or "Vehicle",
        "source": snapshot["source"],
        "as_of_utc": datetime.fromtimestamp(fetched, UTC).isoformat(timespec="seconds") if fetched else None,
        "note": note,
        "retry_after_seconds": wait,
    }


def status(vehicle: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    data = snapshot.get("data") or {}
    charge = data.get("charge_state") or {}
    state = data.get("vehicle_state") or {}
    climate = data.get("climate_state") or {}
    tires = {
        name: _round(state[key] * PSI_PER_BAR, 1) if state.get(key) is not None else None
        for name, key in (
            ("front_left", "tpms_pressure_fl"),
            ("front_right", "tpms_pressure_fr"),
            ("rear_left", "tpms_pressure_rl"),
            ("rear_right", "tpms_pressure_rr"),
        )
    }
    out: dict[str, Any] = _drop_empty(
        {
            **_header(vehicle, snapshot),
            "battery": {
                "level_percent": charge.get("battery_level"),
                "range_miles": _round(charge.get("battery_range")),
                "charge_limit_percent": charge.get("charge_limit_soc"),
                "charging_state": charge.get("charging_state"),
                "minutes_to_full": charge.get("minutes_to_full_charge") or None,
                "charger_power_kw": charge.get("charger_power") or None,
            },
            "odometer_miles": _round(state.get("odometer"), 1),
            "tire_pressure_psi": tires,
            "locked": state.get("locked"),
            "software_version": state.get("car_version"),
            "climate": {
                "inside_f": _fahrenheit(climate.get("inside_temp")),
                "outside_f": _fahrenheit(climate.get("outside_temp")),
                "on": climate.get("is_climate_on"),
            },
        }
    )
    return out


def location(vehicle: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    drive = (snapshot.get("data") or {}).get("drive_state") or {}
    result = {
        **_header(vehicle, snapshot),
        "latitude": drive.get("latitude"),
        "longitude": drive.get("longitude"),
        "heading_degrees": drive.get("heading"),
        "speed_mph": drive.get("speed"),
    }
    if snapshot.get("data") and drive.get("latitude") is None:
        result["note"] = "Tesla did not share a location. Check that the vehicle location scope was granted."
    cleaned: dict[str, Any] = _drop_empty(result)
    return cleaned
