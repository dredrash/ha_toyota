"""Persistent per-VIN log of battery-level readings.

Feeds the trip consumption sensor (see trip_consumption.py). Each reading is
``[epoch_ts, percent, source]`` where source is ``"toyota"`` (Toyota's own
report time) or ``"ha"`` (recorder time, used once to seed history).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from homeassistant.helpers.storage import Store

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

LOG_VERSION = 1
LOG_KEY_PREFIX = "toyota.battery_log"
RETENTION_S = 30 * 24 * 3600
SAVE_DELAY_S = 60


class BatteryLogStore:
    """Battery readings per VIN, kept for RETENTION_S and saved lazily."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create the store for one config entry."""
        self._store: Store[dict[str, list[list]]] = Store(
            hass, version=LOG_VERSION, key=f"{LOG_KEY_PREFIX}.{entry_id}"
        )
        self._data: dict[str, list[list]] = {}
        self._loaded = False

    @property
    def loaded(self) -> bool:
        """Return True once load() has run."""
        return self._loaded

    async def load(self) -> None:
        """Load readings from disk (idempotent)."""
        if self._loaded:
            return
        self._data = await self._store.async_load() or {}
        self._loaded = True

    def has(self, vin: str) -> bool:
        """Return True when there are readings for ``vin``."""
        return bool(self._data.get(vin))

    def readings(self, vin: str) -> list[tuple[float, float]]:
        """Return ``(ts, percent)`` pairs for ``vin``, oldest first."""
        return [(r[0], r[1]) for r in self._data.get(vin, [])]

    def add(self, vin: str, ts: float, percent: float, source: str) -> bool:
        """Add a reading; returns True when something new was stored."""
        rows = self._data.setdefault(vin, [])
        if rows and rows[-1][1] == percent and ts - rows[-1][0] < 6 * 3600:
            # Same value again - keep only the first report of a level, but
            # still record it now and then so long gaps stay anchored.
            return False
        if any(abs(r[0] - ts) < 1 and r[1] == percent for r in rows[-5:]):
            return False
        rows.append([ts, percent, source])
        rows.sort(key=lambda r: r[0])
        cutoff = time.time() - RETENTION_S
        self._data[vin] = [r for r in rows if r[0] >= cutoff]
        self._store.async_delay_save(lambda: self._data, SAVE_DELAY_S)
        return True

    def seed(self, vin: str, rows: list[tuple[float, float]]) -> None:
        """Replace the log for ``vin`` with historic readings (source "ha")."""
        cutoff = time.time() - RETENTION_S
        self._data[vin] = sorted(
            ([ts, pct, "ha"] for ts, pct in rows if ts >= cutoff),
            key=lambda r: r[0],
        )
        self._store.async_delay_save(lambda: self._data, 1)
