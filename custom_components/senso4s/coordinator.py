# Copyright 2026 Ken Sanislo
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Senso4s ActiveBluetoothProcessorCoordinator."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.active_update_processor import (
    ActiveBluetoothProcessorCoordinator,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    issue_registry as ir,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EMPTY_WEIGHT,
    CONF_ENABLE_HISTORY_POLLING,
    CONF_GAS_CAPACITY,
    CONF_HISTORY_POLL_INTERVAL,
    CONF_LAST_SETUP_DATE,
    CONF_M3_PER_KG,
    CONF_LOW_LEVEL_THRESHOLD,
    CONF_USAGE_MODE,
    CONF_WEIGHT_UNIT,
    DEFAULT_EMPTY_WEIGHT,
    DEFAULT_GAS_CAPACITY,
    DEFAULT_HISTORY_POLL_INTERVAL,
    DEFAULT_M3_PER_KG,
    DEFAULT_LOW_LEVEL_THRESHOLD,
    DEFAULT_USAGE_MODE,
    DEFAULT_WEIGHT_UNIT,
    DOMAIN,
    ISSUE_NEEDS_CALIBRATION,
    ISSUE_PASSIVE_SCANNING,
    MANUFACTURER,
    PASSIVE_HISTORY_MAX_POINTS,
    REFILL_THRESHOLD_PERCENT,
    UNIT_LB,
    UsageMode,
    kg_to_lb,
)
from .models import HistoryRecord, Senso4sDeviceData
from .parser import interpret_level_byte, parse_manufacturer_data

_LOGGER = logging.getLogger(__name__)

PROOF_OF_LIFE_INTERVAL = timedelta(seconds=30)
PASSIVE_HISTORY_STORAGE_VERSION = 1


def _format_mfr(manufacturer_data: dict) -> str:
    """Format a manufacturer-data dict for logging, or note its absence."""
    if not manufacturer_data:
        return "EMPTY"
    return " ".join(
        f"{mid:04x}:{bytes(p).hex()}" for mid, p in manufacturer_data.items()
    )


