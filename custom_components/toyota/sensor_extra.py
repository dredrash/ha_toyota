"""Extra sensors for data the base integration does not expose.

Adds per-vehicle sensors:
- last_trip_score: overall driving score of the most recent cached trip
  (from the trips manager cache, same source as recent_trips).
- cabin_temperature: climate status current temperature.
- warning_lights: dashboard warning lights count + detail.
- last_service_detail: full service history detail (operations, notes,
  dealer, ro_number) with newest record's date as state.
- average_speed_week: average speed from current week summary.
- climate_ends_at: when the running remote climate will stop on its own
  (started_at + programmed duration from the live climate status).
- trip_consumption: fuel and estimated electricity per recent trip for
  plug-in vehicles (battery-percent drop x a user-calibrated kWh/%).

Follows the ToyotaBaseEntity pattern so entities attach to the same
device and unique-id namespace as the base integration sensors.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .battery_log import BatteryLogStore
from .const import (
    CONF_KWH_PER_BATTERY_PERCENT,
    DEFAULT_KWH_PER_BATTERY_PERCENT,
    DOMAIN,
)
from .entity import ToyotaBaseEntity
from .trip_consumption import estimate_trips, totals
from .utils import climate_run_end, vehicle_has_climate_capability

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import StateType
    from pytoyoda.models.vehicle import Vehicle

    from .trips_manager import RecentTripsManager

_LOGGER = logging.getLogger(__name__)


def _trips_mgr(hass: HomeAssistant, entry_id: str) -> RecentTripsManager | None:
    """Return the per-entry RecentTripsManager, or None if not yet set up."""
    return hass.data.get(DOMAIN, {}).get(f"{entry_id}_trips_manager")


def _attr(obj: object, key: str, default: Any = None) -> Any:
    """Read ``key`` from ``obj`` whether it is a mapping or an attribute-bearing object.

    Some pytoyoda payloads (e.g. ``Dashboard.warning_lights``) are typed
    ``list[Any]`` and arrive as raw, undocumented JSON - which pydantic/httpx
    deserialise as plain ``dict``s, not attribute-bearing models. Reading
    those with ``getattr`` alone silently always returns ``default``.
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _cabin_temperature(vehicle: object) -> float | None:
    """Return the cabin temperature value in degrees, or None if unavailable.

    ``ClimateStatus.current_temperature`` is a ``UnitValueModel`` (``value`` +
    ``unit``), not a bare number - the caller must unwrap ``.value``.
    """
    cs = getattr(vehicle, "climate_status", None)
    current = getattr(cs, "current_temperature", None)
    return current.value if current is not None else None


class ToyotaExtraSensorBase(ToyotaBaseEntity, SensorEntity):
    """Shared helpers for extra sensors."""

    def _last_trip(self) -> dict | None:
        mgr = _trips_mgr(self.hass, self._entry_id)
        vin = getattr(self.vehicle, "vin", None)
        if mgr is None or not vin:
            return None
        trips = mgr.cache.get(vin) or []
        return trips[0] if trips else None


