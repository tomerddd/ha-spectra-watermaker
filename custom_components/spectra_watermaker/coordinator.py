"""DataUpdateCoordinator for Spectra Watermaker."""
from __future__ import annotations

import asyncio
import logging
import math
import re
import dataclasses
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import SpectraClient
from .const import (
    CONF_PRODUCT_FLOW_FACTOR,
    DEFAULT_PRODUCT_FLOW_FACTOR,
    LEGACY_LITERS_FACTOR,
    FLOW_MAX_GAP_SEC,
    ANOMALY_STARTUP_SKIP_SEC,
    ANOMALY_FLUSH_SKIP_SEC,
    CONF_AUTO_OFF_DELAY,
    CONF_FILL_LEVEL_SENSOR,
    CONF_HOST,
    CONF_POWER_SENSOR,
    CONF_POWER_SWITCH,
    CONF_TANK_FULL_THRESHOLD,
    CONF_TANK_SENSOR_PORT,
    CONF_TANK_SENSOR_STBD,
    DEFAULT_AUTO_OFF_MINUTES,
    DEFAULT_FILL_TARGET,
    DEFAULT_RUN_DURATION_HOURS,
    DEFAULT_TANK_FULL_DEBOUNCE_SEC,
    DEFAULT_TANK_FULL_THRESHOLD,
    DEFAULT_WS_DATA_PORT,
    DEFAULT_WS_UI_PORT,
    DOMAIN,
    EMA_ALPHA,
    EVENT_SPECTRA_WATERMAKER,
    FILL_CAPACITY_ATTR,
    FILL_ESTIMATE_MARGIN,
    FILL_MAX_HOURS,
    FILL_MIN_HOURS,
    FILL_LEVEL_EMA_ALPHA,
    STARTUP_RETRY_DELAY_SEC,
    STARTUP_RETRY_MAX_MINUTES,
    FILL_RATE_HISTORY_RUNS,
    FILL_TARGET_DEBOUNCE_SEC,
    FILL_TARGET_HYSTERESIS,
    FILL_TARGET_MIN,
    FLUSH_END_TDS_CHECK,
    PAGES_PROMPT,
    PPM_IGNORE_STARTUP_SEC,
    get_model_profile,
)
from .models import (
    FlushRecord,
    RunRecord,
    SpectraData,
    SpectraUIState,
    StopReason,
    WaterDestination,
    WatermakerState,
    WaterQuality,
)
from .protocol import SpectraProtocol
from .storage import SpectraHistoryStorage, SpectraStorage

_LOGGER = logging.getLogger(__name__)

# Time after toggle_tank 1->0 before collecting PPM stats
_PPM_POST_TOGGLE_DELAY = 30.0

# How long with both WS down before going to error state
_BOTH_DOWN_TIMEOUT = 30.0
# While OFF, check this often whether the unit is powered by something else
_OFF_PROBE_INTERVAL = timedelta(seconds=60)



def _flow_dt(last_t: float) -> float:
    """Seconds since the previous flow sample, for liter integration.

    First sample counts as 1 s; gaps (e.g. a reconnect) are capped at
    FLOW_MAX_GAP_SEC so a stale reading isn't stretched over the outage.
    """
    if not last_t:
        return 1.0
    return min(max(time.monotonic() - last_t, 0.0), FLOW_MAX_GAP_SEC)

class SpectraCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for Spectra Watermaker.

    Owns the protocol/client, processes callbacks, manages run tracking,
    tank-full auto-stop, and auto power-off.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # Push-based, no polling
        )
        self.config_entry = entry
        self._host: str = entry.data[CONF_HOST]
        self._power_switch: str | None = entry.data.get(CONF_POWER_SWITCH)
        # CONF_POWER_SENSOR is reserved for future use (power-based state fallback)
        self._power_sensor: str | None = entry.data.get(CONF_POWER_SENSOR)
        self._tank_port: str | None = entry.data.get(CONF_TANK_SENSOR_PORT)
        self._tank_stbd: str | None = entry.data.get(CONF_TANK_SENSOR_STBD)
        # Single sensor (e.g. an HA template over the in-service tanks) used for
        # fill-to-target runs. Target mode is only offered when this is set.
        self._fill_sensor: str | None = entry.data.get(CONF_FILL_LEVEL_SENSOR)

        # Options (with defaults)
        self._tank_full_threshold: float = entry.data.get(
            CONF_TANK_FULL_THRESHOLD, DEFAULT_TANK_FULL_THRESHOLD
        )
        self._auto_off_minutes: int = int(entry.options.get(
            CONF_AUTO_OFF_DELAY, DEFAULT_AUTO_OFF_MINUTES
        ))
        self._flow_factor: float = float(entry.options.get(
            CONF_PRODUCT_FLOW_FACTOR, DEFAULT_PRODUCT_FLOW_FACTOR
        ))

        # Protocol layer
        self._client = SpectraClient(
            host=self._host,
            data_port=DEFAULT_WS_DATA_PORT,
            ui_port=DEFAULT_WS_UI_PORT,
            on_data=self._on_data_message,
            on_ui_state=self._on_ui_message,
            on_data_connected=self._on_data_connected,
            on_ui_connected=self._on_ui_connected,
        )
        self._protocol = SpectraProtocol(self._client)
        self._storage = SpectraStorage(hass, entry.entry_id)
        self._history = SpectraHistoryStorage(hass, entry.entry_id)

        # State
        self._state: WatermakerState = WatermakerState.OFF
        self._data: SpectraData = SpectraData()
        self._ui_state: SpectraUIState = SpectraUIState()
        self._data_connected: bool = False
        self._ui_connected: bool = False
        self._both_down_since: float | None = None

        # Run tracking
        self._run_start_time: datetime | None = None
        self._run_liters: float = 0.0
        self._last_saved_liters: float = 0.0
        self._last_incremental_save: float = 0.0
        self._run_flow_last_t: float = 0.0
        self._run_ppm_samples: list[float] = []
        self._run_pressure_samples: list[float] = []
        self._run_temp_samples: list[float] = []
        self._run_start_monotonic: float = 0.0
        self._time_to_fill: float | None = None
        self._filling_started: bool = False
        self._ppm_collection_enabled: bool = False
        self._ppm_post_toggle_time: float = 0.0
        self._last_toggle_tank: str = ""
        self._stop_reason: str = StopReason.MANUAL
        self._data_incomplete: bool = False
        self._integration_started: bool = False
        self._last_data_time: float = 0.0

        # Run duration setting
        self._run_duration: float = DEFAULT_RUN_DURATION_HOURS

        # Fill-to-target: default target (number entity) and the target of the
        # current run (None = timed run).
        self._fill_target: float = float(DEFAULT_FILL_TARGET)
        self._active_fill_target: float | None = None
        self._fill_target_timer: asyncio.TimerHandle | None = None
        # Fill projections (dashboard milestones): smoothed level and a round
        # milestone fixed at run start.
        self._fill_level_ema: float | None = None
        self._fill_milestone: float | None = None

        # Auto power-off
        self._auto_off_timer: asyncio.TimerHandle | None = None
        self._power_interrupt_active = False
        self._integration_powered_on: bool = False

        # Tank full debounce
        self._tank_full_timer: asyncio.TimerHandle | None = None
        self._tanks_over_full: set[str] = set()
        self._tank_unsub: list[CALLBACK_TYPE] = []
        self._power_unsub: CALLBACK_TYPE | None = None
        self._probe_unsub: CALLBACK_TYPE | None = None

        # Event / anomaly monitoring
        self._model_profile: dict | None = None
        self._fired_anomalies: set[str] = set()
        self._requested_duration: float = DEFAULT_RUN_DURATION_HOURS
        # One-shot retry of a start-up salinity abort (see STARTUP_RETRY_*)
        self._last_start_args: dict[str, float | None] | None = None
        self._startup_retry_used = False
        self._tank_port_start: float | None = None
        self._tank_stbd_start: float | None = None
        self._flush_tds_samples: list[float] = []
        self._flush_pressure_samples: list[float] = []
        self._flush_flow_samples: list[float] = []
        self._flush_liters: float = 0.0
        self._flush_start_time: float = 0.0
        self._flush_flow_last_t: float = 0.0
        self._run_power_samples: list[float] = []
        self._flush_power_samples: list[float] = []
        self._flush_start_tank_port: float | None = None
        self._flush_start_tank_stbd: float | None = None
        self._last_prefilter_health: float | None = None
        self._last_charcoal_health: float | None = None
        self._last_strainer_health: float | None = None

        # Periodic time polling task
        self._time_poll_task: asyncio.Task[None] | None = None

        # Elapsed/remaining time from UI
        self._elapsed_time: str | None = None
        self._remaining_time: str | None = None
        self._filter_condition: float | None = None
        self._flush_progress: float | None = None
        self._autostore_countdown: str | None = None

    # ──────────────────────────────────────────────
    # Public properties
    # ──────────────────────────────────────────────

    @property
    def state(self) -> WatermakerState:
        """Current watermaker state."""
        return self._state

    @property
    def sensor_data(self) -> SpectraData:
        """Latest sensor data from port 9001."""
        return self._data

    @property
    def ui_state(self) -> SpectraUIState:
        """Latest UI state from port 9000."""
        return self._ui_state

    @property
    def ui_message(self) -> str | None:
        """Text on the device screen (label0: label1), e.g. 'POWER INTERRUPT'."""
        ui = self._ui_state
        parts = [
            (getattr(ui, f"label{i}", "") or "").replace("<br/>", " ").strip()
            for i in (0, 1)
        ]
        text = ": ".join(p for p in parts if p)
        return text or None

    @property
    def is_connected(self) -> bool:
        """Whether at least one WebSocket is connected."""
        return self._data_connected or self._ui_connected

    @property
    def data_connected(self) -> bool:
        """Whether port 9001 is connected."""
        return self._data_connected

    @property
    def ui_connected(self) -> bool:
        """Whether port 9000 is connected."""
        return self._ui_connected

    @property
    def is_running(self) -> bool:
        """Whether watermaker is running or flushing."""
        return self._state in (WatermakerState.RUNNING, WatermakerState.FLUSHING)

    @property
    def is_filling_tank(self) -> bool:
        """Whether actively filling tank (running + water to tank)."""
        return (
            self._state == WatermakerState.RUNNING
            and self._ui_state.water_destination == WaterDestination.TANK
        )

    @property
    def water_destination(self) -> WaterDestination:
        """Current water destination."""
        return self._ui_state.water_destination

    @property
    def water_quality(self) -> WaterQuality | None:
        """Current water quality derived from TDS."""
        if self._state != WatermakerState.RUNNING:
            return None
        if self._data.product_tds_ppm <= 0:
            return None
        return WaterQuality.from_ppm(self._data.product_tds_ppm)

    @property
    def protocol(self) -> SpectraProtocol:
        """Access the protocol layer for commands."""
        return self._protocol

    @property
    def storage(self) -> SpectraStorage:
        """Access persistent storage."""
        return self._storage

    @property
    def history(self) -> SpectraHistoryStorage:
        """Access run history storage."""
        return self._history

    @property
    def run_duration(self) -> float:
        """Configured run duration in hours."""
        return self._run_duration

    @run_duration.setter
    def run_duration(self, value: float) -> None:
        """Set run duration and persist to storage."""
        self._run_duration = max(0.25, min(8.0, value))
        self._storage.run_duration = self._run_duration
        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_run_duration"
        )

    @property
    def has_fill_sensor(self) -> bool:
        """Whether fill-to-target runs are available."""
        return bool(self._fill_sensor)

    @property
    def fill_level(self) -> float | None:
        """Current reading of the fill level sensor (%)."""
        return self._get_tank_level(self._fill_sensor)

    @property
    def fill_target(self) -> float:
        """Default fill-to-target percentage."""
        return self._fill_target

    @fill_target.setter
    def fill_target(self, value: float) -> None:
        """Set default fill target and persist to storage."""
        self._fill_target = max(float(FILL_TARGET_MIN), min(100.0, value))
        self._storage.fill_target = self._fill_target
        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_fill_target"
        )

    @property
    def fill_capacity(self) -> float | None:
        """Capacity (L) behind the fill sensor, from its capacity_liters attribute."""
        state = self.hass.states.get(self._fill_sensor) if self._fill_sensor else None
        if state is None:
            return None
        try:
            cap = float(state.attributes.get(FILL_CAPACITY_ATTR))
        except (TypeError, ValueError):
            return None
        return cap if cap > 0 else None

    def _fill_rate_pct_h(self) -> float | None:
        """Fill rate in %/h: this run's average once established, else history."""
        cap = self.fill_capacity
        if not cap:
            return None
        rate = None
        if self._run_start_monotonic:
            elapsed_h = (time.monotonic() - self._run_start_monotonic) / 3600
            if elapsed_h >= 10 / 60 and self._run_liters > 5:
                rate = self._run_liters / elapsed_h
        if rate is None:
            rate = self._recent_production_lph()
        return rate / cap * 100 if rate > 0 else None

    def _remaining_run_minutes(self) -> float | None:
        """Minutes left on the device timer (parsed from the UI string)."""
        text = self._remaining_time or ""
        hours = re.search(r"(\d+)\s*h", text)
        mins = re.search(r"(\d+)\s*m", text)
        if hours or mins:
            return (int(hours.group(1)) if hours else 0) * 60 + (int(mins.group(1)) if mins else 0)
        if self._run_start_monotonic:
            elapsed = (time.monotonic() - self._run_start_monotonic) / 60
            return max(0.0, self._requested_duration * 60 - elapsed)
        return None

    @property
    def _filling_projection_ready(self) -> bool:
        return (
            self._state == WatermakerState.RUNNING
            and self._fill_sensor is not None
            and self._fill_level_ema is not None
        )

    @property
    def fill_end_level(self) -> float | None:
        """Target (target mode) or projected level at timer end (time mode)."""
        if not self._filling_projection_ready:
            return None
        if self._active_fill_target is not None:
            return self._active_fill_target
        rate = self._fill_rate_pct_h()
        remaining = self._remaining_run_minutes()
        if rate is None or remaining is None:
            return None
        return round(min(100.0, self._fill_level_ema + rate * remaining / 60), 1)

    @property
    def fill_end_eta(self) -> float | None:
        """Minutes until the end level is reached."""
        if not self._filling_projection_ready:
            return None
        if self._active_fill_target is None:
            remaining = self._remaining_run_minutes()
            return round(remaining) if remaining is not None else None
        return self._eta_minutes(self._active_fill_target)

    @property
    def fill_milestone_level(self) -> float | None:
        """Round milestone on the way (None once reached or if none fits)."""
        if not self._filling_projection_ready or self._fill_milestone is None:
            return None
        if self._fill_level_ema >= self._fill_milestone:
            self._fill_milestone = None
            return None
        return self._fill_milestone

    @property
    def fill_milestone_eta(self) -> float | None:
        """Minutes until the milestone is reached."""
        level = self.fill_milestone_level
        return self._eta_minutes(level) if level is not None else None

    def _eta_minutes(self, level: float) -> float | None:
        rate = self._fill_rate_pct_h()
        if rate is None or self._fill_level_ema is None:
            return None
        return round(max(0.0, (level - self._fill_level_ema) / rate * 60))

    @staticmethod
    def _nice_milestone(start: float, end: float) -> float | None:
        """A round level roughly halfway from start to end (multiples of 10, then 5)."""
        mid = (start + end) / 2
        for step, gap in ((10, 5), (5, 3)):
            candidates = [
                v for v in range(step, 100, step) if start + gap < v < end - gap
            ]
            if candidates:
                return float(min(candidates, key=lambda v: abs(v - mid)))
        return None

    def _init_fill_projection(self) -> None:
        """Seed smoothing and fix the milestone at run start."""
        self._fill_level_ema = self._get_tank_level(self._fill_sensor)
        self._fill_milestone = None
        if self._fill_level_ema is None:
            return
        if self._active_fill_target is not None:
            end = self._active_fill_target
        else:
            rate = self._fill_rate_pct_h()
            end = (
                min(100.0, self._fill_level_ema + rate * self._requested_duration)
                if rate is not None else None
            )
        if end is not None:
            self._fill_milestone = self._nice_milestone(self._fill_level_ema, end)

    @property
    def active_fill_target(self) -> float | None:
        """Target % of the current run, or None for a timed run."""
        return self._active_fill_target

    @property
    def tank_full_threshold(self) -> float:
        """Tank full auto-stop threshold percentage."""
        return self._tank_full_threshold

    @tank_full_threshold.setter
    def tank_full_threshold(self, value: float) -> None:
        """Set tank full threshold and persist to storage."""
        self._tank_full_threshold = max(50.0, min(100.0, value))
        self._storage.tank_full_threshold = self._tank_full_threshold
        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_tank_threshold"
        )

    @property
    def elapsed_time(self) -> str | None:
        """Elapsed time string from UI."""
        return self._elapsed_time

    @property
    def remaining_time(self) -> str | None:
        """Remaining time string from UI."""
        return self._remaining_time

    @property
    def filter_condition(self) -> float | None:
        """Filter condition percentage."""
        return self._filter_condition

    @property
    def flush_progress(self) -> float | None:
        """Flush progress percentage."""
        return self._flush_progress

    @property
    def autostore_countdown(self) -> str | None:
        """Autostore countdown string."""
        return self._autostore_countdown

    @property
    def current_run_liters(self) -> float | None:
        """Liters produced in the current run (None if not running)."""
        if self._state not in (WatermakerState.RUNNING, WatermakerState.FLUSHING):
            return None
        return round(self._run_liters, 1)

    @property
    def run_progress(self) -> float | None:
        """Run progress as a percentage (0-100).

        RUNNING: 0-92% based on elapsed/(elapsed+remaining).
        FLUSHING: 92-100% based on flush gauge progress.
        IDLE/OFF/other: None.
        """
        if self._state == WatermakerState.RUNNING:
            elapsed = self._parse_time_to_minutes(self._elapsed_time)
            remaining = self._parse_time_to_minutes(self._remaining_time)
            if elapsed is None or remaining is None:
                return None
            total = elapsed + remaining
            if total <= 0:
                return None
            return round(elapsed / total * 92.0, 1)
        if self._state == WatermakerState.FLUSHING:
            fp = self._flush_progress
            if fp is None:
                return None
            return round(92.0 + (fp / 100.0 * 8.0), 1)
        return None

    @property
    def energy_estimate_wh(self) -> float | None:
        """Estimated energy in Wh for the current or planned run + flush."""
        run_power = self._storage.avg_run_power_watts
        flush_power = self._storage.avg_flush_power_watts
        flush_dur_min = self._storage.avg_flush_duration_minutes
        if run_power is None:
            return None

        flush_wh = (
            flush_power * flush_dur_min / 60
            if flush_power is not None and flush_dur_min is not None
            else 0.0
        )

        if self._state == WatermakerState.RUNNING:
            remaining_min = self._parse_time_to_minutes(self._remaining_time)
            if remaining_min is not None:
                return round(run_power * remaining_min / 60 + flush_wh, 1)
            return None
        if self._state == WatermakerState.FLUSHING:
            if flush_power is None or flush_dur_min is None:
                return None
            fp = self._flush_progress
            if fp is not None and fp > 0:
                remaining_frac = max(0.0, (100.0 - fp) / 100.0)
                return round(flush_power * flush_dur_min / 60 * remaining_frac, 1)
            return round(flush_wh, 1)

        # Idle/off: estimate for configured run duration
        run_wh = run_power * self._run_duration
        return round(run_wh + flush_wh, 1)

    @property
    def energy_estimate_attrs(self) -> dict[str, Any]:
        """Extra attributes for the energy estimate sensor."""
        s = self._storage
        run_wh = (
            s.avg_run_power_watts * self._run_duration
            if s.avg_run_power_watts is not None
            else None
        )
        flush_wh = (
            s.avg_flush_power_watts * s.avg_flush_duration_minutes / 60
            if s.avg_flush_power_watts is not None and s.avg_flush_duration_minutes is not None
            else None
        )
        total_wh = (
            (run_wh or 0) + (flush_wh or 0)
            if run_wh is not None
            else None
        )
        tracked = s.power_runs_tracked
        if tracked > 10:
            confidence = "high"
        elif tracked >= 3:
            confidence = "medium"
        else:
            confidence = "low"
        return {
            "avg_run_power_watts": s.avg_run_power_watts,
            "avg_flush_power_watts": s.avg_flush_power_watts,
            "avg_flush_duration_minutes": s.avg_flush_duration_minutes,
            "estimated_run_wh": round(run_wh, 1) if run_wh is not None else None,
            "estimated_flush_wh": round(flush_wh, 1) if flush_wh is not None else None,
            "estimated_total_wh": round(total_wh, 1) if total_wh is not None else None,
            "confidence": confidence,
            "runs_tracked": tracked,
        }

    def _parse_time_to_minutes(self, time_str: str | None) -> float | None:
        """Parse a time string like '1h 20m', '45m', '2h' into minutes."""
        if not time_str:
            return None
        time_str = time_str.strip()
        total = 0.0
        hours_match = re.search(r'(\d+)\s*h', time_str)
        mins_match = re.search(r'(\d+)\s*m', time_str)
        if not hours_match and not mins_match:
            return None
        if hours_match:
            total += float(hours_match.group(1)) * 60
        if mins_match:
            total += float(mins_match.group(1))
        return total

    @property
    def last_run(self) -> RunRecord | None:
        """Most recent run record."""
        return self._history.last_run

    @property
    def command_in_progress(self) -> bool:
        """Whether a command sequence is in progress."""
        return self._protocol.command_in_progress

    # ──────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────

    async def async_start(self) -> None:
        """Start the coordinator: load storage, connect WebSockets, subscribe to tanks."""
        await self._storage.async_load()
        await self._history.async_load()

        # Restore persisted number entity values
        if self._storage.run_duration is not None:
            self._run_duration = self._storage.run_duration
        if self._storage.tank_full_threshold is not None:
            self._tank_full_threshold = self._storage.tank_full_threshold
        if self._storage.fill_target is not None:
            self._fill_target = self._storage.fill_target

        # Keep the stored flush-flow baseline in the units of the current
        # product flow factor, so charcoal health doesn't jump when it changes.
        old_factor = self._storage.flow_factor
        if old_factor != self._flow_factor:
            base = self._storage.charcoal_baseline_flush_flow
            if base is not None:
                self._storage.charcoal_baseline_flush_flow = round(
                    base * self._flow_factor / (old_factor or 1.0), 1
                )
            _LOGGER.info(
                "Product flow factor %s -> %s; charcoal flush-flow baseline %s -> %s",
                old_factor, self._flow_factor, base,
                self._storage.charcoal_baseline_flush_flow,
            )
            self._storage.flow_factor = self._flow_factor
            await self._storage.async_save()

        # Determine initial state based on power switch
        if self._power_switch:
            power_state = self.hass.states.get(self._power_switch)
            if power_state and power_state.state == "off":
                # Outlet is definitively off — don't connect
                self._state = WatermakerState.OFF
            else:
                # Outlet is on, unavailable, or unknown at startup — try to connect.
                # During HA startup, entities may not be loaded yet, so we default
                # to attempting connection rather than assuming off.
                self._state = WatermakerState.BOOTING
                await self._client.connect()
        else:
            # No power switch — assume always powered
            self._state = WatermakerState.BOOTING
            await self._client.connect()

        # Subscribe to tank sensors for auto-stop
        self._subscribe_tanks()

        # Watch the outlet switch so internal state stays in sync with the
        # physical power state (auto-off, external turn-off, startup timing).
        self._subscribe_power_switch()

        # Catch the unit being powered outside the integration (outlet bypassed,
        # turned on by hand, plug unavailable) while we think it is OFF.
        self._probe_unsub = async_track_time_interval(
            self.hass, self._async_probe_when_off, _OFF_PROBE_INTERVAL
        )

        self.async_set_updated_data({})

    async def async_stop(self) -> None:
        """Stop the coordinator: disconnect WebSockets, cancel timers."""
        self._stop_time_polling()
        self._cancel_auto_off_timer()
        self._cancel_tank_full_timer()
        self._cancel_fill_target_timer()

        for unsub in self._tank_unsub:
            unsub()
        self._tank_unsub.clear()

        if self._power_unsub:
            self._power_unsub()
            self._power_unsub = None

        if self._probe_unsub:
            self._probe_unsub()
            self._probe_unsub = None

        await self._client.disconnect()
        await self._storage.async_save()
        await self._history.async_save()

    async def _async_update_data(self) -> dict[str, Any]:
        """Not used — push-based coordinator."""
        return {}

    # ──────────────────────────────────────────────
    # Commands
    # ──────────────────────────────────────────────

    async def async_start_watermaker(
        self,
        duration_hours: float | None = None,
        target_percent: float | None = None,
        *,
        _retry: bool = False,
    ) -> bool:
        """Start the watermaker with full sequence.

        Handles power-on, boot prompts, duration setting, and start.
        With target_percent, runs until the fill level sensor reaches the target;
        the device run time is then an estimate used only as a safety cap.
        """
        if self._state == WatermakerState.RUNNING:
            _LOGGER.warning("Watermaker is already running")
            return False

        if self._protocol.command_in_progress:
            _LOGGER.warning("Another command is in progress")
            return False

        # Reconcile with the physical outlet before starting. If the outlet is
        # off (or unavailable) the unit cannot actually be running/idle/booting,
        # so any non-OFF state is stale — force OFF so the power-on sequence below
        # fires regardless of what the in-memory state claims.
        if self._power_switch:
            power_state = self.hass.states.get(self._power_switch)
            outlet_off = power_state is not None and power_state.state == "off"
            outlet_unknown = power_state is None or power_state.state != "on"
            # An unavailable plug proves nothing; trust a live connection then.
            if self._state != WatermakerState.OFF and (
                outlet_off or (outlet_unknown and not self._client.connected)
            ):
                _LOGGER.info(
                    "Outlet is %s but state was %s — resetting to OFF before start",
                    power_state.state if power_state else "unavailable",
                    self._state,
                )
                self._state = WatermakerState.OFF

        # Remember what was asked for, so a start-up salinity abort can retry it
        self._last_start_args = {"duration_hours": duration_hours, "target_percent": target_percent}
        self._startup_retry_used = _retry

        fill_target: float | None = None
        if target_percent is not None:
            if not self._fill_sensor:
                _LOGGER.error("Fill-to-target requested but no fill level sensor is configured")
                return False
            level = self._get_tank_level(self._fill_sensor)
            if level is None:
                _LOGGER.error("Fill level sensor %s has no valid reading", self._fill_sensor)
                return False
            fill_target = min(float(target_percent), self._tank_full_threshold)
            if level >= fill_target:
                _LOGGER.warning(
                    "Fill level %.1f%% already at/above target %.1f%% — not starting",
                    level, fill_target,
                )
                self._fire_event(
                    "target_already_reached",
                    target_percent=fill_target,
                    fill_level_pct=level,
                )
                return False
            duration_hours = self._estimate_fill_hours(level, fill_target)

        duration = duration_hours if duration_hours is not None else self._run_duration
        self._requested_duration = duration
        self._cancel_auto_off_timer()
        self._integration_started = True

        # Power on if needed
        if self._power_switch and self._state == WatermakerState.OFF:
            self._integration_powered_on = True
            outlet = self.hass.states.get(self._power_switch)
            if outlet is not None and outlet.state in ("on", "off"):
                _LOGGER.info("Powering on watermaker outlet")
                await self.hass.services.async_call(
                    "switch", "turn_on", {"entity_id": self._power_switch}
                )
            else:
                _LOGGER.warning(
                    "Outlet %s is %s — trying to reach the unit directly",
                    self._power_switch, outlet.state if outlet else "missing",
                )
            self._state = WatermakerState.BOOTING
            self.async_set_updated_data({})

            # Fresh WebSocket connection (resets any stale backoff)
            await self._client.reconnect()

            # Wait for WebSocket connection (up to 60s for boot)
            for _ in range(30):
                if self._ui_connected:
                    break
                await asyncio.sleep(2.0)

            if not self._ui_connected:
                _LOGGER.error("Timeout waiting for WebSocket after power-on")
                self._state = WatermakerState.ERROR
                self.async_set_updated_data({})
                return False

            # Wait for initial UI message
            await asyncio.sleep(2.0)

            # Dismiss boot prompts
            if not await self._protocol.dismiss_prompts():
                _LOGGER.error("Failed to dismiss boot prompts")
                self._state = WatermakerState.ERROR
                self.async_set_updated_data({})
                return False
        elif self._state not in (
            WatermakerState.IDLE,
            WatermakerState.PROMPT,
            WatermakerState.BOOTING,
        ):
            # Need to be idle, prompt, or booting (recovery) to start
            if self._ui_connected and self._ui_state.is_startup_page:
                await self._protocol.dismiss_prompts()
            elif self._state != WatermakerState.IDLE:
                _LOGGER.warning("Cannot start from state %s", self._state)
                return False

        self._state = WatermakerState.STARTING
        # Set before the start sequence: the RUNNING transition (and the
        # run_started event) can fire while protocol.start() is still waiting.
        self._active_fill_target = fill_target
        self.async_set_updated_data({})

        success = await self._protocol.start(duration)
        if not success:
            self._state = WatermakerState.IDLE if self._ui_connected else WatermakerState.ERROR
            self._integration_started = False
            self._active_fill_target = None
            self.async_set_updated_data({})
            return False

        return True

    async def async_stop_watermaker(self, reason: str = StopReason.MANUAL) -> bool:
        """Stop the watermaker."""
        self._stop_reason = reason
        success = await self._protocol.stop()
        if success:
            _LOGGER.info("Stop command sent (reason: %s)", reason)
        return success

    async def async_flush(self) -> bool:
        """Trigger manual flush."""
        if self._state not in (WatermakerState.IDLE, WatermakerState.PROMPT):
            # Try dismiss prompts first
            if self._state == WatermakerState.OFF and self._power_switch:
                _LOGGER.info("Powering on for flush")
                self._integration_powered_on = True
                await self.hass.services.async_call(
                    "switch", "turn_on", {"entity_id": self._power_switch}
                )
                self._state = WatermakerState.BOOTING
                self.async_set_updated_data({})
                await self._client.connect()
                for _ in range(15):
                    if self._ui_connected:
                        break
                    await asyncio.sleep(2.0)
                if not self._ui_connected:
                    _LOGGER.error("Timeout waiting for WebSocket for flush")
                    return False
                await asyncio.sleep(2.0)
                await self._protocol.dismiss_prompts()

        return await self._protocol.flush()

    async def async_toggle_destination(self) -> bool:
        """Toggle water destination between tank and overboard."""
        return await self._protocol.toggle_destination()

    async def async_reset_prefilter(self) -> None:
        """Reset prefilter tracking and capture baseline feed pressure."""
        self._storage.reset_prefilter()
        if self._data.feed_pressure_psi > 0 and self._state == WatermakerState.RUNNING:
            self._storage.prefilter_baseline_feed_pressure = round(self._data.feed_pressure_psi, 1)
            _LOGGER.info("Prefilter baseline captured: feed_p=%.1f PSI", self._data.feed_pressure_psi)
        await self._storage.async_save()
        self.async_set_updated_data({})

    async def async_reset_charcoal(self) -> None:
        """Reset charcoal filter tracking and capture baseline flush values."""
        self._storage.reset_charcoal()
        self._last_charcoal_health = None
        # Baselines captured at next flush completion via _on_flush_complete
        await self._storage.async_save()
        self.async_set_updated_data({})

    async def async_reset_strainer(self) -> None:
        """Reset raw water strainer tracking and capture baseline boost pressure."""
        self._storage.reset_strainer()
        if self._data.boost_pressure_psi > 0 and self._state == WatermakerState.RUNNING:
            self._storage.strainer_baseline_boost_pressure = round(self._data.boost_pressure_psi, 1)
            _LOGGER.info("Strainer baseline captured: boost_p=%.1f PSI", self._data.boost_pressure_psi)
        await self._storage.async_save()
        self.async_set_updated_data({})

    async def async_power_on(self) -> None:
        """Turn on power switch."""
        if not self._power_switch:
            return
        self._cancel_auto_off_timer()
        self._integration_powered_on = True
        await self.hass.services.async_call(
            "switch", "turn_on", {"entity_id": self._power_switch}
        )
        self._state = WatermakerState.BOOTING
        self.async_set_updated_data({})
        await self._client.reconnect()

        # Wait for WebSocket connection (up to 60s for boot)
        for _ in range(30):
            if self._ui_connected:
                break
            await asyncio.sleep(2.0)

        if not self._ui_connected:
            _LOGGER.warning("Timeout waiting for WebSocket after power-on — state reset to OFF")
            self._state = WatermakerState.OFF
            self._integration_powered_on = False
            self.async_set_updated_data({})

    async def async_power_off(self) -> None:
        """Turn off power switch (only if not flushing)."""
        if not self._power_switch:
            return
        if self._state == WatermakerState.FLUSHING:
            _LOGGER.warning("Cannot power off during flush — waiting for completion")
            return
        self._cancel_auto_off_timer()
        await self._client.disconnect()
        await self.hass.services.async_call(
            "switch", "turn_off", {"entity_id": self._power_switch}
        )
        self._state = WatermakerState.OFF
        self._integration_powered_on = False
        self.async_set_updated_data({})

    # ──────────────────────────────────────────────
    # Callbacks from client
    # ──────────────────────────────────────────────

    @callback
    def _on_data_message(self, data: SpectraData) -> None:
        """Handle port 9001 data message."""
        if self._flow_factor != 1.0:
            data = dataclasses.replace(
                data, product_flow_gph=round(data.product_flow_gph * self._flow_factor, 2)
            )
        old_data = self._data
        self._data = data
        self._last_data_time = time.monotonic()

        # Update state from sensor data
        new_state = self._protocol.detect_state(data)
        self._handle_state_transition(new_state)

        # Run tracking: accumulate liters and PPM
        if self._state == WatermakerState.RUNNING and self._run_start_time:
            self._track_run_data(data)
            self._check_anomalies(data, "running")

        # Flush tracking
        if self._state == WatermakerState.FLUSHING:
            self._track_flush_data(data)
            self._check_anomalies(data, "flushing")

        self.async_set_updated_data({})

    @callback
    def _on_ui_message(self, ui_state: SpectraUIState) -> None:
        """Handle port 9000 UI message."""
        old_ui = self._ui_state
        self._ui_state = ui_state
        self._protocol.update_ui_state(ui_state)

        # Extract time/filter/flush info from UI
        self._extract_ui_data(ui_state)

        # Track toggle_tank transitions
        if old_ui.toggle_tank != ui_state.toggle_tank:
            self._handle_toggle_change(old_ui.toggle_tank, ui_state.toggle_tank)

        # POWER INTERRUPT (page 10): the controller lost power. Close out any
        # run that was in progress and press OK so the unit is back at idle.
        is_power_interrupt = (
            ui_state.page == "10" and "power interrupt" in ui_state.label0.lower()
        )
        if is_power_interrupt and not self._power_interrupt_active:
            self._handle_power_interrupt()
        self._power_interrupt_active = is_power_interrupt

        # Detect mid-run prompts
        if self._state == WatermakerState.RUNNING and ui_state.page in PAGES_PROMPT:
            self._handle_mid_run_prompt(ui_state)

        # Update state from UI
        new_state = self._protocol.detect_state(self._data)
        self._handle_state_transition(new_state)

        self.async_set_updated_data({})

    @callback
    def _on_data_connected(self, connected: bool) -> None:
        """Handle port 9001 connection state change."""
        self._data_connected = connected
        _LOGGER.info("Data WebSocket (9001) %s", "connected" if connected else "disconnected")

        if connected:
            self._both_down_since = None
            if self._state == WatermakerState.BOOTING:
                # Will be updated by next message
                pass
        else:
            self._check_both_down()

        self.async_set_updated_data({})

    @callback
    def _on_ui_connected(self, connected: bool) -> None:
        """Handle port 9000 connection state change."""
        self._ui_connected = connected
        _LOGGER.info("UI WebSocket (9000) %s", "connected" if connected else "disconnected")

        if connected:
            self._both_down_since = None
        else:
            if self._state == WatermakerState.RUNNING:
                self._data_incomplete = True
            self._check_both_down()

        self.async_set_updated_data({})

    # ──────────────────────────────────────────────
    # Filter health estimation
    # ──────────────────────────────────────────────

    @property
    def prefilter_health_pct(self) -> float | None:
        """Estimate prefilter health based on feed pressure rise.

        New filter = 100%, at pressure_limit = 0%.
        Computed while running, last known value shown otherwise.
        """
        baseline = self._storage.prefilter_baseline_feed_pressure
        if baseline is None:
            return self._last_prefilter_health
        if self._state == WatermakerState.RUNNING and self._data.feed_pressure_psi > 0:
            profile = self._ensure_model_profile()
            limit = profile["pressure_limit"]
            if limit > baseline:
                health = max(0.0, min(100.0, (limit - self._data.feed_pressure_psi) / (limit - baseline) * 100))
                self._last_prefilter_health = round(health, 0)
        return self._last_prefilter_health

    @property
    def charcoal_health_pct(self) -> float | None:
        """Estimate charcoal filter health based on flush flow drop.

        New filter = 100%, no flow = 0%.
        Computed during flushing, last known value shown otherwise.
        """
        baseline = self._storage.charcoal_baseline_flush_flow
        if baseline is None or baseline <= 0:
            return self._last_charcoal_health
        if self._state == WatermakerState.FLUSHING and self._flush_flow_samples:
            avg_flow = sum(self._flush_flow_samples[-10:]) / len(self._flush_flow_samples[-10:])
            health = max(0.0, min(100.0, avg_flow / baseline * 100))
            self._last_charcoal_health = round(health, 0)
        return self._last_charcoal_health

    @property
    def strainer_health_pct(self) -> float | None:
        """Estimate strainer health based on boost pressure drop.

        New strainer = 100%, at alarm threshold (10 PSI) = 0%.
        Computed while running, last known value shown otherwise.
        """
        baseline = self._storage.strainer_baseline_boost_pressure
        if baseline is None:
            return self._last_strainer_health
        if self._state == WatermakerState.RUNNING and self._data.boost_pressure_psi > 0:
            alarm = 10.0
            if baseline > alarm:
                health = max(0.0, min(100.0, (self._data.boost_pressure_psi - alarm) / (baseline - alarm) * 100))
                self._last_strainer_health = round(health, 0)
        return self._last_strainer_health

    # ──────────────────────────────────────────────
    # Events and anomaly detection
    # ──────────────────────────────────────────────

    def _get_tank_level(self, entity_id: str | None) -> float | None:
        """Get current tank level from HA state."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state and state.state not in ("unknown", "unavailable"):
            try:
                return round(float(state.state), 1)
            except (ValueError, TypeError):
                pass
        return None

    def _recent_production_lph(self) -> float:
        """Average liters/hour delivered to the tank over recent real runs."""
        rates = [
            r.liters_produced
            * (1.0 if r.liters_timed else LEGACY_LITERS_FACTOR)
            * (self._flow_factor / (r.flow_factor or 1.0))
            / (r.duration_minutes / 60)
            for r in self._history.runs
            if str(r.stop_reason) != StopReason.ERROR
            and r.duration_minutes >= 20
            and r.liters_produced > 0
        ][:FILL_RATE_HISTORY_RUNS]
        if rates:
            return sum(rates) / len(rates)
        return self._ensure_model_profile()["production_gph"] * 3.785

    def _estimate_fill_hours(self, level: float, target: float) -> float:
        """Device run time for a fill-to-target run (safety cap, not the stop).

        Needs a capacity_liters attribute on the fill sensor; without it the
        longest duration is used and the target stop does the work.
        """
        capacity: float | None = None
        state = self.hass.states.get(self._fill_sensor) if self._fill_sensor else None
        if state is not None:
            try:
                capacity = float(state.attributes.get(FILL_CAPACITY_ATTR))
            except (TypeError, ValueError):
                capacity = None
        if not capacity or capacity <= 0:
            _LOGGER.info(
                "Fill sensor has no %s attribute — using %.2f h cap",
                FILL_CAPACITY_ATTR, FILL_MAX_HOURS,
            )
            return FILL_MAX_HOURS

        rate = self._recent_production_lph()
        liters = (target - level) / 100 * capacity
        hours = math.ceil(liters / rate * FILL_ESTIMATE_MARGIN * 4) / 4
        hours = max(FILL_MIN_HOURS, min(FILL_MAX_HOURS, hours))
        _LOGGER.info(
            "Fill %.1f%% -> %.1f%%: %.0f L at %.0f L/h, x%.1f margin = %.2f h cap",
            level, target, liters, rate, FILL_ESTIMATE_MARGIN, hours,
        )
        return hours

    def _fire_event(self, event_type: str, **data: Any) -> None:
        """Fire a spectra_watermaker_event with tank levels included."""
        data["type"] = event_type
        data["tank_port_pct"] = self._get_tank_level(self._tank_port)
        data["tank_stbd_pct"] = self._get_tank_level(self._tank_stbd)
        _LOGGER.info("Firing event: %s %s", event_type, {k: v for k, v in data.items() if k != "type"})
        self.hass.bus.async_fire(EVENT_SPECTRA_WATERMAKER, data)

    def _ensure_model_profile(self) -> dict:
        """Ensure model profile is loaded from device name."""
        if self._model_profile is None:
            self._model_profile = get_model_profile(self._data.device)
            _LOGGER.info(
                "Model profile loaded for '%s': pressure_limit=%s, production_gph=%s",
                self._data.device,
                self._model_profile["pressure_limit"],
                self._model_profile["production_gph"],
            )
        return self._model_profile

    def _check_anomalies(self, data: SpectraData, phase: str) -> None:
        """Check sensor values against model-specific thresholds."""
        if phase == "running":
            elapsed = time.monotonic() - self._run_start_monotonic
            if elapsed < ANOMALY_STARTUP_SKIP_SEC:
                return
            # Don't check if HP pump hasn't reached operating pressure yet
            if data.feed_pressure_psi < 50:
                return
        if phase == "flushing" and self._flush_start_time > 0:
            flush_elapsed = time.monotonic() - self._flush_start_time
            if flush_elapsed < ANOMALY_FLUSH_SKIP_SEC:
                return

        profile = self._ensure_model_profile()
        checks = profile.get(f"{phase}_checks", []) if phase == "flushing" else profile.get("running_checks", [])

        for check in checks:
            value = getattr(data, check["field"], None)
            if value is None:
                continue
            key = f"{phase}_{check['metric']}"
            if key in self._fired_anomalies:
                continue

            min_val = check.get("min")
            max_val = check.get("max")
            is_low = min_val is not None and value < min_val
            is_high = max_val is not None and value > max_val

            if is_low or is_high:
                self._fired_anomalies.add(key)
                causes = check.get("causes_low", []) if is_low else check.get("causes_high", [])
                self._fire_event(
                    "anomaly",
                    metric=check["metric"],
                    value=round(value, 1),
                    expected_min=min_val,
                    expected_max=max_val,
                    possible_causes=causes,
                    phase=phase,
                )

    def _check_flush_end_tds(self) -> None:
        """Check end-of-flush TDS against threshold."""
        if not self._flush_tds_samples:
            return
        # Use average of last 10 samples as end-of-flush TDS
        recent = self._flush_tds_samples[-10:]
        avg_tds = sum(recent) / len(recent)
        check = FLUSH_END_TDS_CHECK
        if check["max"] is not None and avg_tds > check["max"]:
            self._fire_event(
                "anomaly",
                metric=check["metric"],
                value=round(avg_tds, 1),
                expected_min=None,
                expected_max=check["max"],
                possible_causes=check["causes_high"],
                phase="flushing",
            )

    def _handle_mid_run_prompt(self, ui_state: SpectraUIState) -> None:
        """Handle prompt pages that appear during a run."""
        page = ui_state.page
        label0 = getattr(ui_state, "label0", "") or ""
        label1 = getattr(ui_state, "label1", "") or ""
        message = label0
        if label1:
            message = f"{label0}: {label1}".replace("<br/>", " ").strip()

        _LOGGER.warning("Mid-run prompt on page %s: %s", page, message)

        # Fatal error pages — handled by _handle_run_error in state transition
        if page in ("43", "14") or "salinity" in message.lower() or "warning" in label0.lower():
            return

        # Non-fatal: fire warning event and auto-dismiss
        self._fire_event("warning", page=page, message=message, state=str(self._state))

        # Auto-dismiss
        self.hass.async_create_task(
            self._dismiss_mid_run_prompt(page),
            name="spectra_dismiss_mid_run",
        )

    def _handle_power_interrupt(self) -> None:
        """Handle the POWER INTERRUPT screen (controller lost power).

        A cold boot from the outlet also shows it, so only a run that was in
        progress is reported. The run is not restarted automatically: repeated
        interrupts point at the supply, and restarting into one is pointless.
        """
        was_running = self._run_start_time is not None or self._state in (
            WatermakerState.RUNNING,
            WatermakerState.STARTING,
        )
        _LOGGER.warning(
            "POWER INTERRUPT on device (state %s, run active: %s)",
            self._state,
            was_running,
        )
        if was_running:
            elapsed = (
                round((datetime.now(timezone.utc) - self._run_start_time).total_seconds() / 60, 1)
                if self._run_start_time
                else 0.0
            )
            liters = round(self._run_liters, 1)
            self._stop_reason = StopReason.POWER_LOSS
            self._end_run_tracking()
            self._fire_event(
                "power_interrupt",
                previous_state=str(self._state),
                elapsed_minutes=elapsed,
                liters=liters,
            )
        if not self._protocol.command_in_progress:
            self.hass.async_create_task(
                self._protocol.dismiss_prompts(),
                name="spectra_dismiss_power_interrupt",
            )

    async def _dismiss_mid_run_prompt(self, page: str) -> None:
        """Dismiss a non-fatal prompt during a run."""
        await asyncio.sleep(1.0)
        if self._ui_connected:
            # Try OK/BUTTON0 first
            await self._client.send_command(page, "BUTTON0")
            _LOGGER.info("Auto-dismissed mid-run prompt on page %s", page)

    def _handle_run_error(self) -> None:
        """Handle a fatal error that stopped the run.

        Fires error event, dismisses the prompt, stops the post-error flush,
        and returns to idle.
        """
        ui = self._ui_state
        label0 = getattr(ui, "label0", "") or ""
        label1 = getattr(ui, "label1", "") or ""
        error_msg = f"{label0}: {label1}".replace("<br/>", " ").strip()

        duration_minutes = 0.0
        if self._run_start_time:
            duration_minutes = (datetime.now(timezone.utc) - self._run_start_time).total_seconds() / 60

        if self._integration_started:
            retry_args = self._last_start_args
            retry_used = self._startup_retry_used
        else:
            # Started at the unit's own panel: rerun with the device's duration
            retry_args = {"duration_hours": self._requested_duration, "target_percent": None}
            retry_used = False
        will_retry = (
            not retry_used
            and duration_minutes <= STARTUP_RETRY_MAX_MINUTES
            and "salinity" in error_msg.lower()
        )

        self._end_run_tracking()

        self._fire_event(
            "run_error",
            duration_minutes=round(duration_minutes, 1),
            error_page=ui.page,
            error_message=error_msg,
            will_retry=will_retry,
        )

        # Dismiss prompt and stop post-error flush to return to idle
        self.hass.async_create_task(
            self._dismiss_error_and_stop_flush(
                ui.page, retry_args=(retry_args or {}) if will_retry else None
            ),
            name="spectra_dismiss_error",
        )

    async def _dismiss_error_and_stop_flush(
        self, page: str, retry_args: dict[str, float | None] | None = None
    ) -> None:
        """Dismiss error prompt, wait for flush, stop it, return to idle.

        With retry_args, restart once from idle (start-up salinity abort).
        """
        try:
            # Dismiss the error prompt
            await asyncio.sleep(1.0)
            if self._ui_connected:
                await self._client.send_command(page, "BUTTON0")
                _LOGGER.info("Dismissed error prompt on page %s", page)

            # Wait for flushing state (Spectra auto-flushes after error)
            for _ in range(15):
                if self._state == WatermakerState.FLUSHING:
                    break
                await asyncio.sleep(2.0)

            # Stop the flush after a few seconds (let it run briefly)
            if self._state == WatermakerState.FLUSHING:
                await asyncio.sleep(5.0)
                await self._protocol.stop()
                _LOGGER.info("Stopped post-error flush")

            # Wait for idle
            for _ in range(15):
                if self._state in (WatermakerState.IDLE, WatermakerState.PROMPT):
                    break
                await asyncio.sleep(2.0)

            _LOGGER.info("Error recovery complete, state: %s", self._state)

            if retry_args is not None:
                await asyncio.sleep(STARTUP_RETRY_DELAY_SEC)
                if self._state != WatermakerState.IDLE:
                    _LOGGER.warning("Start-up retry skipped: state is %s, not idle", self._state)
                    return
                _LOGGER.info("Retrying start after start-up salinity abort: %s", retry_args)
                await self.async_start_watermaker(
                    retry_args.get("duration_hours"),
                    retry_args.get("target_percent"),
                    _retry=True,
                )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Error during dismiss/stop sequence")

    # ──────────────────────────────────────────────
    # State machine
    # ──────────────────────────────────────────────

    def _handle_state_transition(self, new_state: WatermakerState) -> None:
        """Handle state transitions and trigger side effects."""
        old_state = self._state

        # Don't regress from starting to idle during start sequence
        if (
            old_state == WatermakerState.STARTING
            and new_state == WatermakerState.IDLE
            and self._protocol.command_in_progress
        ):
            return

        if old_state == new_state:
            return

        _LOGGER.info("State transition: %s -> %s", old_state, new_state)
        self._state = new_state

        # Entering RUNNING
        if new_state == WatermakerState.RUNNING and old_state != WatermakerState.RUNNING:
            self._start_run_tracking()
            self._start_time_polling()

        # RUNNING -> FLUSHING (normal stop)
        if old_state == WatermakerState.RUNNING and new_state == WatermakerState.FLUSHING:
            self._end_run_tracking()

        # Entering FLUSHING — post-run flush, or a manual/auto flush from IDLE.
        # Start tracking unless a flush is already in progress (FLUSHING<->PROMPT
        # flicker); a start older than 30 min is a missed completion, so restart.
        if new_state == WatermakerState.FLUSHING and (
            old_state == WatermakerState.RUNNING
            or self._flush_start_time == 0.0
            or time.monotonic() - self._flush_start_time > 1800
        ):
            self._flush_tds_samples = []
            self._flush_pressure_samples = []
            self._flush_flow_samples = []
            self._flush_liters = 0.0
            self._flush_start_time = time.monotonic()
            self._flush_flow_last_t = 0.0
            self._flush_start_tank_port = self._get_tank_level(self._tank_port)
            self._flush_start_tank_stbd = self._get_tank_level(self._tank_stbd)
            self._fired_anomalies = set()

        # RUNNING -> IDLE (abnormal: flush skipped/interrupted)
        if old_state == WatermakerState.RUNNING and new_state == WatermakerState.IDLE:
            self._end_run_tracking()

        # RUNNING -> anything unexpected (excluding PROMPT which is handled below)
        if old_state == WatermakerState.RUNNING and new_state not in (
            WatermakerState.FLUSHING,
            WatermakerState.IDLE,
            WatermakerState.RUNNING,
            WatermakerState.PROMPT,
        ):
            self._stop_reason = StopReason.ERROR
            self._end_run_tracking()

        # FLUSHING -> IDLE (flush complete)
        if old_state == WatermakerState.FLUSHING and new_state == WatermakerState.IDLE:
            self._stop_time_polling()
            self._on_flush_complete()

        # Start auto-off timer on any transition to IDLE or PROMPT (catch-all)
        # This handles cases where FLUSHING->IDLE was missed (e.g., HA restart)
        if new_state in (WatermakerState.IDLE, WatermakerState.PROMPT) and self._auto_off_minutes > 0:
            if not self._auto_off_timer:
                self._start_auto_off_timer()

        # Check for external start (running without integration commanding it)
        if (
            new_state == WatermakerState.RUNNING
            and not self._integration_started
        ):
            _LOGGER.info("External start detected — tracking run")
            self._integration_powered_on = False

        # Prompt auto-dismiss during boot
        if new_state == WatermakerState.PROMPT and old_state == WatermakerState.BOOTING:
            self.hass.async_create_task(
                self._protocol.dismiss_prompts(),
                name="spectra_dismiss_prompts",
            )

        # Detect error or device reboot while running
        if old_state == WatermakerState.RUNNING and new_state == WatermakerState.PROMPT:
            page = self._ui_state.page
            label = (getattr(self._ui_state, "label1", "") or "").lower()
            if page in ("43", "14") or "salinity" in label or "warning" in (getattr(self._ui_state, "label0", "") or "").lower():
                self._stop_reason = StopReason.ERROR
                self._handle_run_error()
            else:
                self._stop_reason = StopReason.DEVICE_REBOOT

        # Detect device reboot (to booting, not prompt)
        if (
            old_state == WatermakerState.RUNNING
            and new_state == WatermakerState.BOOTING
        ):
            self._stop_reason = StopReason.DEVICE_REBOOT

    def _start_run_tracking(self) -> None:
        """Initialize run tracking for a new production run."""
        _LOGGER.info("Starting run tracking")
        self._run_start_time = datetime.now(timezone.utc)
        self._run_start_monotonic = time.monotonic()
        self._run_liters = 0.0
        self._last_saved_liters = 0.0
        self._last_incremental_save = time.monotonic()
        self._run_flow_last_t = 0.0
        self._run_ppm_samples = []
        self._run_pressure_samples = []
        self._run_temp_samples = []
        self._run_power_samples = []
        self._time_to_fill = None
        self._filling_started = False
        self._ppm_collection_enabled = False
        self._ppm_post_toggle_time = 0.0
        toggle_tank = self._ui_state.toggle_tank
        self._last_toggle_tank = toggle_tank
        self._stop_reason = StopReason.MANUAL
        self._data_incomplete = False
        self._cancel_auto_off_timer()
        self._fired_anomalies = set()
        self._tank_port_start = self._get_tank_level(self._tank_port)
        self._tank_stbd_start = self._get_tank_level(self._tank_stbd)

        self._cancel_fill_target_timer()
        self._init_fill_projection()
        self._fire_event(
            "run_started",
            duration_hours=self._requested_duration,
            target_percent=self._active_fill_target,
            fill_level_start_pct=self._get_tank_level(self._fill_sensor),
            tank_port_start_pct=self._tank_port_start,
            tank_stbd_start_pct=self._tank_stbd_start,
        )

        # If toggle_tank is already "0" at run start (filling tank from the beginning),
        # mark filling as started immediately and schedule PPM collection to begin
        # after the startup ignore period. The 30s post-toggle delay only applies
        # when toggle changes from 1→0 mid-run.
        if toggle_tank == "0":
            self._filling_started = True
            _LOGGER.info("toggle_tank already 0 at run start — scheduling PPM after %ds", PPM_IGNORE_STARTUP_SEC)
            self.hass.loop.call_later(
                PPM_IGNORE_STARTUP_SEC,
                self._enable_ppm_collection,
            )

    def _enable_ppm_collection(self) -> None:
        """Enable PPM collection — called after the startup ignore period."""
        if self._state == WatermakerState.RUNNING and self._ui_state.toggle_tank == "0":
            _LOGGER.debug("PPM collection enabled after startup ignore period")
            self._ppm_collection_enabled = True

    def _end_run_tracking(self) -> None:
        """Finalize and store the run record."""
        if not self._run_start_time:
            return

        end_time = datetime.now(timezone.utc)
        duration_minutes = (end_time - self._run_start_time).total_seconds() / 60

        avg_ppm = (
            sum(self._run_ppm_samples) / len(self._run_ppm_samples)
            if self._run_ppm_samples
            else None
        )
        min_ppm = min(self._run_ppm_samples) if self._run_ppm_samples else None
        max_ppm = max(self._run_ppm_samples) if self._run_ppm_samples else None
        avg_pressure = (
            sum(self._run_pressure_samples) / len(self._run_pressure_samples)
            if self._run_pressure_samples
            else None
        )
        avg_temp = (
            sum(self._run_temp_samples) / len(self._run_temp_samples)
            if self._run_temp_samples
            else None
        )
        avg_power = (
            sum(self._run_power_samples) / len(self._run_power_samples)
            if self._run_power_samples
            else None
        )

        record = RunRecord(
            start_time=self._run_start_time.isoformat(),
            end_time=end_time.isoformat(),
            duration_minutes=round(duration_minutes, 1),
            liters_produced=round(self._run_liters, 1),
            liters_timed=True,
            flow_factor=self._flow_factor,
            time_to_fill_seconds=(
                round(self._time_to_fill, 0) if self._time_to_fill is not None else None
            ),
            min_ppm=round(min_ppm, 1) if min_ppm is not None else None,
            max_ppm=round(max_ppm, 1) if max_ppm is not None else None,
            avg_ppm=round(avg_ppm, 1) if avg_ppm is not None else None,
            avg_feed_pressure_psi=(
                round(avg_pressure, 1) if avg_pressure is not None else None
            ),
            avg_water_temp_f=round(avg_temp, 1) if avg_temp is not None else None,
            stop_reason=self._stop_reason,
            data_incomplete=self._data_incomplete,
            avg_power_watts=round(avg_power, 1) if avg_power is not None else None,
        )

        self._history.add_run(record)
        self.hass.async_create_task(
            self._history.async_save(), name="spectra_save_history"
        )

        # Update totals (only the delta not yet saved incrementally)
        unsaved_liters = self._run_liters - self._last_saved_liters
        self._storage.total_liters += unsaved_liters
        self._storage.total_hours += duration_minutes / 60
        self._storage.prefilter_hours += duration_minutes / 60
        self._storage.charcoal_hours += duration_minutes / 60
        self._storage.strainer_hours += duration_minutes / 60

        # Update energy estimation EMA for run power
        if avg_power is not None:
            old = self._storage.avg_run_power_watts
            if old is None:
                self._storage.avg_run_power_watts = round(avg_power, 1)
            else:
                self._storage.avg_run_power_watts = round(
                    EMA_ALPHA * avg_power + (1 - EMA_ALPHA) * old, 1
                )
            self._storage.power_runs_tracked += 1

        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_storage"
        )

        _LOGGER.info(
            "Run complete: %.1f min, %.1f L, avg PPM: %s, reason: %s",
            duration_minutes,
            self._run_liters,
            avg_ppm,
            self._stop_reason,
        )

        # Fire run_completed event (only for non-error stops)
        # (power_loss gets its own power_interrupt event instead)
        if self._stop_reason not in (StopReason.ERROR, StopReason.POWER_LOSS):
            self._fire_event(
                "run_completed",
                duration_minutes=round(duration_minutes, 1),
                liters_produced=round(self._run_liters, 1),
                stop_reason=str(self._stop_reason),
                target_percent=self._active_fill_target,
                fill_level_pct=self._get_tank_level(self._fill_sensor),
                tank_port_start_pct=self._tank_port_start,
                tank_stbd_start_pct=self._tank_stbd_start,
            )

        self._run_start_time = None
        self._integration_started = False
        self._active_fill_target = None
        self._cancel_fill_target_timer()
        self._fill_level_ema = None
        self._fill_milestone = None

    def _read_power_sensor(self) -> float | None:
        """Read current power draw from configured power sensor entity."""
        if not self._power_sensor:
            return None
        state = self.hass.states.get(self._power_sensor)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def _track_run_data(self, data: SpectraData) -> None:
        """Track per-second production data during a run."""
        elapsed = time.monotonic() - self._run_start_monotonic

        # Sample power from configured power sensor
        power = self._read_power_sensor()
        if power is not None and power > 5:
            self._run_power_samples.append(power)

        # Accumulate liters: only while toggle_tank == 0 (filling tank).
        # Integrate over the real time between samples: updates arrive at
        # ~0.7/s, so assuming 1/s undercounted by ~28% (before 0.9.22).
        dt = _flow_dt(self._run_flow_last_t)
        self._run_flow_last_t = time.monotonic()
        if self._ui_state.toggle_tank == "0" and data.product_flow_gph > 0:
            self._run_liters += data.product_flow_lph * dt / 3600

        # Incremental save every 60s so liters aren't lost on crash/disconnect
        now = time.monotonic()
        if now - self._last_incremental_save >= 60.0:
            delta = self._run_liters - self._last_saved_liters
            if delta > 0:
                self._storage.total_liters += delta
                self._last_saved_liters = self._run_liters
                self.hass.async_create_task(
                    self._storage.async_save(), name="spectra_incremental_save"
                )
            self._last_incremental_save = now

        # Always collect pressure and temp
        if data.feed_pressure_psi > 0:
            self._run_pressure_samples.append(data.feed_pressure_psi)
        if data.water_temp_f > 32.1:  # Filter out disconnected sensor (32.0F)
            self._run_temp_samples.append(data.water_temp_f)

        # PPM tracking with startup ignore and post-toggle delay
        if elapsed < PPM_IGNORE_STARTUP_SEC:
            return

        if not self._ppm_collection_enabled:
            return

        if self._ui_state.toggle_tank != "0":
            return  # Ignore while overboard

        # Post-toggle delay
        if self._ppm_post_toggle_time > 0:
            if time.monotonic() - self._ppm_post_toggle_time < _PPM_POST_TOGGLE_DELAY:
                return

        if data.product_tds_ppm > 0:
            self._run_ppm_samples.append(data.product_tds_ppm)

    def _handle_toggle_change(self, old_toggle: str, new_toggle: str) -> None:
        """Handle toggle_tank state changes."""
        _LOGGER.debug("toggle_tank changed: %s -> %s", old_toggle, new_toggle)

        if new_toggle == "0" and old_toggle == "1":
            # Water now going to tank
            if not self._filling_started and self._run_start_time:
                # Record time_to_fill
                self._time_to_fill = time.monotonic() - self._run_start_monotonic
                self._filling_started = True
                _LOGGER.info("Water diverted to tank after %.0fs", self._time_to_fill)

            # Start PPM collection after post-toggle delay
            self._ppm_collection_enabled = True
            self._ppm_post_toggle_time = time.monotonic()

        elif new_toggle == "1" and old_toggle == "0":
            # Water diverted overboard — pause PPM collection
            self._ppm_collection_enabled = False

    def _track_flush_data(self, data: SpectraData) -> None:
        """Collect sensor data during flush cycle."""
        # Sample power from configured power sensor
        power = self._read_power_sensor()
        if power is not None and power > 5:
            self._flush_power_samples.append(power)
        if data.product_tds_ppm > 0:
            self._flush_tds_samples.append(data.product_tds_ppm)
        if data.feed_pressure_psi > 0:
            self._flush_pressure_samples.append(data.feed_pressure_psi)
        if data.product_flow_gph > 0:
            self._flush_flow_samples.append(data.product_flow_gph)
        # Liters used for flush, integrated over real time between samples
        dt = _flow_dt(self._flush_flow_last_t)
        self._flush_flow_last_t = time.monotonic()
        if data.product_flow_gph > 0:
            self._flush_liters += data.product_flow_lph * dt / 3600

    def _on_flush_complete(self) -> None:
        """Handle flush completion."""
        _LOGGER.info("Flush complete")
        self._storage.last_flush = datetime.now(timezone.utc).isoformat()
        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_flush"
        )

        self._fire_event(
            "flush_complete",
            flush_liters=round(getattr(self, "_flush_liters", 0.0), 1),
            tank_port_start_pct=getattr(self, "_flush_start_tank_port", None),
            tank_stbd_start_pct=getattr(self, "_flush_start_tank_stbd", None),
        )

        # Capture charcoal baseline on first flush after reset (no baseline yet)
        if self._storage.charcoal_baseline_flush_flow is None and self._flush_flow_samples:
            avg_flow = sum(self._flush_flow_samples) / len(self._flush_flow_samples)
            self._storage.charcoal_baseline_flush_flow = round(avg_flow, 1)
            _LOGGER.info("Charcoal baseline captured: flush_flow=%.1f GPH", avg_flow)
        if self._storage.charcoal_baseline_flush_tds is None and self._flush_tds_samples:
            end_tds = sum(self._flush_tds_samples[-10:]) / len(self._flush_tds_samples[-10:])
            self._storage.charcoal_baseline_flush_tds = round(end_tds, 1)
            _LOGGER.info("Charcoal baseline captured: end_tds=%.1f PPM", end_tds)

        # Save flush record to history
        flush_duration = time.monotonic() - self._flush_start_time if self._flush_start_time > 0 else 0.0
        avg_flush_power = (
            sum(self._flush_power_samples) / len(self._flush_power_samples)
            if self._flush_power_samples else None
        )
        flush_record = FlushRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            duration_seconds=round(flush_duration, 0),
            avg_flow_gph=(
                round(sum(self._flush_flow_samples) / len(self._flush_flow_samples), 1)
                if self._flush_flow_samples else None
            ),
            avg_pressure_psi=(
                round(sum(self._flush_pressure_samples) / len(self._flush_pressure_samples), 1)
                if self._flush_pressure_samples else None
            ),
            start_tds=round(self._flush_tds_samples[0], 0) if self._flush_tds_samples else None,
            end_tds=(
                round(sum(self._flush_tds_samples[-10:]) / len(self._flush_tds_samples[-10:]), 0)
                if self._flush_tds_samples else None
            ),
            liters_used=round(self._flush_liters, 1),
            avg_power_watts=round(avg_flush_power, 1) if avg_flush_power is not None else None,
        )
        self._history.add_flush(flush_record)
        self.hass.async_create_task(
            self._history.async_save(), name="spectra_save_flush_history"
        )

        # Update energy estimation EMAs for flush power and duration
        if avg_flush_power is not None:
            old = self._storage.avg_flush_power_watts
            if old is None:
                self._storage.avg_flush_power_watts = round(avg_flush_power, 1)
            else:
                self._storage.avg_flush_power_watts = round(
                    EMA_ALPHA * avg_flush_power + (1 - EMA_ALPHA) * old, 1
                )
        if flush_duration > 0:
            flush_duration_min = flush_duration / 60
            old_dur = self._storage.avg_flush_duration_minutes
            if old_dur is None:
                self._storage.avg_flush_duration_minutes = round(flush_duration_min, 1)
            else:
                self._storage.avg_flush_duration_minutes = round(
                    EMA_ALPHA * flush_duration_min + (1 - EMA_ALPHA) * old_dur, 1
                )
        self.hass.async_create_task(
            self._storage.async_save(), name="spectra_save_flush_energy"
        )

        # Log flush summary
        if self._flush_pressure_samples:
            avg_p = sum(self._flush_pressure_samples) / len(self._flush_pressure_samples)
            _LOGGER.info("Flush summary: avg pressure=%.1f PSI, samples=%d", avg_p, len(self._flush_pressure_samples))
        if self._flush_tds_samples:
            _LOGGER.info(
                "Flush TDS: start=%.0f, end=%.0f, samples=%d",
                self._flush_tds_samples[0],
                self._flush_tds_samples[-1],
                len(self._flush_tds_samples),
            )

        # Check end-of-flush TDS
        self._check_flush_end_tds()

        # Reset flush tracking
        self._flush_tds_samples = []
        self._flush_pressure_samples = []
        self._flush_flow_samples = []
        self._flush_power_samples = []
        self._fired_anomalies = set()
        self._flush_start_time = 0.0

        # Start auto power-off timer
        if self._auto_off_minutes > 0:
            self._start_auto_off_timer()

    def _extract_ui_data(self, ui: SpectraUIState) -> None:
        """Extract time/filter/flush data from UI state."""
        page = ui.page

        # Running pages: extract elapsed and remaining time
        # Page 5: label5 = remaining time, label8 = "Tank --" (NOT elapsed)
        # Page 6: label5 = remaining time, label8 = "Tank --" (NOT elapsed)
        # Page 30: label1 = elapsed time (label2 = "Elapsed time")
        # Page 31: label8 = elapsed time (label9 = "Elapsed time")
        # Page 32: no time data
        if page == "5":
            self._remaining_time = ui.label5 if ui.label5 else self._remaining_time
        elif page == "6":
            self._remaining_time = ui.label5 if ui.label5 else self._remaining_time
        elif page == "30":
            if ui.label1 and ui.label2 and "elapsed" in ui.label2.lower():
                self._elapsed_time = ui.label1
        elif page == "31":
            if ui.label8 and ui.label9 and "elapsed" in ui.label9.lower():
                self._elapsed_time = ui.label8

        # Filter condition
        fc = ui.filter_condition_pct
        if fc is not None:
            self._filter_condition = fc

        # Flush progress (page 2)
        if page == "2":
            try:
                self._flush_progress = float(ui.gauge0) if ui.gauge0 else None
            except (ValueError, TypeError):
                self._flush_progress = None
            # Remaining time during flush
            if ui.label1:
                self._remaining_time = ui.label1
        else:
            self._flush_progress = None

        # Autostore countdown (page 4)
        if page == "4" and ui.label1:
            self._autostore_countdown = ui.label1

        # Reset times when not running/flushing
        if page in {"4", "39", "48", "49"}:
            self._elapsed_time = None
            self._remaining_time = None

    # ──────────────────────────────────────────────
    # Tank full auto-stop
    # ──────────────────────────────────────────────

    def _subscribe_tanks(self) -> None:
        """Subscribe to tank sensor state changes."""
        entities: list[str] = []
        if self._tank_port:
            entities.append(self._tank_port)
        if self._tank_stbd:
            entities.append(self._tank_stbd)
        if self._fill_sensor and self._fill_sensor not in entities:
            entities.append(self._fill_sensor)

        if not entities:
            return

        unsub = async_track_state_change_event(
            self.hass, entities, self._on_tank_state_change
        )
        self._tank_unsub.append(unsub)

    def _subscribe_power_switch(self) -> None:
        """Subscribe to the outlet switch to keep state in sync with hardware."""
        if not self._power_switch:
            return
        self._power_unsub = async_track_state_change_event(
            self.hass, [self._power_switch], self._on_power_switch_change
        )

    @callback
    def _on_power_switch_change(self, event: Event) -> None:
        """Keep internal state in sync with the physical outlet switch.

        The outlet can be turned off outside the integration's control (auto-off
        race, another automation, power glitch) or resolve to "off" late during
        HA startup. Whenever that happens the unit is unpowered and cannot be in
        any active state, so reconcile to OFF. A manual power-on boots/connects.
        """
        new_state = event.data.get("new_state")
        if not new_state:
            return
        outlet = new_state.state

        if outlet == "off":
            if self._state != WatermakerState.OFF:
                _LOGGER.info(
                    "Outlet turned off — syncing watermaker state to OFF (was %s)",
                    self._state,
                )
                self._cancel_auto_off_timer()
                self._integration_powered_on = False
                self._state = WatermakerState.OFF
                self.hass.async_create_task(
                    self._client.disconnect(),
                    name="spectra_outlet_off_disconnect",
                )
                self.async_set_updated_data({})
        elif outlet == "on":
            # Ignore the on-event from our own start/flush/power-on sequence
            # (those set _integration_powered_on before flipping the switch).
            if (
                self._state == WatermakerState.OFF
                and not self._ui_connected
                and not self._integration_powered_on
            ):
                _LOGGER.info("Outlet turned on externally — booting and connecting")
                self._state = WatermakerState.BOOTING
                self.hass.async_create_task(
                    self._client.reconnect(),
                    name="spectra_outlet_on_connect",
                )
                self.async_set_updated_data({})

    @callback
    def _on_tank_state_change(self, event: Event) -> None:
        """Handle tank / fill level changes: tank-full safety stop and fill target."""
        if self._state != WatermakerState.RUNNING:
            self._cancel_tank_full_timer()
            self._cancel_fill_target_timer()
            self._tanks_over_full.clear()
            return

        new_state = event.data.get("new_state")
        if not new_state or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return

        try:
            level = float(new_state.state)
        except (ValueError, TypeError):
            return

        entity_id = new_state.entity_id
        if entity_id == self._fill_sensor:
            self._fill_level_ema = (
                level if self._fill_level_ema is None
                else self._fill_level_ema + FILL_LEVEL_EMA_ALPHA * (level - self._fill_level_ema)
            )
            self._check_fill_target(level)
        if entity_id not in (self._tank_port, self._tank_stbd):
            return

        # Track per tank: a below-threshold reading from the OTHER tank must not
        # cancel the debounce of a tank that is still full.
        if level >= self._tank_full_threshold:
            self._tanks_over_full.add(entity_id)
            if self._tank_full_timer is None:
                _LOGGER.debug(
                    "Tank %s at %.1f%% (>= %.1f%%), starting %ds debounce",
                    entity_id,
                    level,
                    self._tank_full_threshold,
                    DEFAULT_TANK_FULL_DEBOUNCE_SEC,
                )
                self._tank_full_timer = self.hass.loop.call_later(
                    DEFAULT_TANK_FULL_DEBOUNCE_SEC,
                    self._tank_full_fire,
                )
        else:
            self._tanks_over_full.discard(entity_id)
            if not self._tanks_over_full:
                self._cancel_tank_full_timer()

    def _check_fill_target(self, level: float) -> None:
        """Debounce the fill-target stop. Level sensors are noisy, so a pending
        stop is only cancelled when the level falls clearly below the target."""
        target = self._active_fill_target
        if target is None:
            return
        if level >= target:
            if self._fill_target_timer is None:
                _LOGGER.info(
                    "Fill level %.1f%% reached target %.1f%% — stopping in %ds unless it drops",
                    level, target, FILL_TARGET_DEBOUNCE_SEC,
                )
                self._fill_target_timer = self.hass.loop.call_later(
                    FILL_TARGET_DEBOUNCE_SEC, self._fill_target_fire
                )
        elif level < target - FILL_TARGET_HYSTERESIS:
            self._cancel_fill_target_timer()

    def _fill_target_fire(self) -> None:
        """Stop the run once the fill target held through the debounce."""
        self._fill_target_timer = None
        target = self._active_fill_target
        if self._state != WatermakerState.RUNNING or target is None:
            return
        level = self._get_tank_level(self._fill_sensor)
        _LOGGER.info("Fill target %.1f%% reached (level %s%%) — stopping", target, level)
        self._fire_event("target_reached", target_percent=target, fill_level_pct=level)
        self.hass.async_create_task(
            self.async_stop_watermaker(StopReason.TARGET_REACHED),
            name="spectra_fill_target_stop",
        )

    def _cancel_fill_target_timer(self) -> None:
        """Cancel the fill target debounce timer."""
        if self._fill_target_timer:
            self._fill_target_timer.cancel()
            self._fill_target_timer = None

    def _tank_full_fire(self) -> None:
        """Fire tank-full auto-stop after debounce."""
        self._tank_full_timer = None
        if self._state != WatermakerState.RUNNING:
            return

        _LOGGER.info("Tank full auto-stop triggered (threshold: %.1f%%)", self._tank_full_threshold)
        self.hass.bus.async_fire(
            f"{DOMAIN}_tank_full_stop",
            {"threshold": self._tank_full_threshold},
        )
        self.hass.async_create_task(
            self.async_stop_watermaker(StopReason.TANK_FULL),
            name="spectra_tank_full_stop",
        )

    def _cancel_tank_full_timer(self) -> None:
        """Cancel the tank full debounce timer."""
        if self._tank_full_timer:
            self._tank_full_timer.cancel()
            self._tank_full_timer = None

    # ──────────────────────────────────────────────
    # Auto power-off
    # ──────────────────────────────────────────────

    def _start_auto_off_timer(self) -> None:
        """Start the auto power-off timer."""
        self._cancel_auto_off_timer()
        delay = self._auto_off_minutes * 60
        _LOGGER.info("Auto power-off in %d minutes", self._auto_off_minutes)
        self._auto_off_timer = self.hass.loop.call_later(
            delay, self._auto_off_fire
        )

    def _auto_off_fire(self) -> None:
        """Fire auto power-off."""
        self._auto_off_timer = None
        if self._state not in (WatermakerState.IDLE, WatermakerState.OFF, WatermakerState.PROMPT):
            _LOGGER.debug("Auto power-off skipped — state is %s", self._state)
            return
        _LOGGER.info("Auto power-off firing")
        self._fire_event("power_off", reason="auto_timer")
        self.hass.async_create_task(
            self.async_power_off(), name="spectra_auto_off"
        )

    def _cancel_auto_off_timer(self) -> None:
        """Cancel the auto power-off timer."""
        if self._auto_off_timer:
            self._auto_off_timer.cancel()
            self._auto_off_timer = None

    # ──────────────────────────────────────────────
    # Periodic time polling
    # ──────────────────────────────────────────────

    def _start_time_polling(self) -> None:
        """Start periodic navigation to page 5 to read elapsed/remaining time."""
        self._stop_time_polling()
        self._time_poll_task = asyncio.create_task(
            self._poll_time_loop(), name="spectra_time_poll"
        )

    def _stop_time_polling(self) -> None:
        """Stop time polling."""
        if self._time_poll_task and not self._time_poll_task.done():
            self._time_poll_task.cancel()
            self._time_poll_task = None

    async def _poll_time_loop(self) -> None:
        """Navigate through pages while running to read elapsed and remaining time.

        Remaining time is on pages 5/6, elapsed time is on pages 30/31.
        Cycles: navigate right every 15s to pass through all running pages.
        """
        try:
            while self._state in (WatermakerState.RUNNING, WatermakerState.FLUSHING):
                if (
                    self._ui_connected
                    and not self._protocol.command_in_progress
                ):
                    page = self._ui_state.page
                    if page in ("5", "6", "30", "31", "32", "2"):
                        await self._client.send_command(page, "BUTTON2")
                        await asyncio.sleep(2.0)
                await asyncio.sleep(15.0)
        except asyncio.CancelledError:
            pass

    # ──────────────────────────────────────────────
    # Both-down detection
    # ──────────────────────────────────────────────

    async def _async_probe_when_off(self, _now: datetime | None = None) -> None:
        """While OFF and disconnected, reconnect if the unit turns out to be powered.

        The outlet-off handler disconnects and only reconnects when the outlet
        turns on again. If the unit is powered some other way (plug bypassed,
        started at the panel) the integration would otherwise stay blind and
        show OFF through a whole run. Once reconnected, the normal data/UI
        handlers pick up the real state, including an externally started run.
        """
        if (
            self._state != WatermakerState.OFF
            or self._client.connected
            or self._protocol.command_in_progress
        ):
            return
        if not await self._client.probe():
            return
        if self._state != WatermakerState.OFF or self._client.connected:
            return
        outlet = self.hass.states.get(self._power_switch) if self._power_switch else None
        _LOGGER.info(
            "Watermaker answers while state is OFF (outlet %s) — powered externally, reconnecting",
            outlet.state if outlet else "not configured",
        )
        self._state = WatermakerState.BOOTING
        self._integration_powered_on = False
        self.async_set_updated_data({})
        await self._client.reconnect()

    def _check_both_down(self) -> None:
        """Check if both WebSockets are down and transition to error."""
        if not self._data_connected and not self._ui_connected:
            if self._both_down_since is None:
                self._both_down_since = time.monotonic()
                # Schedule a re-check after the timeout elapses
                self.hass.loop.call_later(
                    _BOTH_DOWN_TIMEOUT + 1,
                    self._check_both_down,
                )
            elif time.monotonic() - self._both_down_since > _BOTH_DOWN_TIMEOUT:
                if self._state not in (WatermakerState.OFF, WatermakerState.ERROR):
                    _LOGGER.warning(
                        "Both WebSockets down for >%.0fs, transitioning to error",
                        _BOTH_DOWN_TIMEOUT,
                    )
                    self._state = WatermakerState.ERROR
                    self.async_set_updated_data({})
        else:
            self._both_down_since = None