class Senso4sCoordinator(ActiveBluetoothProcessorCoordinator[Senso4sDeviceData]):
    """ActiveBluetooth coordinator for a single Senso4s device."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        address: str,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.address = address

        self.empty_weight_kg: float = entry.options.get(
            CONF_EMPTY_WEIGHT,
            entry.data.get(CONF_EMPTY_WEIGHT, DEFAULT_EMPTY_WEIGHT),
        )
        self.gas_capacity_kg: float = entry.options.get(
            CONF_GAS_CAPACITY,
            entry.data.get(CONF_GAS_CAPACITY, DEFAULT_GAS_CAPACITY),
        )
        self.usage_mode: UsageMode = UsageMode.from_value(
            entry.options.get(
                CONF_USAGE_MODE,
                entry.data.get(CONF_USAGE_MODE, DEFAULT_USAGE_MODE),
            )
        )
        self.low_level_threshold: int = entry.options.get(
            CONF_LOW_LEVEL_THRESHOLD,
            entry.data.get(CONF_LOW_LEVEL_THRESHOLD, DEFAULT_LOW_LEVEL_THRESHOLD),
        )
        self.weight_unit: str = entry.options.get(
            CONF_WEIGHT_UNIT,
            entry.data.get(CONF_WEIGHT_UNIT, DEFAULT_WEIGHT_UNIT),
        )
        self.history_poll_interval: int = entry.options.get(
            CONF_HISTORY_POLL_INTERVAL,
            entry.data.get(CONF_HISTORY_POLL_INTERVAL, DEFAULT_HISTORY_POLL_INTERVAL),
        )
        self.enable_history_polling: bool = entry.options.get(
            CONF_ENABLE_HISTORY_POLLING,
            entry.data.get(CONF_ENABLE_HISTORY_POLLING, True),
        )
        self.m3_per_kg: float = entry.options.get(
            CONF_M3_PER_KG,
            entry.data.get(CONF_M3_PER_KG, DEFAULT_M3_PER_KG),
        )

        self.data: Senso4sDeviceData = Senso4sDeviceData()
        self.data.gas_capacity_kg = self.gas_capacity_kg
        self.data.empty_weight_kg = self.empty_weight_kg
        self.data.usage_mode = self.usage_mode

        self.history: list[HistoryRecord] = []
        self.last_history_update: Optional[datetime] = None

        last_setup_str = entry.data.get(CONF_LAST_SETUP_DATE)
        self._last_known_setup_date: Optional[datetime] = None
        if last_setup_str:
            try:
                dt = datetime.fromisoformat(last_setup_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                self._last_known_setup_date = dt
            except (ValueError, TypeError):
                pass

        self._consumed_m3: Optional[float] = None

        self._poll_in_flight = False
        self._last_polled_gas_level: Optional[int] = None
        self._last_proof_of_life_time: Optional[float] = None
        self._cancel_proof_of_life: Any = None

        # Passive-scan detection: True once any advert carries manufacturer data.
        self._advert_mfr_seen = False
        self._passive_scan_empty_count = 0
        self._passive_scan_issue_active = False
        self._calibration_issue_active = False

        # Passive history: rolling window of advert-based percentage observations
        self._passive_history: list[dict] = []
        self._last_passive_pct: Optional[int] = None
        self._passive_store: Store = Store(
            hass,
            PASSIVE_HISTORY_STORAGE_VERSION,
            f"senso4s_{address.replace(':', '')}_passive_history",
        )

        super().__init__(
            hass=hass,
            logger=_LOGGER,
            address=address,
            # ACTIVE so HA commands adapters/proxies to solicit the scan
            # response, which is where the Senso4s mass/battery bytes live.
            # PASSIVE starves us of all advert data on proxies that have no
            # other reason to active-scan.
            mode=BluetoothScanningMode.ACTIVE,
            update_method=self._update_method,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_poll_history,
            connectable=True,
        )

    @property
    def device_name(self) -> str:
        suffix = self.address[-5:].replace(":", "")
        return f"Senso4s Gas Sensor ({suffix})"

    @property
    def friendly_device_label(self) -> str:
        """User-facing name (and area, if assigned) for repair/notification text.

        Resolves the registry name the user actually set, falling back to the
        address-suffix device_name when no registry entry exists yet.
        """
        device = dr.async_get(self.hass).async_get_device(
            identifiers={(DOMAIN, self.address)},
            connections={(dr.CONNECTION_BLUETOOTH, self.address)},
        )
        if device is None:
            return self.device_name
        name = device.name_by_user or device.name or self.device_name
        if device.area_id:
            area = ar.async_get(self.hass).async_get_area(device.area_id)
            if area is not None:
                return f"{name} ({area.name})"
        return name

    @property
    def name(self) -> str:
        # PassiveBluetoothProcessorEntity reads this for the device registry name.
        return self.device_name

    @property
    def device_info(self) -> dict[str, Any]:
        model = "Senso4s PLUS" if self.data.is_plus_model else "Senso4s BASIC"
        return {
            "identifiers": {(DOMAIN, self.address)},
            "name": self.device_name,
            "manufacturer": MANUFACTURER,
            "model": model,
            "connections": {("bluetooth", self.address)},
            "configuration_url": "https://github.com/darenshaw/senso4s_ble",
        }

    @property
    def service_info(self) -> Optional[BluetoothServiceInfoBleak]:
        return self._last_service_info

    @property
    def last_known_setup_date(self) -> Optional[datetime]:
        return self._last_known_setup_date

    @callback
    def async_start_proof_of_life(self) -> None:
        if self._cancel_proof_of_life is not None:
            return
        self._cancel_proof_of_life = async_track_time_interval(
            self.hass, self._async_proof_of_life_tick, PROOF_OF_LIFE_INTERVAL
        )

    @callback
    def async_stop_proof_of_life(self) -> None:
        if self._cancel_proof_of_life is not None:
            self._cancel_proof_of_life()
            self._cancel_proof_of_life = None

    @callback
    def async_start_periodic_poll(self) -> None:
        pass

    @callback
    def async_stop_periodic_poll(self) -> None:
        pass

    async def async_load_passive_history(self) -> None:
        data = await self._passive_store.async_load()
        if data and isinstance(data, list):
            self._passive_history = data
            if self._passive_history:
                self._last_passive_pct = self._passive_history[-1]["pct"]
                _LOGGER.debug(
                    "[%s] Loaded %d passive history points (last pct=%d)",
                    self.address,
                    len(self._passive_history),
                    self._last_passive_pct,
                )

    @callback
    def _record_passive_data_point(
        self, gas_level_percent: int, timestamp: datetime
    ) -> None:
        if gas_level_percent < 0 or gas_level_percent > 100:
            return

        if self._last_passive_pct == gas_level_percent:
            return

        # Detect refill: level increased significantly
        if (
            self._last_passive_pct is not None
            and gas_level_percent
            > self._last_passive_pct + REFILL_THRESHOLD_PERCENT
        ):
            _LOGGER.debug(
                "[%s] Passive history: refill detected (%d%% -> %d%%), "
                "resetting window",
                self.address,
                self._last_passive_pct,
                gas_level_percent,
            )
            self._passive_history.clear()

        self._passive_history.append(
            {"t": timestamp.isoformat(), "pct": gas_level_percent}
        )
        if len(self._passive_history) > PASSIVE_HISTORY_MAX_POINTS:
            self._passive_history = self._passive_history[
                -PASSIVE_HISTORY_MAX_POINTS:
            ]
        self._last_passive_pct = gas_level_percent

        _LOGGER.debug(
            "[%s] Passive history: recorded %d%% (%d points)",
            self.address,
            gas_level_percent,
            len(self._passive_history),
        )
        self.hass.async_create_task(
            self._passive_store.async_save(list(self._passive_history))
        )

    @callback
    def _async_proof_of_life_tick(self, _now: Any) -> None:
        # Enumerate every scanner hearing this device so the active/passive
        # split is visible: one scanner may carry the manufacturer data (scan
        # response, active) while another only sees the bare advert (passive).
        devices = bluetooth.async_scanner_devices_by_address(
            self.hass, self.address, connectable=False
        )
        self._check_passive_scanning(devices)
        info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=False
        )
        if info is None:
            _LOGGER.debug(
                "[%s] BLE RX [SCANNER] no advertisement cached", self.address
            )
            return
        cur = info.time
        if (
            self._last_proof_of_life_time is not None
            and cur == self._last_proof_of_life_time
        ):
            _LOGGER.debug(
                "[%s] BLE RX [SCANNER] device silent — no new advertisement "
                "in the last %.0fs",
                self.address,
                PROOF_OF_LIFE_INTERVAL.total_seconds(),
            )
            return
        gap = (
            cur - self._last_proof_of_life_time
            if self._last_proof_of_life_time is not None
            else 0.0
        )
        self._last_proof_of_life_time = cur
        scanners = " | ".join(
            "%s(RSSI %sdBm, mfr=%s)"
            % (
                d.scanner.source,
                getattr(d.advertisement, "rssi", "?"),
                _format_mfr(d.advertisement.manufacturer_data),
            )
            for d in devices
        )
        _LOGGER.debug(
            "[%s] BLE RX [SCANNER] %.1fs since previous; heard by %d scanner(s): %s",
            self.address,
            gap,
            len(devices),
            scanners or "(none)",
        )

        # Check if history cache is stale while the device is alive
        if (
            self.enable_history_polling
            and self.history_poll_interval > 0
            and not self._poll_in_flight
            and self._last_service_info is not None
        ):
            now = dt_util.now()
            stale = (
                self.last_history_update is None
                or (now - self.last_history_update).total_seconds()
                >= self.history_poll_interval * 60
            )
            if stale:
                self._debounced_poll.async_schedule_call()

    @callback
    def _check_passive_scanning(self, devices: list) -> None:
        """Warn when no scanner hearing this device delivers manufacturer data.

        Senso4s carries its mass/battery bytes in the scan response, which only
        active scanning retrieves. If every scanner that hears the device sees
        only the bare advert, the adapters in range are all passive-scanning.
        """
        has_mfr = any(d.advertisement.manufacturer_data for d in devices)
        if has_mfr or self._advert_mfr_seen:
            self._passive_scan_empty_count = 0
            self._clear_passive_scan_issue()
            return
        if not devices:
            return
        self._passive_scan_empty_count += 1
        if (
            self._passive_scan_empty_count >= 3
            and not self._passive_scan_issue_active
        ):
            _LOGGER.warning(
                "[%s] Advertisements carry no manufacturer data even though the "
                "integration requests active scanning — the adapter/proxy "
                "reaching this device isn't active-scanning (it may not support "
                "it). The live gas level and battery never arrive; falling back "
                "to slower connected reads.",
                self.address,
            )
            self._raise_passive_scan_issue()

    def _raise_passive_scan_issue(self) -> None:
        self._passive_scan_issue_active = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_PASSIVE_SCANNING}_{self.address}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PASSIVE_SCANNING,
            translation_placeholders={"device_name": self.device_name},
        )

    def _clear_passive_scan_issue(self) -> None:
        if not self._passive_scan_issue_active:
            return
        self._passive_scan_issue_active = False
        ir.async_delete_issue(
            self.hass, DOMAIN, f"{ISSUE_PASSIVE_SCANNING}_{self.address}"
        )

    @callback
    def check_calibration_issue(self) -> None:
        """Raise/clear the calibration repair as needs_calibration transitions.

        Must run on every state update, not just at setup — the device flips to
        0xFF (zeroing required) mid-run, while the integration is already loaded.
        """
        needs_cal = self.data.needs_calibration
        if needs_cal == self._calibration_issue_active:
            return
        self._calibration_issue_active = needs_cal
        issue_id = f"{ISSUE_NEEDS_CALIBRATION}_{self.address}"
        if needs_cal:
            _LOGGER.debug("[%s] Creating calibration issue", self.address)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NEEDS_CALIBRATION,
                translation_placeholders={"device_name": self.friendly_device_label},
                data={"entry_id": self.entry.entry_id},
            )
        else:
            _LOGGER.debug("[%s] Deleting calibration issue", self.address)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _update_method(
        self, service_info: BluetoothServiceInfoBleak
    ) -> Senso4sDeviceData:
        mfr_hex = " ".join(
            f"{mid:04x}:{bytes(payload).hex()}"
            for mid, payload in service_info.manufacturer_data.items()
        )
        _LOGGER.debug(
            "[%s] BLE RX [DISPATCH] via %s (RSSI: %s dBm): %s",
            self.address,
            service_info.source,
            getattr(service_info, "rssi", "?"),
            mfr_hex,
        )

        for mfr_id, mfr_data in service_info.manufacturer_data.items():
            parsed = parse_manufacturer_data(
                mfr_id, bytes(mfr_data), service_info.name, service_info.address
            )
            if parsed is None:
                continue
            self._advert_mfr_seen = True
            self._clear_passive_scan_issue()
            self.data.mac_address = parsed.mac_address
            self.data.name = parsed.name or self.data.name
            self.data.gas_level_percent = parsed.gas_level_percent
            self.data.battery_percent = parsed.battery_percent
            self.data.usage_mode = parsed.usage_mode
            self.data.is_plus_model = parsed.is_plus_model
            self.data.needs_calibration = parsed.needs_calibration
            self.data.has_error = parsed.has_error
            self.data.error_code = parsed.error_code
            self.data.anomalies = parsed.anomalies
            self.data.last_seen = dt_util.now()
            self.data.gas_capacity_kg = self.gas_capacity_kg
            self.data.empty_weight_kg = self.empty_weight_kg
            self._update_consumption()
            _LOGGER.debug(
                "[%s] BLE RX [PARSED] level=%s%% battery=%d%% mode=%s model=%s "
                "needs_cal=%s has_error=%s anomalies=%s",
                self.address,
                self.data.gas_level_percent
                if self.data.gas_level_percent >= 0
                else "N/A",
                self.data.battery_percent,
                self.data.usage_mode.name,
                "PLUS" if self.data.is_plus_model else "BASIC",
                self.data.needs_calibration,
                self.data.has_error,
                self.data.anomaly_names if self.data.anomalies else "none",
            )
            self._record_passive_data_point(
                parsed.gas_level_percent, self.data.last_seen
            )
            self.check_calibration_issue()
            break
        return self.data

    @callback
    def _needs_poll(
        self,
        service_info: BluetoothServiceInfoBleak,
        seconds_since_last_poll: float | None,
    ) -> bool:
        if self.hass.is_stopping:
            return False
        if self._poll_in_flight:
            return False
        if not self.enable_history_polling:
            return False
        # Only poll when gas level actually changed — dispatch can fire on
        # debug-byte or anomaly-flag changes that don't affect history.
        if (
            self._last_polled_gas_level is not None
            and self.data.gas_level_percent == self._last_polled_gas_level
        ):
            return False
        return True

    async def _async_poll_history(
        self, last_service_info: BluetoothServiceInfoBleak
    ) -> Senso4sDeviceData:
        from .ble_client import Senso4sBLEClient

        self._poll_in_flight = True
        client = Senso4sBLEClient(last_service_info)
        try:
            if not await client.connect():
                _LOGGER.debug(
                    "[%s] Poll: connect failed", self.address
                )
                return self.data

            setup_date = await client.read_setup_date()
            if setup_date is None and self._last_known_setup_date is not None:
                setup_date = self._last_known_setup_date
            if setup_date is None:
                _LOGGER.debug(
                    "[%s] Poll: no setup date available; skipping history read",
                    self.address,
                )
                return self.data

            if self.update_setup_date(setup_date):
                await self._sync_config_from_device(client, setup_date)

            history = await client.read_history(setup_date)
            self.update_history(history)

            # Passive-scanning adapters never deliver the advertisement mass
            # byte, so fill it from the level characteristic we can reach now.
            if not self._advert_mfr_seen or self.data.gas_level_percent < 0:
                mass_byte = await client.read_mass_level()
                if mass_byte is not None:
                    self._apply_mass_byte(mass_byte)

            self._last_polled_gas_level = self.data.gas_level_percent
        finally:
            await client.disconnect()
            self._poll_in_flight = False
        return self.data

    def _apply_mass_byte(self, level_byte: int) -> None:
        """Populate level state from a connected read of characteristic 00007082."""
        gas_level, needs_cal, has_error, error_code, anomalies = interpret_level_byte(
            level_byte
        )
        _LOGGER.debug(
            "[%s] Connected mass read: byte=0x%02X -> level=%s",
            self.address,
            level_byte,
            gas_level if gas_level >= 0 else "N/A",
        )
        self.data.gas_level_percent = gas_level
        self.data.needs_calibration = needs_cal
        self.data.has_error = has_error
        self.data.error_code = error_code
        self.data.anomalies = anomalies
        self.data.last_seen = dt_util.now()
        if gas_level >= 0:
            self._record_passive_data_point(gas_level, self.data.last_seen)
        self.check_calibration_issue()

    async def _sync_config_from_device(
        self, client, setup_date: datetime
    ) -> None:
        """Read cylinder config from device and persist after external change."""
        config = await client.read_config()
        if config is None:
            return

        _LOGGER.info(
            "[%s] External config change detected: "
            "empty_weight=%.2f kg, gas_capacity=%.2f kg",
            self.address,
            config.empty_weight_kg,
            config.gas_capacity_kg,
        )
        self.update_config(
            empty_weight_kg=config.empty_weight_kg,
            gas_capacity_kg=config.gas_capacity_kg,
        )
        new_data = {
            **self.entry.data,
            CONF_LAST_SETUP_DATE: setup_date.isoformat(),
        }
        new_options = {
            **self.entry.options,
            CONF_EMPTY_WEIGHT: config.empty_weight_kg,
            CONF_GAS_CAPACITY: config.gas_capacity_kg,
        }
        try:
            self.hass.config_entries.async_update_entry(
                self.entry, data=new_data, options=new_options
            )
        except Exception as err:
            _LOGGER.warning(
                "[%s] Failed to persist config: %s", self.address, err
            )

    def update_setup_date(self, setup_date: Optional[datetime]) -> bool:
        if setup_date is None:
            return False
        if self._last_known_setup_date is None:
            self._last_known_setup_date = setup_date
            return True
        if abs((setup_date - self._last_known_setup_date).total_seconds()) > 1:
            _LOGGER.debug(
                "[%s] Setup date changed: %s -> %s",
                self.address,
                self._last_known_setup_date,
                setup_date,
            )
            self._last_known_setup_date = setup_date
            return True
        return False

    def update_history(self, history: list[HistoryRecord]) -> None:
        self.history = history
        self.last_history_update = dt_util.now()
        _LOGGER.debug(
            "[%s] History updated: %d records, first=%s, last=%s",
            self.address,
            len(history),
            history[0].timestamp if history else None,
            history[-1].timestamp if history else None,
        )
        if history:
            _LOGGER.debug(
                "[%s] History gas values: first=%.2f kg, last=%.2f kg",
                self.address,
                history[0].remaining_gas_kg,
                history[-1].remaining_gas_kg,
            )

    def update_config(
        self,
        empty_weight_kg: Optional[float] = None,
        gas_capacity_kg: Optional[float] = None,
        usage_mode: Optional[UsageMode] = None,
        low_level_threshold: Optional[int] = None,
        weight_unit: Optional[str] = None,
        enable_history_polling: Optional[bool] = None,
        history_poll_interval: Optional[int] = None,
        m3_per_kg: Optional[float] = None,
    ) -> None:
        # Either of these moves the consumption baseline, so drop the held
        # value and let the next advert re-derive it rather than publish a
        # step that HA would read as consumption.
        if (gas_capacity_kg is not None and gas_capacity_kg != self.gas_capacity_kg) or (
            m3_per_kg is not None and m3_per_kg != self.m3_per_kg
        ):
            self._consumed_m3 = None
        if empty_weight_kg is not None:
            self.empty_weight_kg = empty_weight_kg
            self.data.empty_weight_kg = empty_weight_kg
        if gas_capacity_kg is not None:
            self.gas_capacity_kg = gas_capacity_kg
            self.data.gas_capacity_kg = gas_capacity_kg
        if usage_mode is not None:
            self.usage_mode = usage_mode
        if low_level_threshold is not None:
            self.low_level_threshold = low_level_threshold
        if weight_unit is not None:
            self.weight_unit = weight_unit
        if enable_history_polling is not None:
            self.enable_history_polling = enable_history_polling
        if history_poll_interval is not None:
            self.history_poll_interval = history_poll_interval
        if m3_per_kg is not None:
            self.m3_per_kg = m3_per_kg

    @callback
    def async_request_refresh(self) -> None:
        self._last_polled_gas_level = None
        self.last_history_update = None
        if self.enable_history_polling:
            self._debounced_poll.async_schedule_call()

    @property
    def use_pounds(self) -> bool:
        return self.weight_unit == UNIT_LB

    def get_display_weight(self, kg_value: Optional[float]) -> Optional[float]:
        if kg_value is None:
            return None
        if self.use_pounds:
            return round(kg_to_lb(kg_value), 2)
        return round(kg_value, 2)

    def _regression_slope_kg_per_s(
        self,
        timestamps: list[datetime],
        kg_values: list[float],
        label: str,
    ) -> Optional[float]:
        """Least-squares slope of remaining mass over the window, kg/s."""
        n = len(timestamps)
        if n < 2:
            _LOGGER.debug(
                "[%s] Consumption slope [%s]: not enough data (%d points, need 2+)",
                self.address,
                label,
                n,
            )
            return None

        base_t = timestamps[0]
        xs = [(t - base_t).total_seconds() for t in timestamps]
        ys = kg_values

        sum_x = sum(xs)
        sum_y = sum(ys)
        sum_xy = sum(x * y for x, y in zip(xs, ys))
        sum_xx = sum(x * x for x in xs)

        denom = n * sum_xx - sum_x * sum_x
        if denom <= 0:
            _LOGGER.debug(
                "[%s] Consumption slope [%s]: degenerate window (denom=%.2f, n=%d)",
                self.address,
                label,
                denom,
                n,
            )
            return None

        return (n * sum_xy - sum_x * sum_y) / denom

    def _consumption_window(self) -> tuple[list[datetime], list[float], str]:
        """Timestamps and remaining-mass values the consumption math runs on.

        Active history wins whenever polling is enabled — falling back to the
        passive window there would mix two sources of differing resolution.
        """
        if self.enable_history_polling:
            if len(self.history) >= 2:
                recent = self.history[-min(10, len(self.history)):]
                return (
                    [r.timestamp for r in recent],
                    [r.remaining_gas_kg for r in recent],
                    "active",
                )
            return [], [], "active"

        if len(self._passive_history) >= 2:
            return (
                [datetime.fromisoformat(p["t"]) for p in self._passive_history],
                [
                    p["pct"] / 100.0 * self.gas_capacity_kg
                    for p in self._passive_history
                ],
                "passive",
            )
        return [], [], "passive"

    def _regression_empty_estimate(
        self,
        timestamps: list[datetime],
        kg_values: list[float],
        label: str,
    ) -> Optional[datetime]:
        slope = self._regression_slope_kg_per_s(timestamps, kg_values, label)
        if slope is None:
            return None
        if slope >= 0:
            _LOGGER.debug(
                "[%s] Estimated empty [%s]: slope >= 0, not consuming "
                "(slope=%.6g kg/s)",
                self.address,
                label,
                slope,
            )
            return None

        last_mass = kg_values[-1]
        if last_mass <= 0:
            _LOGGER.debug(
                "[%s] Estimated empty [%s]: last recorded mass <= 0 (%s)",
                self.address,
                label,
                last_mass,
            )
            return None

        seconds_until_empty = -last_mass / slope
        estimated = timestamps[-1] + timedelta(seconds=seconds_until_empty)
        _LOGGER.debug(
            "[%s] Estimated empty [%s]: n=%d, slope=%.6g kg/s, last_mass=%.3f kg "
            "@ %s → %s",
            self.address,
            label,
            len(timestamps),
            slope,
            last_mass,
            timestamps[-1],
            estimated,
        )
        return estimated

    @property
    def estimated_empty_date(self) -> Optional[datetime]:
        timestamps, kg_values, label = self._consumption_window()
        if not timestamps:
            _LOGGER.debug(
                "[%s] Estimated empty: no data available "
                "(active=%d records, passive=%d points)",
                self.address,
                len(self.history),
                len(self._passive_history),
            )
            return None
        return self._regression_empty_estimate(timestamps, kg_values, label)

    @property
    def gas_consumed_m3(self) -> Optional[float]:
        return self._consumed_m3

    @property
    def gas_flow_rate_m3_per_hour(self) -> Optional[float]:
        timestamps, kg_values, label = self._consumption_window()
        if not timestamps:
            return None
        slope = self._regression_slope_kg_per_s(timestamps, kg_values, label)
        if slope is None:
            return None
        if slope >= 0:
            return 0.0
        return round(-slope * 3600.0 * self.m3_per_kg, 4)

    def _update_consumption(self) -> None:
        """Recompute gas consumed from the current cylinder.

        Published as total_increasing, so a refill has to drop the value by
        more than 10% for HA to record a meter reset; within that band HA
        instead warns about a non-increasing total. Level resolution is one
        percent, so an upward blip would land in exactly that band — hold the
        previous value rather than emit a dip. The cost is that a top-off
        smaller than 10% of the consumed total is not counted until
        consumption passes the earlier high-water mark.
        """
        remaining = self.data.gas_remaining_kg
        if remaining is None or not self.gas_capacity_kg:
            return

        consumed = max(0.0, self.gas_capacity_kg - remaining) * self.m3_per_kg
        previous = self._consumed_m3
        if previous is not None and previous * 0.9 <= consumed < previous:
            _LOGGER.debug(
                "[%s] Gas consumed: holding %.4f m3, dip to %.4f within "
                "HA's reset tolerance",
                self.address,
                previous,
                consumed,
            )
            return

        self._consumed_m3 = round(consumed, 4)


def process_service_info(
    service_info: BluetoothServiceInfoBleak,
) -> Optional[Senso4sDeviceData]:
    """Parse a service_info into Senso4sDeviceData (used by config flow)."""
    for mfr_id, mfr_data in service_info.manufacturer_data.items():
        parsed = parse_manufacturer_data(
            mfr_id, bytes(mfr_data), service_info.name, service_info.address
        )
        if parsed is not None:
            return parsed
    return None