class ToyotaLastTripScoreSensor(ToyotaExtraSensorBase):
    """Driving score of the most recent trip (cache the same as recent_trips)."""

    @property
    def native_value(self) -> StateType:
        """Return the driving score of the most recent trip.

        ``scores`` is a raw ``_ScoresModel.model_dump(by_alias=True)`` dict,
        so the overall score is keyed ``"global"`` (the JSON alias for
        pytoyoda's ``global_`` field), not ``"score"``.
        """
        trip = self._last_trip()
        if not trip:
            return None
        scores = trip.get("scores") or {}
        score = scores.get("global")
        return round(score, 1) if isinstance(score, (int, float)) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return trip timing/distance and driving-score attributes.

        The per-category breakdown (acceleration/braking/advice/constant
        speed) lives in the trip's ``scores`` dict (aliased ``constantSpeed``),
        not in ``behaviours`` - ``behaviours`` is an unrelated list of
        timestamped driving events.
        """
        trip = self._last_trip()
        if not trip:
            return None
        scores = trip.get("scores") or {}
        out: dict[str, Any] = {
            "start_ts": trip.get("start_ts"),
            "end_ts": trip.get("end_ts"),
            "distance_m": (trip.get("stats") or {}).get("distance_m"),
        }
        for src, name in (
            ("acceleration", "acceleration"),
            ("braking", "braking"),
            ("constantSpeed", "constant_speed"),
            ("advice", "advice"),
        ):
            v = scores.get(src)
            if v is not None:
                out[name] = v
        if scores.get("global") is not None:
            out["score"] = scores.get("global")
        return out


class ToyotaCabinTemperatureSensor(ToyotaExtraSensorBase):
    """Cabin temperature from climate status."""

    @property
    def native_value(self) -> StateType:
        """Return the cabin (interior) temperature."""
        return _cabin_temperature(self.vehicle)


class ToyotaClimateEndsAtSensor(ToyotaExtraSensorBase):
    """When the running remote climate will stop (timestamp; None when off).

    Shown by HA as a live countdown ("in 14 minutes"). Clears itself at the
    end time instead of waiting for the next status poll.
    """

    _unsub_end: CALLBACK_TYPE | None = None
    _armed_for: datetime | None = None

    def _ends_at(self) -> datetime | None:
        end = climate_run_end(self.vehicle)
        return end if end is not None and end > dt_util.utcnow() else None

    @property
    def native_value(self) -> datetime | None:
        """Return the end of the current climate run."""
        return self._ends_at()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the start time of the current climate run."""
        if self._ends_at() is None:
            return None
        cs = getattr(self.vehicle, "climate_status", None)
        started = getattr(cs, "started_at", None)
        return {"started_at": started.isoformat() if started else None}

    def _arm(self) -> None:
        end = self._ends_at()
        if end == self._armed_for:
            return
        if self._unsub_end is not None:
            self._unsub_end()
            self._unsub_end = None
        self._armed_for = end
        if end is not None:
            self._unsub_end = async_track_point_in_utc_time(
                self.hass, self._handle_end, end
            )

    @callback
    def _handle_end(self, _now: datetime) -> None:
        self._unsub_end = None
        self._armed_for = None
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Re-arm the end-time refresh, then update state."""
        self._arm()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Arm the end-time refresh for a run already in progress."""
        await super().async_added_to_hass()
        self._arm()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the end-time refresh."""
        if self._unsub_end is not None:
            self._unsub_end()
            self._unsub_end = None
        await super().async_will_remove_from_hass()


class ToyotaWarningLightsSensor(ToyotaExtraSensorBase):
    """Dashboard warning lights count and detail."""

    def _lights(self) -> list[Any]:
        dash = getattr(self.vehicle, "dashboard", None)
        if dash is None:
            return []
        return getattr(dash, "warning_lights", None) or []

    @property
    def native_value(self) -> StateType:
        """Return the number of active dashboard warning lights."""
        return sum(
            1
            for light in self._lights()
            if _attr(light, "status") not in (None, False, "off")
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the name/status/category detail for each warning light."""
        lights = self._lights()
        if not lights:
            return None
        return {
            "lights": [
                {
                    "name": _attr(light, "name"),
                    "status": _attr(light, "status"),
                    "category": _attr(light, "category"),
                }
                for light in lights
            ]
        }


