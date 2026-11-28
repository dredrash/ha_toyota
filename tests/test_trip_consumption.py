"""Tests for per-trip fuel/electricity estimation (trip_consumption.py) and
the ``ToyotaTripConsumptionSensor`` that exposes it.

Trip/reading timings mirror a real plug-in hybrid day: the car reports its
battery level a few minutes after each trip ends, HA-polled readings lag by
up to one polling interval, and back-to-back trips sometimes get no reading
in between.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.toyota.battery_log import BatteryLogStore
from custom_components.toyota.sensor_extra import (
    CAPABILITY_CHECKS,
    ToyotaTripConsumptionSensor,
    _battery_reading,
)
from custom_components.toyota.trip_consumption import (
    estimate_trips,
    parse_ts,
    totals,
)

KWH = 0.213


def _ts(hhmm: str) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, 11, 27, h, m, tzinfo=UTC).timestamp()


def _trip(start: str, end: str, km: float, fuel_ml: float = 0.0, ev_km=None) -> dict:
    return {
        "start_ts": f"2026-11-27T{start}:00Z",
        "end_ts": f"2026-11-27T{end}:00Z",
        "stats": {
            "distance_m": int(km * 1000),
            "fuel_consumption_ml": fuel_ml,
            "ev_distance_m": int((km if ev_km is None else ev_km) * 1000),
        },
    }


# Oldest trip first here; estimate_trips must not depend on input order.
TRIPS = [
    _trip("06:00", "06:10", 2.0),  # oldest - never estimated
    _trip("06:24", "06:42", 6.7),
    _trip("07:33", "08:10", 9.7),
    _trip("12:18", "12:56", 12.0, fuel_ml=500.0, ev_km=10.0),
    _trip("18:29", "18:35", 2.9),  # no reading before the next trip
    _trip("18:36", "18:42", 1.1),
]
READINGS = [
    (_ts("05:00"), 100.0),
    (_ts("06:15"), 100.0),  # after the oldest trip
    (_ts("06:52"), 96.0),  # 10 min after 06:42 end (HA lag)
    (_ts("08:20"), 81.0),
    (_ts("13:05"), 70.0),
    (_ts("18:00"), 59.0),
    (_ts("18:53"), 53.0),  # covers 18:29 + 18:36 together
]


def _by_start(rows: list[dict]) -> dict[str, dict]:
    return {r["start_ts"][11:16]: r for r in rows}


def test_rows_are_newest_first():
    rows = estimate_trips(list(reversed(TRIPS)), READINGS, KWH)
    assert [r["start_ts"][11:16] for r in rows] == [
        "18:36",
        "18:29",
        "12:18",
        "07:33",
        "06:24",
        "06:00",
    ]


def test_battery_drop_becomes_kwh():
    rows = _by_start(estimate_trips(TRIPS, READINGS, KWH))
    r = rows["06:24"]
    assert (r["battery_start_pct"], r["battery_end_pct"]) == (100.0, 96.0)
    assert r["battery_used_pct"] == 4.0
    assert r["electricity_kwh"] == round(4 * KWH, 2)
    assert r["electricity_kwh_per_100km"] == round(4 * KWH / 6.7 * 100, 1)
    assert rows["07:33"]["battery_used_pct"] == 15.0


def test_fuel_and_ev_share_are_reported():
    r = _by_start(estimate_trips(TRIPS, READINGS, KWH))["12:18"]
    assert r["fuel_l"] == 0.5
    assert r["fuel_l_per_100km"] == round(0.5 / 12.0 * 100, 2)
    assert r["ev_share_pct"] == 83
    assert r["battery_used_pct"] == 11.0


def test_back_to_back_trips_are_combined_and_labelled():
    rows = _by_start(estimate_trips(TRIPS, READINGS, KWH))
    first, second = rows["18:29"], rows["18:36"]
    assert first["battery_used_pct"] is None
    assert first["note"].startswith("combined with next trip")
    assert second["battery_used_pct"] == 6.0
    assert second["note"].startswith("includes previous trip")


def test_oldest_trip_is_never_estimated():
    r = _by_start(estimate_trips(TRIPS, READINGS, KWH))["06:00"]
    assert r["electricity_kwh"] is None
    assert r["note"].startswith("oldest trip")


def test_missing_reading_after_last_trip():
    rows = estimate_trips(TRIPS, READINGS[:-1], KWH)
    assert rows[0]["electricity_kwh"] is None
    assert rows[0]["note"] == "no battery reading after trip yet"


def test_battery_gain_counts_as_zero_electricity():
    trips = [_trip("05:00", "05:10", 1.0), _trip("10:00", "11:00", 60.0, 4000.0, 5.0)]
    readings = [(_ts("09:00"), 40.0), (_ts("11:05"), 43.0)]
    r = estimate_trips(trips, readings, KWH)[0]
    assert r["battery_used_pct"] == -3.0
    assert r["electricity_kwh"] == 0.0
    assert "gained 3%" in r["note"]


def test_zero_factor_reports_percent_only():
    r = _by_start(estimate_trips(TRIPS, READINGS, 0.0))["06:24"]
    assert r["battery_used_pct"] == 4.0
    assert r["electricity_kwh"] is None


def test_single_trip_is_estimated():
    rows = estimate_trips([_trip("06:24", "06:42", 6.7)], READINGS, KWH)
    assert rows[0]["battery_used_pct"] == 4.0


def test_totals_sum_only_known_values():
    rows = estimate_trips(TRIPS, READINGS, KWH)
    t = totals(rows)
    assert t["trips"] == 6
    assert t["trips_with_electricity_estimate"] == 4
    assert t["fuel_l"] == 0.5
    assert t["battery_used_pct"] == 36.0
    assert t["electricity_kwh"] == round(
        sum(r["electricity_kwh"] or 0 for r in rows), 2
    )


def test_trips_without_timestamps_are_skipped():
    assert estimate_trips([{"stats": {}}], READINGS, KWH) == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-27T06:24:00Z", _ts("06:24")),
        (datetime(2026, 11, 27, 6, 24, tzinfo=UTC), _ts("06:24")),
        (123.0, 123.0),
        ("not a date", None),
        (None, None),
    ],
)
def test_parse_ts(value, expected):
    assert parse_ts(value) == expected


# --- sensor ------------------------------------------------------------------


def test_capability_check_only_plug_in_vehicles():
    check = CAPABILITY_CHECKS["trip_consumption"]
    assert check(SimpleNamespace(type="plug_in_hybrid"))
    assert check(SimpleNamespace(type="electric"))
    assert not check(SimpleNamespace(type="hybrid"))
    assert not check(SimpleNamespace(type="ice"))


def test_battery_reading_prefers_toyota_timestamp():
    reported = datetime(2026, 11, 27, 6, 52, tzinfo=UTC)
    vehicle = SimpleNamespace(
        dashboard=SimpleNamespace(battery_level=96),
        electric_status=SimpleNamespace(last_update_timestamp=reported),
    )
    assert _battery_reading(vehicle) == (reported.timestamp(), 96.0, "toyota")


def test_battery_reading_falls_back_to_now_and_skips_missing():
    vehicle = SimpleNamespace(
        dashboard=SimpleNamespace(battery_level=50), electric_status=None
    )
    ts, pct, source = _battery_reading(vehicle)
    assert (pct, source) == (50.0, "ha")
    assert ts > 0
    assert _battery_reading(SimpleNamespace(dashboard=None)) is None


class _FakeLog:
    def __init__(self, readings):
        self._readings = readings

    def readings(self, _vin):
        return self._readings


def _sensor(hass, kwh: float, trips: list[dict]) -> ToyotaTripConsumptionSensor:
    sensor = ToyotaTripConsumptionSensor.__new__(ToyotaTripConsumptionSensor)
    sensor.hass = hass
    sensor._entry_id = "entry-id"
    sensor._vin = "VIN1"
    sensor._log = _FakeLog(READINGS)
    sensor._kwh_per_percent = lambda: kwh  # type: ignore[method-assign]
    mgr = SimpleNamespace(cache=SimpleNamespace(get=lambda _vin: trips))
    hass.data.setdefault("toyota", {})["entry-id_trips_manager"] = mgr
    return sensor


def test_sensor_state_and_attributes(hass):
    sensor = _sensor(hass, KWH, TRIPS)
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == attrs["totals"]["electricity_kwh"]
    assert attrs["kwh_per_battery_percent"] == KWH
    assert attrs["last_trip_battery_used_pct"] == 6.0
    assert attrs["last_trip_fuel_l"] == 0.0
    assert len(attrs["trips"]) == 6


def test_sensor_state_none_when_factor_off(hass):
    sensor = _sensor(hass, 0.0, TRIPS)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["trips"][0]["battery_used_pct"] == 6.0


def test_sensor_empty_without_trips_manager(hass):
    sensor = _sensor(hass, KWH, TRIPS)
    hass.data["toyota"].pop("entry-id_trips_manager")
    assert sensor.extra_state_attributes["trips"] == []


# --- battery log ---------------------------------------------------------------


async def test_battery_log_dedupes_and_orders(hass):
    log = BatteryLogStore(hass, "entry-id")
    await log.load()
    now = datetime.now(tz=UTC).timestamp()
    assert log.add("VIN1", now - 600, 80.0, "toyota")
    assert not log.add("VIN1", now - 300, 80.0, "toyota")  # same level again
    assert log.add("VIN1", now - 900, 82.0, "ha")  # older, out of order
    assert log.add("VIN1", now, 75.0, "toyota")
    assert log.readings("VIN1") == [
        (now - 900, 82.0),
        (now - 600, 80.0),
        (now, 75.0),
    ]


async def test_battery_log_seed_drops_old_rows(hass):
    log = BatteryLogStore(hass, "entry-id")
    await log.load()
    now = datetime.now(tz=UTC).timestamp()
    log.seed("VIN1", [(now - 40 * 86400, 10.0), (now - 60, 90.0)])
    assert log.has("VIN1")
    assert log.readings("VIN1") == [(now - 60, 90.0)]
