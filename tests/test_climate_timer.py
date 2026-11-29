"""Tests for the remote-climate run timer.

Toyota stops a remote climate run on its own (20 minutes by default). The live
climate status carries ``startedAt`` and the programmed ``duration``; from
those the integration:

- exposes ``climate_started_at`` / ``climate_ends_at`` on the climate entity
  and flips it to off when the end time passes (instead of waiting for the
  next status poll),
- offers a ``Climate ends at`` timestamp sensor (a live countdown in the UI).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.components.climate import HVACMode
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytoyoda.models.climate import ClimateStatus
from pytoyoda.models.endpoints.climate import ClimateStatusResponseModel

from custom_components.toyota.climate import ToyotaClimate
from custom_components.toyota.const import DOMAIN
from custom_components.toyota.sensor_extra import (
    CAPABILITY_CHECKS,
    DESCRIPTIONS,
    ToyotaClimateEndsAtSensor,
)
from custom_components.toyota.utils import (
    DEFAULT_CLIMATE_RUN_MINUTES,
    climate_run_end,
)


def _status(
    status: str = "running",
    started_at: datetime | None = None,
    duration: int | None = 10,
) -> ClimateStatus:
    payload: dict = {"status": status}
    if started_at is not None:
        payload["startedAt"] = started_at.isoformat()
    if duration is not None:
        payload["duration"] = duration
    return ClimateStatus(ClimateStatusResponseModel.model_validate({"payload": payload}))


class _Vehicle:
    def __init__(self, climate_status=None, settings_minutes: int | None = None):
        self.vin = "JTDBR32E720000001"
        self.alias = "Test car"
        self._vehicle_info = SimpleNamespace(
            brand="T",
            car_model_name="Test",
            features=SimpleNamespace(climate_start_engine=True),
            extended_capabilities=SimpleNamespace(climate_capable=True),
        )
        self.climate_settings = (
            SimpleNamespace(
                duration=timedelta(minutes=settings_minutes),
                heating_options=None,
                seat_options=None,
                temperature=None,
            )
            if settings_minutes is not None
            else None
        )
        self.climate_status = climate_status


def _coordinator(hass, vehicle):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(hass, Mock(), config_entry=entry, name="t")
    coordinator.data = [{"data": vehicle, "statistics": None, "metric_values": True}]
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return coordinator


def _climate(hass, vehicle) -> ToyotaClimate:
    entity = ToyotaClimate(
        coordinator=_coordinator(hass, vehicle),
        entry_id="entry-id",
        vehicle_index=0,
        description=EntityDescription(key="climate", name="Climate"),
    )
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    return entity


def _sensor(hass, vehicle) -> ToyotaClimateEndsAtSensor:
    entity = ToyotaClimateEndsAtSensor(
        coordinator=_coordinator(hass, vehicle),
        entry_id="entry-id",
        vehicle_index=0,
        description=DESCRIPTIONS["climate_ends_at"],
    )
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    return entity


# --- climate_run_end ------------------------------------------------------------


def test_run_end_uses_started_at_plus_duration():
    start = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
    vehicle = _Vehicle(_status(started_at=start, duration=15))
    assert climate_run_end(vehicle) == start + timedelta(minutes=15)


def test_run_end_falls_back_to_settings_then_default():
    start = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
    with_settings = _Vehicle(_status(started_at=start, duration=None), 12)
    assert climate_run_end(with_settings) == start + timedelta(minutes=12)
    bare = _Vehicle(_status(started_at=start, duration=None))
    assert climate_run_end(bare) == start + timedelta(
        minutes=DEFAULT_CLIMATE_RUN_MINUTES
    )


def test_run_end_none_when_off_or_unknown_start():
    start = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
    assert climate_run_end(_Vehicle(_status("stopped", start))) is None
    assert climate_run_end(_Vehicle(_status(started_at=None))) is None
    assert climate_run_end(_Vehicle(None)) is None


# --- climate entity ---------------------------------------------------------------


async def test_climate_shows_end_time_and_turns_off_when_it_passes(hass):
    start = dt_util.utcnow() - timedelta(minutes=5)
    vehicle = _Vehicle(_status(started_at=start, duration=20))
    entity = _climate(hass, vehicle)

    entity._load_climate_status_from_coordinator()

    assert entity.hvac_mode == HVACMode.HEAT_COOL
    attrs = entity.extra_state_attributes
    end = start + timedelta(minutes=20)
    assert attrs["climate_ends_at"] == end.isoformat()
    assert attrs["climate_started_at"] == start.isoformat()

    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await hass.async_block_till_done()

    assert entity.hvac_mode == HVACMode.OFF
    assert "climate_ends_at" not in (entity.extra_state_attributes or {})


async def test_stale_running_status_past_end_reads_off(hass):
    start = dt_util.utcnow() - timedelta(minutes=30)
    entity = _climate(hass, _Vehicle(_status(started_at=start, duration=20)))

    entity._load_climate_status_from_coordinator()

    assert entity.hvac_mode == HVACMode.OFF
    assert entity._unsub_run_end is None


async def test_turning_off_cancels_timer(hass):
    start = dt_util.utcnow()
    vehicle = _Vehicle(_status(started_at=start, duration=20))
    entity = _climate(hass, vehicle)
    entity._load_climate_status_from_coordinator()
    assert entity._unsub_run_end is not None

    entity._set_run_end(None)
    assert entity._unsub_run_end is None
    assert entity._run_ends_at is None


async def test_rearming_with_same_end_keeps_one_timer(hass):
    start = dt_util.utcnow()
    entity = _climate(hass, _Vehicle(_status(started_at=start, duration=20)))
    entity._load_climate_status_from_coordinator()
    first = entity._unsub_run_end
    entity._load_climate_status_from_coordinator()
    assert entity._unsub_run_end is first
    entity._cancel_run_end_timer()


# --- Climate ends at sensor -------------------------------------------------------


async def test_sensor_reports_end_and_clears_itself(hass):
    start = dt_util.utcnow() - timedelta(minutes=2)
    sensor = _sensor(hass, _Vehicle(_status(started_at=start, duration=10)))
    end = start + timedelta(minutes=10)

    sensor._arm()
    assert sensor.native_value == end
    assert sensor.extra_state_attributes == {"started_at": start.isoformat()}

    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await hass.async_block_till_done()

    assert sensor.async_write_ha_state.called
    assert sensor._unsub_end is None


async def test_sensor_none_once_end_has_passed(hass):
    start = dt_util.utcnow() - timedelta(minutes=25)
    sensor = _sensor(hass, _Vehicle(_status(started_at=start, duration=20)))
    assert sensor.native_value is None


async def test_sensor_none_when_climate_off(hass):
    sensor = _sensor(hass, _Vehicle(_status("stopped", dt_util.utcnow())))
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


def test_sensor_gated_on_climate_capability():
    check = CAPABILITY_CHECKS["climate_ends_at"]
    assert check(_Vehicle())
    no_climate = _Vehicle()
    no_climate._vehicle_info = SimpleNamespace(
        features=SimpleNamespace(climate_start_engine=False),
        extended_capabilities=SimpleNamespace(),
    )
    assert not check(no_climate)