class ToyotaServiceDetailSensor(ToyotaExtraSensorBase):
    """Full service history detail."""

    @property
    def native_value(self) -> StateType:
        """Return the date of the most recent service record."""
        hist = getattr(self.vehicle, "service_history", None) or []
        if not hist:
            return None
        sd = getattr(hist[0], "service_date", None)
        return str(sd) if sd else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the full service history detail."""
        hist = getattr(self.vehicle, "service_history", None) or []
        if not hist:
            return None
        return {
            "services": [
                {
                    "date": str(getattr(s, "service_date", None) or ""),
                    "odometer": getattr(s, "odometer", None),
                    "category": getattr(s, "service_category", None),
                    "operations": getattr(s, "operations_performed", None),
                    "notes": getattr(s, "notes", None),
                    "provider": getattr(s, "service_provider", None),
                    "dealer": getattr(s, "servicing_dealer", None),
                    "ro_number": getattr(s, "ro_number", None),
                    "customer_created": getattr(s, "customer_created_record", None),
                }
                for s in hist
            ]
        }


def _speed_unit(metric_values: bool) -> str:  # noqa: FBT001
    """Return km/h or mph for the given account metric_values setting."""
    return (
        UnitOfSpeed.KILOMETERS_PER_HOUR if metric_values else UnitOfSpeed.MILES_PER_HOUR
    )


class ToyotaAverageSpeedWeekSensor(ToyotaExtraSensorBase):
    """Average speed from the current week summary."""

    @property
    def native_value(self) -> StateType:
        """Return the average speed for the current week."""
        stats = self.statistics
        if not stats:
            return None
        data = stats.get("week")
        return getattr(data, "average_speed", None) if data else None

    @property
    def native_unit_of_measurement(self) -> str:
        """Return km/h or mph, matching the account's metric_values setting.

        pytoyoda's ``Summary.average_speed`` already reports in the unit the
        account is configured for (see ``metric_values`` / ``use_metric``),
        so the declared unit must follow ``self.metric_values`` rather than
        being hardcoded - otherwise imperial accounts show mph values
        mislabelled as km/h.
        """
        return _speed_unit(self.metric_values)


_PLUG_IN_TYPES = frozenset({"electric", "plug_in_hybrid"})
_SEED_DAYS = 14


def _is_plug_in(vehicle: object) -> bool:
    """Return True for vehicles with a chargeable traction battery."""
    return getattr(vehicle, "type", None) in _PLUG_IN_TYPES


def _battery_reading(vehicle: object) -> tuple[float, float, str] | None:
    """Return ``(ts, percent, source)`` for the vehicle's current battery level."""
    dashboard = getattr(vehicle, "dashboard", None)
    pct = getattr(dashboard, "battery_level", None) if dashboard else None
    if not isinstance(pct, (int, float)):
        return None
    es = getattr(vehicle, "electric_status", None)
    reported = getattr(es, "last_update_timestamp", None) if es else None
    if reported is not None:
        return reported.timestamp(), float(pct), "toyota"
    return time.time(), float(pct), "ha"


class ToyotaTripConsumptionSensor(ToyotaExtraSensorBase):
    """Fuel and estimated electricity used by each cached recent trip.

    State: estimated electricity (kWh) summed over the listed trips (None
    while the kWh-per-percent option is 0). Attributes: per-trip rows (newest
    first), totals, and convenience ``last_trip_*`` values.
    """

    _log: BatteryLogStore | None = None

    def _kwh_per_percent(self) -> float:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return DEFAULT_KWH_PER_BATTERY_PERCENT
        return float(
            entry.options.get(
                CONF_KWH_PER_BATTERY_PERCENT, DEFAULT_KWH_PER_BATTERY_PERCENT
            )
        )

    async def async_added_to_hass(self) -> None:
        """Load the shared battery log and seed it from recorder history."""
        key = f"{self._entry_id}_battery_log"
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        log = domain_data.get(key)
        if log is None:
            log = BatteryLogStore(self.hass, self._entry_id)
            domain_data[key] = log
        await log.load()
        self._log = log
        vin = self._vin
        if vin and not log.has(vin):
            rows = await self._recorder_battery_history(vin)
            if rows:
                log.seed(vin, rows)
        await super().async_added_to_hass()

    async def _recorder_battery_history(self, vin: str) -> list[tuple[float, float]]:
        """Return battery-level history from the recorder (best effort)."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{self._entry_id}_{vin}/battery_level"
        )
        if entity_id is None:
            return []
        try:
            from homeassistant.components.recorder import (  # noqa: PLC0415
                get_instance,
                history,
            )

            start = dt_util.utcnow() - timedelta(days=_SEED_DAYS)
            states = await get_instance(self.hass).async_add_executor_job(
                lambda: history.state_changes_during_period(
                    self.hass, start, None, entity_id, no_attributes=True
                )
            )
        except Exception:  # recorder may be absent or disabled
            _LOGGER.debug("No recorder history for %s", entity_id, exc_info=True)
            return []
        rows: list[tuple[float, float]] = []
        for st in states.get(entity_id, []):
            try:
                rows.append((st.last_updated.timestamp(), float(st.state)))
            except TypeError, ValueError:
                continue
        return rows

    @callback
    def _handle_coordinator_update(self) -> None:
        """Record the latest battery reading, then refresh state."""
        if self._log is not None and self._vin:
            vd = self._vehicle_data()
            reading = _battery_reading(vd["data"]) if vd else None
            if reading is not None:
                self._log.add(self._vin, *reading)
        super()._handle_coordinator_update()

    def _rows(self) -> list[dict]:
        mgr = _trips_mgr(self.hass, self._entry_id)
        vin = self._vin
        if mgr is None or not vin or self._log is None:
            return []
        trips = mgr.cache.get(vin) or []
        return estimate_trips(trips, self._log.readings(vin), self._kwh_per_percent())

    @property
    def native_value(self) -> StateType:
        """Total estimated electricity over the listed trips (kWh)."""
        if self._kwh_per_percent() <= 0:
            return None
        return totals(self._rows()).get("electricity_kwh")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Per-trip consumption rows, totals and last-trip shortcuts."""
        rows = self._rows()
        last = rows[0] if rows else {}
        return {
            "kwh_per_battery_percent": self._kwh_per_percent(),
            "last_trip_fuel_l": last.get("fuel_l"),
            "last_trip_electricity_kwh": last.get("electricity_kwh"),
            "last_trip_battery_used_pct": last.get("battery_used_pct"),
            "totals": totals(rows),
            "trips": rows,
        }


