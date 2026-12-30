"""Runtime device wrapper for Airbnk BLE."""

from __future__ import annotations

import asyncio
import logging
import time
from asyncio import Lock
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import MONOTONIC_TIME
from homeassistant.const import CONF_NAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from pyairbnk import AirbnkBleClient

from .airbnk import (
    AdvertisementData,
    AirbnkProtocolError,
    BootstrapData,
    StatusResponseData,
    calculate_battery_percentage,
    extract_manufacturer_payload,
    normalize_battery_profile,
    parse_advertisement_data,
    validate_entry_options,
)
from .const import (
    CONF_BATTERY_PROFILE,
    CONF_COMMAND_TIMEOUT,
    CONF_CONNECTIVITY_PROBE_INTERVAL,
    CONF_EXPOSE_COVER,
    CONF_LOCK_ICON,
    CONF_LOCK_SN,
    CONF_MAC_ADDRESS,
    CONF_REQUEST_ACTIVE_SCANS,
    CONF_RETRY_COUNT,
    CONF_REVERSE_COMMANDS,
    CONF_SUPPORTS_REMOTE_LOCK,
    CONF_SUPPORTS_REMOTE_UNLOCK,
    CONF_UNAVAILABLE_AFTER,
    CONF_USE_ADVERTISEMENT_STATE_ALIASES,
    DOMAIN,
    LOCK_STATE_JAMMED,
    LOCK_STATE_LOCKED,
    LOCK_STATE_UNLOCKED,
    OPERATION_LOCK,
    OPERATION_UNLOCK,
)

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData as BleakAdvertisementData
    from homeassistant.components.bluetooth import (
        BluetoothChange,
        BluetoothServiceInfoBleak,
    )
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

AGE_UPDATE_INTERVAL_SECONDS = 15
SLOW_COMMAND_LOG_SECONDS = 5.0
CONNECTIVITY_PROBE_TIMEOUT_SECONDS = 10.0
COMMAND_RETRY_DELAY_SECONDS = 0.5
# How long after a command reply a repeat of the advert the command was
# signed against is still treated as a delayed copy from before the command.
SUPERSEDED_REPEAT_WINDOW_SECONDS = 30.0
# Lock event counters are unsigned 32-bit values.
LOCK_EVENTS_MODULUS = 1 << 32
# Readings this far above full voltage are not real measurements.
MAX_PLAUSIBLE_VOLTAGE_FACTOR = 1.25
# Raw voltage values (in 10 mV units) that locks have been seen sending
# while restarting, before they measure the battery: 0.00 V.
PLACEHOLDER_CENTIVOLTS = frozenset({0})
# Full voltage of the highest battery pack seen in these locks: three fresh
# CR123A cells (about 3.3 V each) in some M532 locks. The plausibility
# ceiling never drops below this, so a battery profile that does not match
# the installed pack cannot discard every real reading.
MIN_PLAUSIBLE_FULL_VOLTAGE = 9.9


@dataclass(slots=True)
class AirbnkLockState:
    """Current runtime state for the lock."""

    available: bool = False
    reachable: bool = False
    lock_state: int | None = None
    voltage: float | None = None
    battery_percent: float | None = None
    rssi: int | None = None
    lock_events: int | None = None
    is_low_battery: bool | None = None
    last_error: str = "ok"
    last_source: str | None = None
    firmware_version: str | None = None
    board_model: int | None = None
    opens_clockwise: bool | None = None
    advert_state_flags: int | None = None
    advert_state_bits: int | None = None
    advert_state_label: str | None = None
    advert_battery_flags: int | None = None
    status_state_byte: int | None = None
    status_state_nibble: int | None = None
    status_state_label: str | None = None
    status_trailing_byte: int | None = None
    command_in_progress: str | None = None
    last_requested_operation: int | None = None
    last_wire_operation: int | None = None
    restored: bool = False
    last_advert_monotonic: float | None = None
    last_contact_monotonic: float | None = None
    last_status_monotonic: float | None = None
    last_probe_monotonic: float | None = None
    last_probe_successful: bool | None = None
    last_advert_payload_hex: str | None = None
    last_status_payload_hex: str | None = None
    lock_events_regressions: int = 0
    last_lock_events_regression: tuple[int, int] | None = None
    held_advert_jammed: bool = False
    held_jam_lock_events: int | None = None


