"""Persistent storage helpers for Spectra Watermaker."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DEFAULT_HISTORY_LIMIT, DOMAIN
from .models import FlushRecord, RunRecord

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY_DATA = f"{DOMAIN}_data"
STORAGE_KEY_HISTORY = f"{DOMAIN}_history"


class SpectraStorage:
    """Manages persistent data for the Spectra Watermaker integration.

    Stores:
    - Prefilter last changed timestamp
    - Prefilter hours since change
    - Last flush timestamp
    - Total liters produced
    - Total production hours
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = Store[dict[str, Any]](
            hass, STORAGE_VERSION, f"{STORAGE_KEY_DATA}_{entry_id}"
        )
        self._data: dict[str, Any] = {}

    async def async_load(self) -> None:
        """Load persisted data."""
        stored = await self._store.async_load()
        if stored:
            self._data = stored
        # One-time migration: from May 2026 (78e9849) through 0.9.16 pressures were
        # divided by 6.89 (wrongly assuming kPa), so baselines captured then are
        # ~6.9x too low.
        if self._data and "pressure_units" not in self._data:
            # Only the prefilter baseline was captured on the divided scale; the
            # strainer baseline (33) predates the conversion and is already PSI.
            val = self._data.get("prefilter_baseline_feed_pressure")
            if val is not None and val < 100:
                self._data["prefilter_baseline_feed_pressure"] = round(val * 6.89476, 1)
                _LOGGER.info("Migrated prefilter baseline to PSI: %s", self._data["prefilter_baseline_feed_pressure"])
            self._data["pressure_units"] = "psi"
            await self.async_save()
        _LOGGER.debug("Loaded storage data: %s", self._data)

    async def async_save(self) -> None:
        """Save data to persistent storage."""
        await self._store.async_save(self._data)

    @property
    def prefilter_last_changed(self) -> str | None:
        """ISO timestamp of last prefilter change."""
        return self._data.get("prefilter_last_changed")

    @prefilter_last_changed.setter
    def prefilter_last_changed(self, value: str | None) -> None:
        self._data["prefilter_last_changed"] = value

    @property
    def prefilter_hours(self) -> float:
        """Production hours since last prefilter change."""
        return self._data.get("prefilter_hours", 0.0)

    @prefilter_hours.setter
    def prefilter_hours(self, value: float) -> None:
        self._data["prefilter_hours"] = value

    @property
    def last_flush(self) -> str | None:
        """ISO timestamp of last flush completion."""
        return self._data.get("last_flush")

    @last_flush.setter
    def last_flush(self, value: str | None) -> None:
        self._data["last_flush"] = value

    @property
    def total_liters(self) -> float:
        """Total liters produced (only while filling tank)."""
        return self._data.get("total_liters", 0.0)

    @total_liters.setter
    def total_liters(self, value: float) -> None:
        self._data["total_liters"] = value

    @property
    def total_hours(self) -> float:
        """Total production hours."""
        return self._data.get("total_hours", 0.0)

    @total_hours.setter
    def total_hours(self, value: float) -> None:
        self._data["total_hours"] = value

    @property
    def run_duration(self) -> float | None:
        """Persisted run duration in hours (None means use default)."""
        return self._data.get("run_duration")

    @run_duration.setter
    def run_duration(self, value: float | None) -> None:
        self._data["run_duration"] = value

    @property
    def fill_target(self) -> float | None:
        """Persisted default fill-to-target percentage."""
        return self._data.get("fill_target")

    @fill_target.setter
    def fill_target(self, value: float | None) -> None:
        self._data["fill_target"] = value

    @property
    def flow_factor(self) -> float:
        """Product flow factor the stored flow baselines are expressed in."""
        return self._data.get("flow_factor", 1.0)

    @flow_factor.setter
    def flow_factor(self, value: float) -> None:
        self._data["flow_factor"] = value

    @property
    def tank_full_threshold(self) -> float | None:
        """Persisted tank full auto-stop threshold percentage (None means use config default)."""
        return self._data.get("tank_full_threshold")

    @tank_full_threshold.setter
    def tank_full_threshold(self, value: float | None) -> None:
        self._data["tank_full_threshold"] = value

    def reset_prefilter(self) -> None:
        """Reset prefilter tracking to now."""
        self.prefilter_last_changed = datetime.now(timezone.utc).isoformat()
        self.prefilter_hours = 0.0

    # Charcoal filter
    @property
    def charcoal_last_changed(self) -> str | None:
        return self._data.get("charcoal_last_changed")

    @charcoal_last_changed.setter
    def charcoal_last_changed(self, value: str | None) -> None:
        self._data["charcoal_last_changed"] = value

    @property
    def charcoal_hours(self) -> float:
        return self._data.get("charcoal_hours", 0.0)

    @charcoal_hours.setter
    def charcoal_hours(self, value: float) -> None:
        self._data["charcoal_hours"] = value

    def reset_charcoal(self) -> None:
        """Reset charcoal filter tracking to now.

        Clears the flush baselines so the first flush on the new filter
        captures fresh ones (and any change in flush voltage is picked up).
        """
        self.charcoal_last_changed = datetime.now(timezone.utc).isoformat()
        self.charcoal_hours = 0.0
        self.charcoal_baseline_flush_flow = None
        self.charcoal_baseline_flush_tds = None

    # Raw water strainer
    @property
    def strainer_last_changed(self) -> str | None:
        return self._data.get("strainer_last_changed")

    @strainer_last_changed.setter
    def strainer_last_changed(self, value: str | None) -> None:
        self._data["strainer_last_changed"] = value

    @property
    def strainer_hours(self) -> float:
        return self._data.get("strainer_hours", 0.0)

    @strainer_hours.setter
    def strainer_hours(self, value: float) -> None:
        self._data["strainer_hours"] = value

    def reset_strainer(self) -> None:
        """Reset raw water strainer cleaning date to now."""
        self.strainer_last_changed = datetime.now(timezone.utc).isoformat()
        self.strainer_hours = 0.0

    # ── Filter health baselines ──
    # Captured on reset, used to compute health %

    @property
    def prefilter_baseline_feed_pressure(self) -> float | None:
        return self._data.get("prefilter_baseline_feed_pressure")

    @prefilter_baseline_feed_pressure.setter
    def prefilter_baseline_feed_pressure(self, value: float | None) -> None:
        self._data["prefilter_baseline_feed_pressure"] = value

    @property
    def charcoal_baseline_flush_flow(self) -> float | None:
        return self._data.get("charcoal_baseline_flush_flow")

    @charcoal_baseline_flush_flow.setter
    def charcoal_baseline_flush_flow(self, value: float | None) -> None:
        self._data["charcoal_baseline_flush_flow"] = value

    @property
    def charcoal_baseline_flush_tds(self) -> float | None:
        return self._data.get("charcoal_baseline_flush_tds")

    @charcoal_baseline_flush_tds.setter
    def charcoal_baseline_flush_tds(self, value: float | None) -> None:
        self._data["charcoal_baseline_flush_tds"] = value

    @property
    def strainer_baseline_boost_pressure(self) -> float | None:
        return self._data.get("strainer_baseline_boost_pressure")

    @strainer_baseline_boost_pressure.setter
    def strainer_baseline_boost_pressure(self, value: float | None) -> None:
        self._data["strainer_baseline_boost_pressure"] = value

    # ── Energy estimation rolling averages ──

    @property
    def avg_run_power_watts(self) -> float | None:
        return self._data.get("avg_run_power_watts")

    @avg_run_power_watts.setter
    def avg_run_power_watts(self, value: float | None) -> None:
        self._data["avg_run_power_watts"] = value

    @property
    def avg_flush_power_watts(self) -> float | None:
        return self._data.get("avg_flush_power_watts")

    @avg_flush_power_watts.setter
    def avg_flush_power_watts(self, value: float | None) -> None:
        self._data["avg_flush_power_watts"] = value

    @property
    def avg_flush_duration_minutes(self) -> float | None:
        return self._data.get("avg_flush_duration_minutes")

    @avg_flush_duration_minutes.setter
    def avg_flush_duration_minutes(self, value: float | None) -> None:
        self._data["avg_flush_duration_minutes"] = value

    @property
    def power_runs_tracked(self) -> int:
        return self._data.get("power_runs_tracked", 0)

    @power_runs_tracked.setter
    def power_runs_tracked(self, value: int) -> None:
        self._data["power_runs_tracked"] = value


