"""Per-trip fuel and estimated electricity use for plug-in vehicles.

Toyota's trips endpoint reports fuel used (ml) and how far/long the car drove
on electricity, but not how much battery energy a trip used. This module
pairs each trip with battery-level readings taken around it and turns the
drop in battery percent into kWh using a user-calibrated factor
(kWh per 1 % of battery, e.g. measured with a wall meter at home).

Readings come from two sources:

- ``"toyota"``: Toyota's own report timestamp (electric status
  ``last_update_timestamp``). Precise - the car reports when a trip ends.
- ``"ha"``: Home Assistant's recorder time, used to seed history. It lags
  the car's report by up to one polling interval, so matching uses windows.

Pure functions, no I/O. Tested in tests/test_trip_consumption.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

# A reading delivered up to this long after a trip starts can still describe
# the battery before the trip (HA-polled readings lag the car's report).
START_GRACE_S = 300
# The battery report for a trip end arrives within this window after it ends.
END_WINDOW_S = 1200
# Toyota sometimes stamps the end-of-trip report a little before endTs.
END_EARLY_S = 120


def parse_ts(value: object) -> float | None:
    """Return an epoch timestamp for an ISO string / datetime / number."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _last_before(readings: list[tuple[float, float]], limit: float) -> int | None:
    idx = None
    for i, (ts, _pct) in enumerate(readings):
        if ts <= limit:
            idx = i
        else:
            break
    return idx


def estimate_trips(  # noqa: C901, PLR0912, PLR0915
    trips: list[dict],
    readings: list[tuple[float, float]],
    kwh_per_percent: float,
) -> list[dict]:
    """Return one consumption dict per trip, newest first.

    Args:
        trips: trip dicts in the recent-trips cache shape (``start_ts``,
            ``end_ts``, ``stats``), any order.
        readings: ``(epoch_ts, battery_percent)`` pairs, any order.
        kwh_per_percent: energy per 1 % of battery; 0 disables the kWh
            estimate (battery percent used is still reported).

    """
    readings = sorted((float(t), float(p)) for t, p in readings if p is not None)
    parsed = []
    for trip in trips:
        start = parse_ts(trip.get("start_ts"))
        end = parse_ts(trip.get("end_ts"))
        if start is None or end is None:
            continue
        parsed.append((start, end, trip))
    parsed.sort(key=lambda x: x[0])

    out: list[dict] = []
    prev_end: float | None = None
    prev_had_end_reading = True
    for i, (start, end, trip) in enumerate(parsed):
        stats = trip.get("stats") or {}
        distance_m = stats.get("distance_m")
        ev_m = stats.get("ev_distance_m")
        fuel_ml = stats.get("fuel_consumption_ml")
        row: dict[str, Any] = {
            "start_ts": trip.get("start_ts"),
            "end_ts": trip.get("end_ts"),
            "distance_km": _round(distance_m / 1000, 2) if distance_m else None,
            "ev_distance_km": _round(ev_m / 1000, 2) if ev_m is not None else None,
            "ev_share_pct": (
                round(100 * ev_m / distance_m)
                if distance_m and ev_m is not None
                else None
            ),
            "fuel_l": _round(fuel_ml / 1000, 2) if fuel_ml is not None else None,
            "fuel_l_per_100km": (
                _round(fuel_ml / 10 / (distance_m / 1000), 2)
                if fuel_ml is not None and distance_m
                else None
            ),
            "battery_start_pct": None,
            "battery_end_pct": None,
            "battery_used_pct": None,
            "electricity_kwh": None,
            "electricity_kwh_per_100km": None,
            "note": None,
        }

        s_idx = _last_before(readings, start + START_GRACE_S)
        nxt = parsed[i + 1] if i + 1 < len(parsed) else None
        end_lo = end - END_EARLY_S
        if s_idx is not None:
            end_lo = max(end_lo, readings[s_idx][0])
        end_hi = end + END_WINDOW_S
        if nxt is not None:
            end_hi = min(end_hi, nxt[1])
        e_idx = next(
            (
                j
                for j, (ts, _p) in enumerate(readings)
                if end_lo < ts <= end_hi and (s_idx is None or j > s_idx)
            ),
            None,
        )

        if i == 0 and len(parsed) > 1:
            # Oldest trip in the list: earlier, unlisted trips may sit between
            # the "before" reading and this trip, so the drop can't be trusted.
            row["note"] = "oldest trip in list - earlier trips not loaded"
        elif s_idx is None:
            row["note"] = "no battery reading before trip"
        elif e_idx is None:
            row["note"] = "no battery reading after trip yet"
        else:
            p0 = readings[s_idx][1]
            p1 = readings[e_idx][1]
            used = p0 - p1
            row["battery_start_pct"] = p0
            row["battery_end_pct"] = p1
            row["battery_used_pct"] = round(used, 1)
            if (
                prev_end is not None
                and not prev_had_end_reading
                and readings[s_idx][0] < prev_end
            ):
                row["note"] = "includes previous trip (no reading between them)"
            if used < 0:
                row["note"] = f"battery gained {-used:g}% (engine charging)"
                used = 0.0
            if kwh_per_percent > 0:
                kwh = used * kwh_per_percent
                row["electricity_kwh"] = round(kwh, 2)
                if distance_m:
                    row["electricity_kwh_per_100km"] = round(
                        kwh / (distance_m / 1000) * 100, 1
                    )

        if (
            row["note"] == "includes previous trip (no reading between them)"
            and out
            and out[-1]["battery_used_pct"] is None
        ):
            out[-1]["note"] = "combined with next trip (no reading between them)"
        prev_end = end
        prev_had_end_reading = e_idx is not None
        out.append(row)

    out.reverse()
    return out


def totals(rows: list[dict]) -> dict:
    """Sum distance, EV distance, fuel and electricity over ``rows``."""

    def _sum(key: str) -> float | None:
        vals = [r[key] for r in rows if r.get(key) is not None]
        return round(sum(vals), 2) if vals else None

    return {
        "trips": len(rows),
        "trips_with_electricity_estimate": sum(
            1 for r in rows if r.get("electricity_kwh") is not None
        ),
        "distance_km": _sum("distance_km"),
        "ev_distance_km": _sum("ev_distance_km"),
        "fuel_l": _sum("fuel_l"),
        "battery_used_pct": _sum("battery_used_pct"),
        "electricity_kwh": _sum("electricity_kwh"),
    }