class AirbnkLockRuntime:
    """Manage BLE advertisement state and active lock commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        bootstrap: BootstrapData,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.bootstrap = bootstrap
        options = validate_entry_options(
            entry.options,
            lock_model=bootstrap.lock_model,
            legacy_data=entry.data,
        )
        self.address = str(entry.data[CONF_MAC_ADDRESS])
        self.lock_sn = str(entry.data[CONF_LOCK_SN])
        self.name = str(options[CONF_NAME])
        self.lock_icon = str(options[CONF_LOCK_ICON])
        self.reverse_commands = bool(options[CONF_REVERSE_COMMANDS])
        self.use_advertisement_state_aliases = bool(
            options[CONF_USE_ADVERTISEMENT_STATE_ALIASES]
        )
        self.supports_remote_lock = bool(options[CONF_SUPPORTS_REMOTE_LOCK])
        self.supports_remote_unlock = bool(options[CONF_SUPPORTS_REMOTE_UNLOCK])
        self.expose_cover = bool(options[CONF_EXPOSE_COVER])
        self.retry_count = int(options[CONF_RETRY_COUNT])
        self.command_timeout = int(options[CONF_COMMAND_TIMEOUT])
        self.request_active_scans = options[CONF_REQUEST_ACTIVE_SCANS]
        self.connectivity_probe_interval = int(
            options[CONF_CONNECTIVITY_PROBE_INTERVAL]
        )
        self.unavailable_after = int(options[CONF_UNAVAILABLE_AFTER])
        self.battery_profile = normalize_battery_profile(
            entry.data[CONF_BATTERY_PROFILE]
        )
        self.state = AirbnkLockState()

        self._callbacks: set[Callable[[], None]] = set()
        self._command_lock = Lock()
        self._operation: str | None = None
        self._status_observed_at: float | None = None
        # Payload of the advert a command was signed against, once a reply
        # moved past it. Identical repeats are dropped for a short window.
        # Maps each payload to the end of its window.
        self._superseded: dict[str, float] = {}
        # Time of the latest dropped repeat. It becomes the status cutoff on
        # reload, so the Bluetooth cache cannot replay it after its window.
        self._replay_cutoff: float | None = None
        # Advert payloads seen at the latest advert counter, such as a
        # restart's 0.00 V and measured adverts. A command signed at that
        # counter supersedes all of them.
        self._counter_payloads: set[str] = set()
        self._counter_payloads_events: int | None = None
        # The advert payload a command in flight was signed against, and
        # whether a different advert arrived while it was in flight.
        self._in_flight_payload_hex: str | None = None
        self._in_flight_lock_events: int | None = None
        # Adverts seen at the signed counter when the command was sent.
        self._in_flight_signed_payloads: frozenset[str] = frozenset()
        # Adverts at the signed counter seen during a command that were not
        # restart evidence: other copies of the state the command started from.
        self._in_flight_seen_payloads: set[str] = set()
        self._advert_changed_in_flight = False
        # Held counter of a restart hold HA restored before any advert.
        self._pending_restart_hold_events: int | None = None
        # Counter of the first advert since start, and whether a later advert
        # showed a different counter (the lock moved or restarted).
        self._first_advert_events: int | None = None
        self._counter_changed_since_start = False
        self._ble_client = AirbnkBleClient(self._ble_device_callback, name=self.name)
        self._last_known_ble_device: BLEDevice | None = None
        self._probe_task: asyncio.Task[None] | None = None
        self._unsub_ble_callback: CALLBACK_TYPE | None = None
        self._unsub_unavailable: CALLBACK_TYPE | None = None
        self._unsub_interval: CALLBACK_TYPE | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Build device registry info."""

        # Pass every field to the constructor: newer Home Assistant releases
        # build DeviceInfo as a dataclass that rejects item assignment.
        if self.state.firmware_version:
            return DeviceInfo(
                identifiers={(DOMAIN, self.lock_sn)},
                connections={(CONNECTION_BLUETOOTH, self.address)},
                name=self.name,
                manufacturer="Airbnk",
                model=self.bootstrap.lock_model,
                serial_number=self.lock_sn,
                sw_version=self.state.firmware_version,
            )
        return DeviceInfo(
            identifiers={(DOMAIN, self.lock_sn)},
            connections={(CONNECTION_BLUETOOTH, self.address)},
            name=self.name,
            manufacturer="Airbnk",
            model=self.bootstrap.lock_model,
            serial_number=self.lock_sn,
        )

    @property
    def is_locked(self) -> bool | None:
        """Return the normalized locked state."""

        if self.state.lock_state is None:
            return None
        if self.state.lock_state == LOCK_STATE_LOCKED:
            return True
        if self.state.lock_state == LOCK_STATE_UNLOCKED:
            return False
        return None

    @property
    def is_locking(self) -> bool:
        """Return whether a lock command is in progress."""

        return self._operation == "locking"

    @property
    def is_unlocking(self) -> bool:
        """Return whether an unlock command is in progress."""

        return self._operation == "unlocking"

    @property
    def is_jammed(self) -> bool:
        """Return whether the lock is jammed."""

        return self.state.lock_state == LOCK_STATE_JAMMED

    @property
    def has_advertisement(self) -> bool:
        """Return whether at least one advertisement has been seen."""

        return self.state.last_advert_monotonic is not None

    @property
    def last_advert_age_seconds(self) -> float | None:
        """Return the age of the last advertisement in seconds."""

        if self.state.last_advert_monotonic is None:
            return None
        return max(0.0, time.monotonic() - self.state.last_advert_monotonic)

    async def async_start(self) -> None:
        """Start runtime subscriptions."""

        # Registering the callback can synchronously replay older packets.
        # Restore the command timestamp first so the normal age check applies.
        saved = self.hass.data.get(DOMAIN, {}).pop(self.entry.entry_id, None)
        if saved is not None and saved[0] == self.lock_sn:
            saved_state, saved_marker, saved_extra = saved[1], saved[2], saved[3]
            if saved_marker:
                self._superseded.update(saved_marker)
            self._replay_cutoff = saved_extra.get("replay_cutoff")
            counter_payloads = saved_extra.get("counter_payloads")
            if counter_payloads is not None:
                self._counter_payloads_events = counter_payloads[0]
                self._counter_payloads = set(counter_payloads[1])
            if saved_state is not None:
                self.state = saved_state
                # A bootstrap refresh may have changed the battery profile.
                if self.state.voltage is not None:
                    self.state.battery_percent = calculate_battery_percentage(
                        self.state.voltage, self.battery_profile
                    )
                self.state.available = not self._has_stale_contact()
                self.state.reachable = self.state.available

        self._unsub_ble_callback = bluetooth.async_register_callback(
            self.hass,
            self._async_handle_bluetooth_event,
            {"address": self.address},
            bluetooth.BluetoothScanningMode.ACTIVE
            if self.request_active_scans
            else bluetooth.BluetoothScanningMode.PASSIVE,
        )
        self._unsub_unavailable = bluetooth.async_track_unavailable(
            self.hass,
            self._async_handle_unavailable,
            self.address,
            connectable=True,
        )
        self._unsub_interval = async_track_time_interval(
            self.hass,
            self._async_handle_interval,
            timedelta(seconds=AGE_UPDATE_INTERVAL_SECONDS),
        )

        connectable_info = bluetooth.async_last_service_info(
            self.hass,
            self.address,
            connectable=True,
        )
        any_info = bluetooth.async_last_service_info(
            self.hass,
            self.address,
            connectable=False,
        )
        # Keep a connectable fallback for commands when another scanner supplies state.
        if (
            self._last_known_ble_device is None
            and connectable_info is not None
            and connectable_info.connectable
            and self._parse_matching_advertisement(connectable_info) is not None
        ):
            self._last_known_ble_device = connectable_info.device

        cached_observations = sorted(
            (info for info in (connectable_info, any_info) if info is not None),
            key=lambda info: info.time,
            reverse=True,
        )
        for service_info in cached_observations:
            # Registration may already have replayed an equally recent observation.
            last_advert = self.state.last_advert_monotonic
            if last_advert is not None and last_advert >= service_info.time:
                return
            self._async_handle_bluetooth_event(service_info, None)
            if self.state.last_advert_monotonic == service_info.time:
                return

        if self.state.last_contact_monotonic is not None:
            return

        _LOGGER.info(
            "No usable cached Airbnk advertisement for %s; keeping the lock "
            "in unknown state until the first advert arrives",
            self.address,
        )

    async def async_stop(self) -> None:
        """Remove subscriptions and let an active probe finish disconnecting."""

        # Retain the command state and advertised battery flag and metadata.
        # The timestamp check rejects older packets on reload.
        # Also retain a restart hold, so a cached jammed advert replayed on
        # reload is not reported as a jam, and the marker for repeats of a
        # superseded advert, so a cached or delayed repeat cannot undo a
        # command reply.
        # A confirmed jam is kept too, so a replayed restart advert does not
        # hide it. Advert details are kept unless a reply is the latest state.
        from_reply = self.state.last_source == "status_response"
        now = MONOTONIC_TIME()
        self._superseded = {
            payload: until
            for payload, until in self._superseded.items()
            if until >= now
        }
        replay_cutoff = self._replay_cutoff
        if replay_cutoff is not None and (
            self.state.last_advert_monotonic is not None
            and replay_cutoff <= self.state.last_advert_monotonic
        ):
            replay_cutoff = None
        status_cutoff = self.state.last_status_monotonic
        if replay_cutoff is not None and (
            status_cutoff is None or replay_cutoff > status_cutoff
        ):
            status_cutoff = replay_cutoff
        if (
            from_reply
            or self.state.held_advert_jammed
            or self._superseded
            or replay_cutoff is not None
            or (self.state.lock_state == LOCK_STATE_JAMMED and not self.state.restored)
        ):
            retained = AirbnkLockState(
                lock_state=self.state.lock_state,
                lock_events=self.state.lock_events,
                voltage=self.state.voltage,
                is_low_battery=self.state.is_low_battery,
                firmware_version=self.state.firmware_version,
                board_model=self.state.board_model,
                opens_clockwise=self.state.opens_clockwise,
                held_advert_jammed=self.state.held_advert_jammed,
                held_jam_lock_events=self.state.held_jam_lock_events,
                last_advert_monotonic=(
                    None if from_reply else self.state.last_advert_monotonic
                ),
                last_advert_payload_hex=(
                    None if from_reply else self.state.last_advert_payload_hex
                ),
                last_source=self.state.last_source,
                last_contact_monotonic=self.state.last_contact_monotonic,
                last_status_monotonic=status_cutoff,
                lock_events_regressions=self.state.lock_events_regressions,
                last_lock_events_regression=self.state.last_lock_events_regression,
            )
            self.hass.data.setdefault(DOMAIN, {})[self.entry.entry_id] = (
                self.lock_sn,
                retained,
                dict(self._superseded),
                {
                    "replay_cutoff": replay_cutoff,
                    # Adverts seen at the counter, so the next command is
                    # protected against their delayed copies.
                    "counter_payloads": (
                        (self._counter_payloads_events, set(self._counter_payloads))
                        if self._counter_payloads_events is not None
                        else None
                    ),
                },
            )
        if self._unsub_ble_callback is not None:
            self._unsub_ble_callback()
            self._unsub_ble_callback = None
        if self._unsub_unavailable is not None:
            self._unsub_unavailable()
            self._unsub_unavailable = None
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        if self._probe_task is not None:
            # The HA-owned task retains the link until the backend disconnects,
            # even if entry teardown times out or is itself cancelled.
            await asyncio.wait(
                {self._probe_task}, timeout=CONNECTIVITY_PROBE_TIMEOUT_SECONDS
            )

    @callback
    def register_callback(self, callback_func: Callable[[], None]) -> CALLBACK_TYPE:
        """Register a state callback."""

        self._callbacks.add(callback_func)

        @callback
        def _remove_callback() -> None:
            self._callbacks.discard(callback_func)

        return _remove_callback

    async def async_lock(self) -> None:
        """Lock the Airbnk device."""

        await self._async_execute_operation(OPERATION_LOCK)

    async def async_unlock(self) -> None:
        """Unlock the Airbnk device."""

        await self._async_execute_operation(OPERATION_UNLOCK)

    async def async_open(self) -> None:
        """Release the latch without relying on the current lock state."""

        await self._async_execute_operation(OPERATION_UNLOCK)

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange | None,
    ) -> None:
        """Handle an incoming Bluetooth advertisement."""

        advertisement = self._parse_matching_advertisement(service_info)
        if advertisement is None:
            return

        parsed, manufacturer_payload = advertisement
        self._apply_advertisement(
            parsed,
            service_info,
            payload_hex=manufacturer_payload.hex().upper(),
        )

    def _parse_matching_advertisement(
        self, service_info: BluetoothServiceInfoBleak
    ) -> tuple[AdvertisementData, bytes] | None:
        """Parse the advertisement only if it matches the configured lock."""

        manufacturer_payload = self._extract_airbnk_payload(service_info.advertisement)
        if manufacturer_payload is None:
            return None

        try:
            parsed = parse_advertisement_data(
                manufacturer_payload,
                use_advertisement_state_aliases=self.use_advertisement_state_aliases,
                expected_lock_sn=self.lock_sn,
            )
        except AirbnkProtocolError as err:
            _LOGGER.debug(
                "Ignoring non-matching AirBnk advertisement for %s: %s",
                self.address,
                err,
            )
            return None

        return parsed, manufacturer_payload

    @callback
    def _async_handle_unavailable(
        self,
        _service_info: BluetoothServiceInfoBleak,
    ) -> None:
        """Mark the lock unavailable when HA Bluetooth stops seeing it."""

        if not self._has_stale_contact():
            return
        changed = False
        if self.state.available:
            self.state.available = False
            changed = True
        if self.connectivity_probe_interval > 0:
            self._async_schedule_connectivity_probe()
        elif self.state.reachable:
            self.state.reachable = False
            changed = True
        if changed:
            self._notify_callbacks()

    @callback
    def _async_handle_interval(self, _now) -> None:
        """Refresh age-based sensors and enforce availability timeout."""

        changed = False
        is_stale = self._has_stale_contact()
        if is_stale and self.state.available:
            self.state.available = False
            changed = True
        if is_stale:
            if self.connectivity_probe_interval > 0:
                self._async_schedule_connectivity_probe()
            elif self.state.reachable:
                self.state.reachable = False
                changed = True

        if self.has_advertisement or changed:
            self._notify_callbacks()

    async def _async_execute_operation(self, requested_operation: int) -> None:
        """Serialize an active command to the lock."""

        await self._async_wait_for_connectivity_probe()
        if self._command_lock.locked():
            raise HomeAssistantError("An Airbnk lock command is already in progress")
        if self.state.lock_events is None:
            raise HomeAssistantError(
                "No Airbnk advertisement has been seen yet from "
                f"{self.address}; lock counter is unknown"
            )

        unsupported_error = self._unsupported_operation_error(requested_operation)
        if unsupported_error is not None:
            self.state.last_requested_operation = requested_operation
            self.state.last_wire_operation = None
            self.state.last_error = unsupported_error
            _LOGGER.warning(
                "Rejected remote %s command for %s because this Airbnk "
                "profile is configured without that capability",
                self._operation_name(requested_operation),
                self.address,
            )
            self._notify_callbacks()
            raise HomeAssistantError(self.state.last_error)

        wire_operation = self._wire_operation_for(requested_operation)

        async with self._command_lock:
            self._operation = (
                "locking" if requested_operation == OPERATION_LOCK else "unlocking"
            )
            self.state.command_in_progress = self._operation
            self.state.last_error = "ok"
            self.state.last_requested_operation = requested_operation
            self.state.last_wire_operation = wire_operation
            self._notify_callbacks()

            try:
                last_error = "Unknown AirBnk command failure"
                total_attempts = self.retry_count + 1
                operation_name = self._operation_name(requested_operation)
                for attempt in range(total_attempts):
                    _LOGGER.debug(
                        "Starting AirBnk %s command attempt %s/%s for %s",
                        operation_name,
                        attempt + 1,
                        total_attempts,
                        self.address,
                    )
                    try:
                        await self._async_send_operation_once(
                            requested_operation, wire_operation
                        )
                    except Exception as err:  # noqa: BLE001
                        last_error = str(err)
                        self.state.last_error = last_error
                        self._notify_callbacks()
                        if attempt < self.retry_count:
                            _LOGGER.warning(
                                "Airbnk %s command attempt %s/%s failed for %s: "
                                "%s; retrying in %.1fs",
                                operation_name,
                                attempt + 1,
                                total_attempts,
                                self.address,
                                err,
                                COMMAND_RETRY_DELAY_SECONDS,
                            )
                            await asyncio.sleep(COMMAND_RETRY_DELAY_SECONDS)
                            continue
                    else:
                        self.state.last_error = "ok"
                        return

                _LOGGER.error(
                    "AirBnk %s command failed after %s/%s attempts for %s: %s",
                    operation_name,
                    total_attempts,
                    total_attempts,
                    self.address,
                    last_error,
                )
                raise HomeAssistantError(last_error)
            finally:
                self._operation = None
                self.state.command_in_progress = None
                self._notify_callbacks()

    async def _async_send_operation_once(
        self,
        requested_operation: int,
        wire_operation: int,
    ) -> None:
        """Connect to the lock and send one command attempt."""

        operation_started = time.monotonic()
        self._status_observed_at = None
        ble_device = self._current_connectable_ble_device()
        if ble_device is not None:
            self._last_known_ble_device = ble_device
        sent_lock_events = self.state.lock_events or 0
        # The command is signed against the latest advert only if that advert
        # is at the counter being sent; after a reply moved it, it is not.
        signed_payload_hex = (
            self.state.last_advert_payload_hex
            if self._counter_payloads_events == sent_lock_events
            else None
        )
        self._in_flight_payload_hex = signed_payload_hex
        self._in_flight_lock_events = sent_lock_events
        self._in_flight_signed_payloads = (
            frozenset(self._counter_payloads)
            if self._counter_payloads_events == sent_lock_events
            else frozenset()
        )
        self._in_flight_seen_payloads = set()
        self._advert_changed_in_flight = False
        try:
            try:
                result = await self._ble_client.async_send_operation(
                    operation=wire_operation,
                    current_lock_events=sent_lock_events,
                    bootstrap=self.bootstrap,
                    command_timeout=float(self.command_timeout),
                    status_update_callback=lambda parsed, payload_hex: (
                        self._remember_status_debug(parsed, payload_hex=payload_hex)
                    ),
                )
            except Exception as err:
                raise HomeAssistantError(str(err)) from err
            self._apply_status_response(
                result.status,
                observed_at=self._status_observed_at,
                sent_lock_events=sent_lock_events,
                signed_payload_hex=signed_payload_hex,
            )
        finally:
            self._in_flight_payload_hex = None
            self._in_flight_lock_events = None
            self._in_flight_signed_payloads = frozenset()
            self._in_flight_seen_payloads = set()

        total_elapsed = time.monotonic() - operation_started
        self._log_command_timing(
            requested_operation=requested_operation,
            wire_operation=wire_operation,
            total_elapsed=total_elapsed,
        )

    def _apply_advertisement(
        self,
        parsed: AdvertisementData,
        service_info: BluetoothServiceInfoBleak,
        *,
        payload_hex: str,
    ) -> None:
        """Apply a parsed advertisement to the runtime state."""

        # Both startup and callback registration can replay cached packets.
        observed_at = service_info.time
        last_contact = self.state.last_contact_monotonic
        if last_contact is not None and observed_at < last_contact:
            return
        # Bluetooth timestamps can be coarse, so an advert stamped in the
        # same tick as a command reply may predate it; the reply wins.
        last_status = self.state.last_status_monotonic
        if last_status is not None and observed_at <= last_status:
            return

        # A repeat of the advert a command reply already moved past, shortly
        # after the reply, still shows the lock from before the command, even
        # after other adverts (a delayed copy from another receiver).
        superseded_until = self._superseded.get(payload_hex)
        if superseded_until is not None and observed_at <= superseded_until:
            if self._replay_cutoff is None or observed_at > self._replay_cutoff:
                self._replay_cutoff = observed_at
            return
        # Only restart evidence (0.00 V or a counter behind the signed one)
        # while a command is in flight means a later identical advert is not
        # a repeat. A copy of an advert already seen is not new evidence, and
        # an advert past the signed counter is the command's own result.
        seen_at_counter = (
            parsed.lock_events == self._counter_payloads_events
            and payload_hex in self._counter_payloads
        )
        if (
            self._in_flight_lock_events is not None
            and payload_hex != self._in_flight_payload_hex
            and not seen_at_counter
            and payload_hex not in self._in_flight_signed_payloads
            and (
                round(parsed.voltage * 100) in PLACEHOLDER_CENTIVOLTS
                or self._counter_behind(parsed.lock_events, self._in_flight_lock_events)
            )
        ):
            self._advert_changed_in_flight = True
        elif (
            self._in_flight_lock_events is not None
            and parsed.lock_events == self._in_flight_lock_events
            and round(parsed.voltage * 100) not in PLACEHOLDER_CENTIVOLTS
        ):
            self._in_flight_seen_payloads.add(payload_hex)
        if parsed.lock_events != self._counter_payloads_events:
            self._counter_payloads = set()
            self._counter_payloads_events = parsed.lock_events
        self._counter_payloads.add(payload_hex)

        previous_state = self.state.lock_state
        previous_events = self.state.lock_events
        previous_flags = self.state.advert_state_flags
        previous_available = self.state.available
        counter_regressed = self._note_lock_events(
            parsed.lock_events, source="advertisement"
        )
        if self._first_advert_events is None:
            self._first_advert_events = parsed.lock_events
        elif parsed.lock_events != self._first_advert_events:
            self._counter_changed_since_start = True
        battery_measured = self._is_plausible_voltage(parsed.voltage)
        self.state.last_advert_monotonic = observed_at
        self.state.last_contact_monotonic = observed_at
        self.state.available = not self._has_stale_contact()
        if self.state.available:
            self.state.reachable = True
        # A lock that has just restarted advertises "jammed" (position
        # unknown) until it next moves the bolt. A restart shows as a jammed
        # advert with a placeholder battery reading or with a counter that
        # went back. Report the position as unknown rather than jammed until
        # a later lock event still reports jammed, a command reply, or a
        # different state. Measured battery readings after the restart do
        # not end this, because the lock still does not know its position. A
        # confirmed jam stays; a jam restored from before a Home Assistant
        # restart is not treated as confirmed. A restarting lock can also
        # step its counter back while held; that is not a later lock event,
        # so the hold follows the lower counter.
        previous_jam_confirmed = (
            previous_state == LOCK_STATE_JAMMED and not self.state.restored
        )
        held_events = self.state.held_jam_lock_events
        continues_hold = (
            self.state.held_advert_jammed
            and held_events is not None
            and (
                parsed.lock_events == held_events
                or self._counter_behind(parsed.lock_events, held_events)
            )
        )
        # Restart evidence starts a hold only when none is active, so a later
        # lock event that still reports jammed ends the hold. A confirmed jam
        # survives a placeholder reading, but a counter that went back means
        # the lock restarted and no longer knows its position.
        # Only the 0.00 V restart sentinel counts as evidence; other
        # implausible readings are discarded but do not hide a jam.
        restart_reading = round(parsed.voltage * 100) in PLACEHOLDER_CENTIVOLTS
        if restart_reading or counter_regressed:
            # After a restart, an advert matching one from before a command
            # is new again.
            self._superseded.clear()
        # A hold HA saved before it restarted resumes only at the same or a
        # lower counter, so a jam after a later lock event is reported.
        # A saved hold the lock has since moved past ends like a live one, so
        # restart evidence then does not start a new hold either.
        pending_events = self._pending_restart_hold_events
        # Without the adverts in between, a lower counter proves nothing, so
        # only the same counter resumes the hold.
        restores_hold = (
            pending_events is not None and parsed.lock_events == pending_events
        )
        hold_ended = (
            pending_events is not None
            and not restores_hold
            and not self._counter_behind(parsed.lock_events, pending_events)
        )
        starts_hold = (
            not self.state.held_advert_jammed
            and not hold_ended
            and (
                counter_regressed
                or restores_hold
                or (restart_reading and not previous_jam_confirmed)
            )
        )
        self._pending_restart_hold_events = None
        hold_jammed = parsed.lock_state == LOCK_STATE_JAMMED and (
            continues_hold or starts_hold
        )
        if hold_jammed:
            self.state.held_jam_lock_events = parsed.lock_events
            if not self.state.held_advert_jammed:
                _LOGGER.warning(
                    "Airbnk lock %s reports jammed right after it appears to "
                    "have restarted (raw=0x%02X events=%s voltage=%.2f), so "
                    "its position is unknown",
                    self.address,
                    parsed.state_flags,
                    parsed.lock_events,
                    parsed.voltage,
                )
            self.state.lock_state = None
        else:
            self.state.lock_state = parsed.lock_state
            self.state.held_jam_lock_events = None
        self.state.held_advert_jammed = hold_jammed
        if battery_measured:
            self.state.voltage = parsed.voltage
            self.state.battery_percent = calculate_battery_percentage(
                parsed.voltage,
                self.battery_profile,
            )
        self.state.is_low_battery = parsed.is_low_battery
        self.state.rssi = service_info.rssi
        # The counter signs every command, so it must follow the lock even
        # when the lock restarts with an older saved value.
        self.state.lock_events = parsed.lock_events
        self.state.last_source = getattr(service_info, "source", None)
        self.state.firmware_version = parsed.firmware_version
        self.state.board_model = parsed.board_model
        self.state.opens_clockwise = parsed.opens_clockwise
        self.state.advert_state_flags = parsed.state_flags
        self.state.advert_state_bits = parsed.raw_state_bits
        self.state.advert_state_label = parsed.raw_state_label
        self.state.advert_battery_flags = parsed.battery_flags
        self.state.last_advert_payload_hex = payload_hex
        self.state.restored = False
        if getattr(service_info, "connectable", False):
            self._last_known_ble_device = service_info.device
        if (
            previous_available != self.state.available
            or previous_state != self.state.lock_state
            or previous_events != parsed.lock_events
            or previous_flags != parsed.state_flags
        ):
            _LOGGER.info(
                (
                    "Airbnk advert for %s: normalized=%s raw=0x%02X bits=0x%X "
                    "meaning=%s "
                    "events=%s voltage=%.2f rssi=%s source=%s"
                ),
                self.address,
                self._lock_state_label(parsed.lock_state),
                parsed.state_flags,
                parsed.raw_state_bits,
                parsed.raw_state_label,
                parsed.lock_events,
                parsed.voltage,
                service_info.rssi,
                getattr(service_info, "source", None),
            )
        self._notify_callbacks()

    def _apply_status_response(
        self,
        parsed: StatusResponseData,
        *,
        observed_at: float | None = None,
        sent_lock_events: int | None = None,
        signed_payload_hex: str | None = None,
    ) -> None:
        """Apply an active command response to the runtime state.

        ``sent_lock_events`` is the counter the command was signed with and
        ``signed_payload_hex`` the advert payload it was signed against.
        """

        previous_state = self.state.lock_state
        # Use the Bluetooth stack's clock so the timestamp guard compares
        # like with like against advertisement times. pyairbnk returns the
        # reply only after disconnecting, so order it by when it was read.
        if observed_at is None:
            observed_at = MONOTONIC_TIME()
        # An advert received after the reply was read is newer; keep its
        # state and counter instead of rolling them back to the reply's.
        # A late advert whose counter is behind the reply's but not behind
        # the counter the command was signed with still carries the lock's
        # state from before this command, so the reply wins. A counter below
        # the signed one is a restart after the reply, so that advert wins.
        # When the reply's counter differs from the signed one (for example
        # it went back after a restart), an advert still carrying the signed
        # counter is a repeat from before this command, so the reply wins.
        # A held restart advert (a jammed advert after the lock restarted)
        # is not from before the command, whatever its counter, unless it is
        # an exact repeat of the advert the command was signed against.
        advert_events = self.state.lock_events or 0
        reply_moved = (
            sent_lock_events is not None and parsed.lock_events != sent_lock_events
        )
        # A restart while the command was in flight shows as a different
        # advert first, so a later identical advert is not a repeat.
        signed_advert_repeat = (
            reply_moved
            and not self._advert_changed_in_flight
            and self.state.last_advert_payload_hex is not None
            and (
                self.state.last_advert_payload_hex == signed_payload_hex
                or self.state.last_advert_payload_hex in self._in_flight_signed_payloads
                or self.state.last_advert_payload_hex in self._in_flight_seen_payloads
            )
        )
        stale_advert = (
            signed_advert_repeat
            or not self.state.held_advert_jammed
            and (
                (
                    self._counter_behind(advert_events, parsed.lock_events)
                    and (
                        sent_lock_events is None
                        or not self._counter_behind(advert_events, sent_lock_events)
                    )
                )
                or (
                    sent_lock_events is not None
                    and advert_events == sent_lock_events
                    and parsed.lock_events != sent_lock_events
                )
            )
        )
        overridden_advert_at = (
            self.state.last_advert_monotonic
            if stale_advert
            and self.state.last_advert_monotonic is not None
            and self.state.last_advert_monotonic > observed_at
            else None
        )
        superseded = (
            self.state.last_advert_monotonic is not None
            and self.state.last_advert_monotonic > observed_at
            and not stale_advert
        )
        self.state.available = True
        self.state.reachable = True
        self._superseded = {
            payload: until
            for payload, until in self._superseded.items()
            if until >= observed_at
        }
        reply_regressed = False
        if not superseded:
            self._pending_restart_hold_events = None
            reply_regressed = self._note_lock_events(
                parsed.lock_events, source="status response"
            )
        if reply_regressed:
            # The lock restarted, so earlier adverts can be new again. This
            # command's own pre-command adverts are still marked below.
            self._superseded.clear()
        if reply_moved and not self._advert_changed_in_flight:
            # Also when a newer advert (the command's own result) already
            # superseded this reply: older copies are still from before it.
            until = observed_at + SUPERSEDED_REPEAT_WINDOW_SECONDS
            if signed_payload_hex is not None:
                self._superseded[signed_payload_hex] = until
            for payload in self._in_flight_signed_payloads | frozenset(
                self._in_flight_seen_payloads
            ):
                self._superseded[payload] = until
            if self._counter_payloads_events == sent_lock_events:
                for payload in self._counter_payloads:
                    self._superseded[payload] = until
        if not superseded:
            self.state.lock_state = parsed.lock_state
            self.state.held_advert_jammed = False
            self.state.held_jam_lock_events = None
            # The lock's own reply is the authoritative counter, including
            # after a restart that went back to an older saved value.
            self.state.lock_events = parsed.lock_events
        if not superseded and self._is_plausible_voltage(parsed.voltage):
            self.state.voltage = parsed.voltage
            self.state.battery_percent = calculate_battery_percentage(
                parsed.voltage,
                self.battery_profile,
            )
        self.state.status_state_byte = parsed.state_byte
        self.state.status_state_nibble = parsed.raw_state_nibble
        self.state.status_state_label = parsed.raw_state_label
        self.state.status_trailing_byte = parsed.trailing_byte
        if not superseded:
            self.state.last_source = "status_response"
            self.state.restored = False
            # Never move contact time back past a later advert, so older
            # cached adverts stay rejected.
            last_contact = self.state.last_contact_monotonic
            self.state.last_contact_monotonic = (
                observed_at if last_contact is None else max(last_contact, observed_at)
            )
        # When the reply overrode a later stale advert, keep that advert's
        # time as the cutoff so a reload cannot replay it from the cache.
        self.state.last_status_monotonic = (
            observed_at if overridden_advert_at is None else overridden_advert_at
        )
        _LOGGER.info(
            (
                "AirBnk status response for %s: normalized=%s previous=%s "
                "raw=0x%02X bits=0x%X meaning=%s tail=0x%02X events=%s voltage=%.2f"
            ),
            self.address,
            self._lock_state_label(parsed.lock_state),
            self._lock_state_label(previous_state),
            parsed.state_byte,
            parsed.raw_state_nibble,
            parsed.raw_state_label,
            parsed.trailing_byte,
            parsed.lock_events,
            parsed.voltage,
        )
        self._notify_callbacks()

    def _note_lock_events(self, lock_events: int, *, source: str) -> bool:
        """Record and return whether the lock counter went backwards.

        Counters wrap at 32 bits, so compare them with serial arithmetic.
        A backwards step means the lock restarted from an older saved value.
        """

        previous = self.state.lock_events
        if previous is None or not self._counter_behind(lock_events, previous):
            return False
        self.state.lock_events_regressions += 1
        self.state.last_lock_events_regression = (previous, lock_events)
        _LOGGER.warning(
            "Airbnk lock counter for %s went back from %s to %s (%s); "
            "the lock probably restarted, following its new counter",
            self.address,
            previous,
            lock_events,
            source,
        )
        return True

    @staticmethod
    def _counter_behind(lock_events: int, reference: int | None) -> bool:
        """Return whether a counter is behind a reference, allowing for wrap."""

        if reference is None:
            return False
        delta = (lock_events - reference) % LOCK_EVENTS_MODULUS
        return delta >= LOCK_EVENTS_MODULUS // 2

    def _is_plausible_voltage(self, voltage: float) -> bool:
        """Return whether a reported voltage looks like a real measurement."""

        full_voltage = max(
            MIN_PLAUSIBLE_FULL_VOLTAGE,
            *(point.voltage for point in self.battery_profile),
        )
        if (
            round(voltage * 100) not in PLACEHOLDER_CENTIVOLTS
            and 0 < voltage <= full_voltage * MAX_PLAUSIBLE_VOLTAGE_FACTOR
        ):
            return True
        _LOGGER.debug(
            "Ignoring placeholder battery reading %.2f V from %s",
            voltage,
            self.address,
        )
        return False

    @callback
    def restore_lock_state(self, lock_state: int) -> None:
        """Use the last known HA lock state as a fallback for device state."""

        if self.has_advertisement or self.state.last_source == "status_response":
            return
        self.state.lock_state = lock_state
        self.state.last_source = "restored_state"
        self.state.restored = True

    @property
    def restart_hold_lock_events(self) -> int | None:
        """Return the counter of an active or restored restart hold."""

        if self.state.held_advert_jammed:
            return self.state.held_jam_lock_events
        return self._pending_restart_hold_events

    @callback
    def restore_restart_hold(self, held_lock_events: int) -> None:
        """Keep a restart hold that HA saved before it restarted.

        It resumes only at the saved counter: a jam at another counter may
        follow lock events HA did not see, so it is not hidden. A jam reported
        after the lock moved since this runtime started is not hidden either.
        """

        if self.state.last_source == "status_response":
            return
        if not self.has_advertisement:
            self._pending_restart_hold_events = held_lock_events
            return
        current_events = self.state.lock_events
        # Only adjust a state this runtime saw from adverts since it started,
        # and only while the lock has not moved since then.
        if (
            current_events is None
            or self._first_advert_events is None
            or self._counter_changed_since_start
        ):
            return
        if (
            self.state.held_advert_jammed
            and current_events != held_lock_events
            and not self._counter_behind(current_events, held_lock_events)
        ):
            # The lock moved past the saved hold before this restart
            # evidence, so the jam is reported, as with a live hold.
            self.state.lock_state = LOCK_STATE_JAMMED
            self.state.held_advert_jammed = False
            self.state.held_jam_lock_events = None
            self._notify_callbacks()
            return
        if (
            self.state.lock_state == LOCK_STATE_JAMMED
            and not self.state.held_advert_jammed
            and current_events == held_lock_events
        ):
            self.state.lock_state = None
            self.state.held_advert_jammed = True
            self.state.held_jam_lock_events = self.state.lock_events
            self._notify_callbacks()

    def _extract_airbnk_payload(
        self,
        advertisement: BleakAdvertisementData,
    ) -> bytes | None:
        """Extract the AirBnk manufacturer payload from a BLE advertisement."""

        return extract_manufacturer_payload(advertisement.manufacturer_data)

    def _current_connectable_ble_device(self) -> BLEDevice | None:
        """Return the best currently connectable BLE device for this lock."""

        device = bluetooth.async_ble_device_from_address(
            self.hass,
            self.address,
            connectable=True,
        )
        return device if device is not None else self._last_known_ble_device

    def _ble_device_callback(self) -> BLEDevice | None:
        """Provide a BLE device to the retry connector."""

        return self._current_connectable_ble_device()

    def _wire_operation_for(self, requested_operation: int) -> int:
        """Map requested lock/unlock intents to the on-wire AirBnk opcode."""

        if not self.reverse_commands:
            return requested_operation
        if requested_operation == OPERATION_LOCK:
            return OPERATION_UNLOCK
        if requested_operation == OPERATION_UNLOCK:
            return OPERATION_LOCK
        return requested_operation

    def _unsupported_operation_error(self, requested_operation: int) -> str | None:
        """Return the user-facing error for a disabled operation, if any."""

        if requested_operation == OPERATION_LOCK and not self.supports_remote_lock:
            return (
                "The Lock command is turned off for this Airbnk BLE entry. Go to "
                "Settings > Devices & Services > Airbnk BLE > Configure and "
                "turn on 'Enable Lock command' if this device supports "
                "Bluetooth locking."
            )
        if requested_operation == OPERATION_UNLOCK and not self.supports_remote_unlock:
            return (
                "The Unlock/Open command is turned off for this Airbnk BLE "
                "entry. Go to Settings > Devices & Services > Airbnk BLE > "
                "Configure and "
                "turn on 'Enable Unlock/Open command' if this device supports "
                "Bluetooth unlocking or latch release."
            )
        return None

    def _log_command_timing(
        self,
        *,
        requested_operation: int,
        wire_operation: int,
        total_elapsed: float,
    ) -> None:
        """Log total elapsed time for successful AirBnk commands."""

        operation_name = self._operation_name(requested_operation)
        wire_name = self._operation_name(wire_operation)
        log = (
            _LOGGER.info if total_elapsed >= SLOW_COMMAND_LOG_SECONDS else _LOGGER.debug
        )
        log(
            (
                "AirBnk %s command for %s completed in %.2fs "
                "(wire=%s, source=%s, state=%s, status_bits=%s, rssi=%s)"
            ),
            operation_name,
            self.address,
            total_elapsed,
            wire_name,
            self.state.last_source,
            self._lock_state_label(self.state.lock_state),
            self._format_hex_nibble(self.state.status_state_nibble),
            self.state.rssi,
        )

    @staticmethod
    def _operation_name(operation: int) -> str:
        """Return a human-readable operation name."""

        if operation == OPERATION_LOCK:
            return "lock"
        if operation == OPERATION_UNLOCK:
            return "unlock"
        return str(operation)

    def _remember_status_debug(
        self, parsed: StatusResponseData, *, payload_hex: str
    ) -> None:
        """Persist raw FFF3 diagnostics even before the payload is final."""

        # pyairbnk calls this for every read; the last call is the reply it
        # returns, so this marks when that reply was read.
        self._status_observed_at = MONOTONIC_TIME()
        changed = (
            self.state.status_state_byte != parsed.state_byte
            or self.state.status_state_nibble != parsed.raw_state_nibble
            or self.state.status_state_label != parsed.raw_state_label
            or self.state.status_trailing_byte != parsed.trailing_byte
            or self.state.last_status_payload_hex != payload_hex
        )
        self.state.status_state_byte = parsed.state_byte
        self.state.status_state_nibble = parsed.raw_state_nibble
        self.state.status_state_label = parsed.raw_state_label
        self.state.status_trailing_byte = parsed.trailing_byte
        self.state.last_status_payload_hex = payload_hex
        if changed:
            self._notify_callbacks()

    def _has_stale_contact(self) -> bool:
        """Return whether the last BLE contact is older than the configured timeout."""

        if self.state.last_contact_monotonic is None:
            return True
        return (
            time.monotonic() - self.state.last_contact_monotonic
            > self.unavailable_after
        )

    @callback
    def _async_schedule_connectivity_probe(self) -> None:
        """Schedule a rare active reachability probe while BLE state is stale."""

        if self._probe_task is not None and not self._probe_task.done():
            return
        if self._command_lock.locked():
            return
        now = time.monotonic()
        if (
            self.state.last_probe_monotonic is not None
            and (now - self.state.last_probe_monotonic)
            < self.connectivity_probe_interval
        ):
            return
        if (
            self._current_connectable_ble_device() is None
            and self._last_known_ble_device is None
        ):
            return

        self._probe_task = self._create_background_task(
            self._async_probe_connectivity(),
            name=f"{DOMAIN}_{self.lock_sn}_connectivity_probe",
        )
        self._probe_task.add_done_callback(self._async_handle_probe_done)

    async def _async_probe_connectivity(self) -> None:
        """Attempt a lightweight connect/disconnect probe without touching state."""

        self.state.last_probe_monotonic = time.monotonic()

        try:
            async with self._command_lock:
                if not self._has_stale_contact():
                    return
                ble_device = self._current_connectable_ble_device()
                if ble_device is None:
                    raise HomeAssistantError(
                        "No connectable Bluetooth device is currently "
                        f"available for {self.address}"
                    )
                self._last_known_ble_device = ble_device
                probe_timeout = min(
                    float(self.command_timeout), CONNECTIVITY_PROBE_TIMEOUT_SECONDS
                )
                await self._ble_client.async_probe_connectivity(
                    command_timeout=probe_timeout
                )
                self.state.last_probe_successful = True
                if not self.state.reachable:
                    self.state.reachable = True
                    _LOGGER.info(
                        "Airbnk connectivity probe succeeded for %s after "
                        "a stale advert gap",
                        self.address,
                    )
                    self._notify_callbacks()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self.state.last_probe_successful = False
            if self._has_stale_contact() and self.state.reachable:
                self.state.reachable = False
                _LOGGER.warning(
                    "Airbnk connectivity probe failed for %s after a stale "
                    "advert gap: %s",
                    self.address,
                    err,
                )
                self._notify_callbacks()
            else:
                _LOGGER.debug(
                    "AirBnk connectivity probe failed for %s: %s", self.address, err
                )

    async def _async_wait_for_connectivity_probe(self) -> None:
        """Let a bounded probe finish disconnecting before running a command."""

        task = self._probe_task
        if task is None or task.done():
            return
        # Wait without cancelling a probe that may already be disconnecting.
        done, _ = await asyncio.wait({task}, timeout=self.command_timeout)
        if not done:
            raise HomeAssistantError("Bluetooth connectivity probe is still running")
        if task.cancelled():
            raise HomeAssistantError("Bluetooth connectivity probe was stopped")

    @callback
    def _async_handle_probe_done(self, task: asyncio.Task[None]) -> None:
        """Clear the probe task handle and surface unexpected errors."""

        if self._probe_task is task:
            self._probe_task = None
        if task.cancelled():
            return
        with suppress(Exception):
            task.result()

    def _create_background_task(self, coro, *, name: str) -> asyncio.Task[None]:
        """Create a background task via Home Assistant when available."""

        async_create_task = getattr(self.hass, "async_create_task", None)
        if callable(async_create_task):
            return async_create_task(coro, name=name)
        return asyncio.create_task(coro, name=name)

    @staticmethod
    def _lock_state_label(lock_state: int | None) -> str:
        """Render a human-readable normalized lock state."""

        if lock_state == LOCK_STATE_LOCKED:
            return "locked"
        if lock_state == LOCK_STATE_UNLOCKED:
            return "unlocked"
        if lock_state == LOCK_STATE_JAMMED:
            return "jammed"
        return "unknown"

    @staticmethod
    def _format_hex_nibble(value: int | None) -> str:
        """Render a raw nibble value for logs and diagnostics."""

        if value is None:
            return "unknown"
        return f"0x{value:X}"

    @callback
    def _notify_callbacks(self) -> None:
        """Dispatch a state update to all listeners."""

        for callback_func in tuple(self._callbacks):
            callback_func()