class SpectraHistoryStorage:
    """Manages run history for the Spectra Watermaker integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        max_records: int = DEFAULT_HISTORY_LIMIT,
    ) -> None:
        self._store = Store[dict[str, Any]](
            hass, STORAGE_VERSION, f"{STORAGE_KEY_HISTORY}_{entry_id}"
        )
        self._max_records = max_records
        self._runs: list[RunRecord] = []
        self._flushes: list[FlushRecord] = []

    async def async_load(self) -> None:
        """Load run and flush history from storage."""
        stored = await self._store.async_load()
        if stored and "runs" in stored:
            self._runs = [RunRecord.from_dict(r) for r in stored["runs"]]
        if stored and "flushes" in stored:
            self._flushes = [FlushRecord.from_dict(f) for f in stored["flushes"]]
        _LOGGER.debug("Loaded %d run, %d flush history records", len(self._runs), len(self._flushes))

    async def async_save(self) -> None:
        """Save run and flush history to storage."""
        await self._store.async_save({
            "runs": [r.to_dict() for r in self._runs],
            "flushes": [f.to_dict() for f in self._flushes],
        })

    @property
    def runs(self) -> list[RunRecord]:
        """All stored run records, newest first."""
        return self._runs

    @property
    def last_run(self) -> RunRecord | None:
        """Most recent run record."""
        return self._runs[0] if self._runs else None

    def add_run(self, record: RunRecord) -> None:
        """Add a run record. Trims to max_records."""
        self._runs.insert(0, record)
        self._runs = self._runs[: self._max_records]

    def get_history(self, limit: int = 10) -> list[dict]:
        """Get last N runs as dicts for service responses."""
        return [r.to_dict() for r in self._runs[:limit]]

    # Flush history
    @property
    def flushes(self) -> list[FlushRecord]:
        """All stored flush records, newest first."""
        return self._flushes

    @property
    def last_flush_record(self) -> FlushRecord | None:
        """Most recent flush record."""
        return self._flushes[0] if self._flushes else None

    def add_flush(self, record: FlushRecord) -> None:
        """Add a flush record. Trims to max_records."""
        self._flushes.insert(0, record)
        self._flushes = self._flushes[: self._max_records]