DESCRIPTIONS: dict[str, SensorEntityDescription] = {
    "last_trip_score": SensorEntityDescription(
        key="last_trip_score",
        translation_key="last_trip_score",
        icon="mdi:steering",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
    ),
    "cabin_temperature": SensorEntityDescription(
        key="cabin_temperature",
        translation_key="cabin_temperature",
        icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    "climate_ends_at": SensorEntityDescription(
        key="climate_ends_at",
        translation_key="climate_ends_at",
        icon="mdi:timer-sand",
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    "warning_lights": SensorEntityDescription(
        key="warning_lights",
        translation_key="warning_lights",
        icon="mdi:car-tire-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "last_service_detail": SensorEntityDescription(
        key="last_service_detail",
        translation_key="last_service_detail",
        icon="mdi:file-document-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "average_speed_week": SensorEntityDescription(
        key="average_speed_week",
        translation_key="average_speed_week",
        icon="mdi:speedometer",
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        # No native_unit_of_measurement here: ToyotaAverageSpeedWeekSensor
        # overrides native_unit_of_measurement per-instance based on the
        # account's metric_values setting (km/h vs mph).
    ),
    "trip_consumption": SensorEntityDescription(
        key="trip_consumption",
        translation_key="trip_consumption",
        icon="mdi:car-electric-outline",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
    ),
}

_CLASSES = {
    "last_trip_score": ToyotaLastTripScoreSensor,
    "cabin_temperature": ToyotaCabinTemperatureSensor,
    "climate_ends_at": ToyotaClimateEndsAtSensor,
    "warning_lights": ToyotaWarningLightsSensor,
    "last_service_detail": ToyotaServiceDetailSensor,
    "average_speed_week": ToyotaAverageSpeedWeekSensor,
    "trip_consumption": ToyotaTripConsumptionSensor,
}

# Per-key capability gate, checked before an extra sensor is created for a
# vehicle. Keys absent here are always created (matches the pre-existing
# behaviour for notifications/warning_lights/last_service_detail/
# average_speed_week - none of them read from an endpoint pytoyoda gates on
# a capability flag). cabin_temperature reads climate_status, which
# pytoyoda only ever populates for climate-capable vehicles (see
# vehicle_has_climate_capability) - without this gate the sensor is created
# for every vehicle and reads permanently unknown on non-climate-capable
# ones.
CAPABILITY_CHECKS: dict[str, Callable[[Vehicle], bool]] = {
    "cabin_temperature": vehicle_has_climate_capability,
    "climate_ends_at": vehicle_has_climate_capability,
    "trip_consumption": _is_plug_in,
}
