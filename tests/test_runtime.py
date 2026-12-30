"""Runtime tests for Airbnk BLE."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    MONOTONIC_TIME,
    BluetoothChange,
    BluetoothScanningMode,
)
from homeassistant.components.lock import LockState
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import typing as ha_typing
from homeassistant.helpers.restore_state import RestoredExtraData

from custom_components.airbnk_ble import lock
from custom_components.airbnk_ble.airbnk import (
    BatteryBreakpoint,
    BootstrapData,
    build_entry_data,
    build_entry_options,
    parse_advertisement_data,
    parse_status_response,
)
from custom_components.airbnk_ble.const import (
    LOCK_STATE_LOCKED,
    LOCK_STATE_UNLOCKED,
    MANUFACTURER_ID_AIRBNK,
    OPERATION_LOCK,
    OPERATION_UNLOCK,
)
from custom_components.airbnk_ble.device import AirbnkLockRuntime
from custom_components.airbnk_ble.profiles import get_model_profile

from .common import build_advertisement_payload, build_status_payload
from .ha_helpers import MockConfigEntry


def _device_text(info, key):
    """Read a text DeviceInfo field from a TypedDict or the newer dataclass.

    The dataclass defaults unset fields to an undefined sentinel; any
    non-string value is reported as unset.
    """

    value = info.get(key) if isinstance(info, dict) else getattr(info, key, None)
    return value if isinstance(value, str) else None


async def test_runtime_applies_advertisement_and_status_updates(
    hass: HomeAssistant,
) -> None:
    """Runtime should apply parsed advert and status data to state."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=build_entry_options(name="Front Gate", lock_model="B100"),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)

    device_info = runtime.device_info
    if isinstance(device_info, dict):
        assert "sw_version" not in device_info
    else:
        undefined = (
            ha_typing.Undefined
            if hasattr(ha_typing, "Undefined")
            else ha_typing.UNDEFINED
        )
        assert device_info.sw_version is undefined
    advert = parse_advertisement_data(
        build_advertisement_payload(serial_fragment=bootstrap.lock_sn[:9]),
        expected_lock_sn=bootstrap.lock_sn,
    )
    runtime._apply_advertisement(  # noqa: SLF001
        advert,
        SimpleNamespace(
            rssi=-60,
            source="local",
            connectable=False,
            device=None,
            time=MONOTONIC_TIME(),
        ),
        payload_hex=build_advertisement_payload(serial_fragment=bootstrap.lock_sn[:9])
        .hex()
        .upper(),
    )

    assert _device_text(runtime.device_info, "sw_version") == "1.2.3"
    assert runtime.state.available is True
    assert runtime.state.lock_events == 1
    assert runtime.state.battery_percent is not None

    status = parse_status_response(build_status_payload())
    runtime._apply_status_response(status)  # noqa: SLF001

    assert runtime.state.lock_events == 1
    assert runtime.state.voltage == 3.0


async def test_existing_b100_uses_standard_decoding_for_every_state_byte(
    hass: HomeAssistant,
) -> None:
    """An upgrade must leave B100 decoding and command defaults unchanged."""
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile="b100",
        manufacturer_key=bytes(16),
        binding_key=bytes(16),
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=get_model_profile("B100").default_battery_profile,
        ),
        options={},
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    assert not runtime.use_advertisement_state_aliases
    assert not runtime.supports_remote_lock and not runtime.reverse_commands
    payload = bytearray(build_advertisement_payload())
    for flags in range(256):
        payload[-2] = flags
        info = SimpleNamespace(
            advertisement=SimpleNamespace(
                manufacturer_data={MANUFACTURER_ID_AIRBNK: bytes(payload)}
            ),
        )
        match = runtime._parse_matching_advertisement(info)
        assert match is not None
        bits = (flags >> 4) & 3
        expected = 1 - bits if flags & 0x80 and bits in (0, 1) else bits
        assert match[0].lock_state == expected
        assert match[0].raw_state_bits == bits


@pytest.mark.parametrize(
    "model,override,aliases",
    [
        ("M531", None, True),
        ("M531", False, False),
        ("M530", True, True),
        ("B100", None, False),
        ("M532", None, False),
        ("Z999", None, False),
        ("Z999", True, True),
    ],
)
async def test_fresh_advert_after_command_status(
    hass: HomeAssistant, model, override, aliases
):
    """The same flags on the same board must follow each entry's setting."""
    profile = get_model_profile(model)
    bootstrap = BootstrapData(
        lock_sn="TESTLOCK00000001",
        lock_model=model,
        profile=profile.key,
        manufacturer_key=bytes(16),
        binding_key=bytes(16),
    )
    options = {} if override is None else {"use_advertisement_state_aliases": override}
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Test",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=options,
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    for operation in (OPERATION_LOCK, OPERATION_UNLOCK):
        assert runtime._wire_operation_for(operation) == operation
    for step, (flags, expected) in enumerate(((0x42, 1), (0x52, 0), (0x62, 2))):
        status = parse_status_response(
            build_status_payload(raw_state_nibble=flags >> 4)
        )
        runtime._apply_status_response(status, observed_at=10.0 * step + 1)
        assert runtime.state.lock_state == expected
        payload = bytearray(
            build_advertisement_payload(
                serial_fragment=bootstrap.lock_sn[:9],
                board_model=21,
                firmware_version=(1, 2, 4),
            )
        )
        payload[-2] = flags
        info = SimpleNamespace(
            time=10.0 * step + 2,
            source="local",
            rssi=-60,
            connectable=False,
            advertisement=SimpleNamespace(
                manufacturer_data={MANUFACTURER_ID_AIRBNK: bytes(payload)}
            ),
        )
        runtime._async_handle_bluetooth_event(info, BluetoothChange.ADVERTISEMENT)
        assert runtime.state.advert_state_flags == flags
        assert runtime.state.lock_state == (
            expected if aliases or expected == 2 else 1 - expected
        )
        if aliases and expected != 2:
            assert runtime.state.advert_state_label == status.raw_state_label


async def test_runtime_ignores_advertisement_older_than_status_response(
    hass: HomeAssistant,
) -> None:
    """An older advertisement must leave the newer command result intact."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=build_entry_options(name="Front Gate", lock_model="B100"),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    status = parse_status_response(
        build_status_payload(lock_events=2, raw_state_nibble=0)
    )
    cached = SimpleNamespace(
        time=99.0,
        rssi=-60,
        advertisement=SimpleNamespace(
            manufacturer_data={MANUFACTURER_ID_AIRBNK: build_advertisement_payload()}
        ),
    )

    with (
        patch("custom_components.airbnk_ble.device.time") as clock,
        patch(
            "custom_components.airbnk_ble.device.MONOTONIC_TIME",
            return_value=100.0,
        ),
    ):
        clock.monotonic.return_value = 101.0
        runtime._apply_status_response(status)  # noqa: SLF001
        runtime._async_handle_bluetooth_event(cached, None)  # noqa: SLF001

    assert runtime.state.lock_state == status.lock_state
    assert runtime.state.lock_events == status.lock_events
    # The command stamp uses the Bluetooth clock that adverts carry.
    assert runtime.state.last_contact_monotonic == 100.0


def _m532_entry(**options) -> tuple[MockConfigEntry, BootstrapData]:
    profile = get_model_profile("M532")
    bootstrap = BootstrapData(
        lock_sn="M532LOCK00000001",
        lock_model="M532",
        profile=profile.key,
        manufacturer_key=bytes(16),
        binding_key=bytes(16),
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Door",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=build_entry_options(name="Front Door", lock_model="M532", **options),
    )
    return entry, bootstrap


def _m532_runtime(hass: HomeAssistant) -> AirbnkLockRuntime:
    entry, bootstrap = _m532_entry()
    return AirbnkLockRuntime(hass, entry, bootstrap)


def _m532_advert(
    *,
    lock_events: int,
    flags: int,
    voltage: float,
    battery_flags: int = 0x00,
    observed_at: float | None = None,
) -> SimpleNamespace:
    payload = bytearray(
        build_advertisement_payload(
            serial_fragment="M532LOCK0",
            board_model=21,
            firmware_version=(1, 1, 2),
            lock_events=lock_events,
            voltage=voltage,
            battery_flags=battery_flags,
        )
    )
    payload[-2] = flags
    return SimpleNamespace(
        time=MONOTONIC_TIME() if observed_at is None else observed_at,
        source="local",
        rssi=-60,
        connectable=False,
        advertisement=SimpleNamespace(
            manufacturer_data={MANUFACTURER_ID_AIRBNK: bytes(payload)}
        ),
    )


async def test_restart_adverts_do_not_report_jammed(hass: HomeAssistant) -> None:
    """Issue #47: a restarting lock's placeholder adverts must not jam HA."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9), None
    )
    assert runtime.state.lock_state == 0
    battery = runtime.state.battery_percent

    # The lock restarts from an older saved counter with a 0.00 V
    # placeholder, then reports its real voltage while still not knowing
    # its position.
    for voltage, expected_voltage in ((0.0, 5.9), (5.8, 5.8)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(lock_events=3204, flags=0x62, voltage=voltage), None
        )
        # The position is unknown while the lock restarts, not jammed and
        # not the last state seen before the restart.
        assert runtime.is_jammed is False
        assert runtime.state.lock_state is None
        assert runtime.state.held_advert_jammed is True
        assert runtime.state.voltage == pytest.approx(expected_voltage)
        assert runtime.state.available is True
        if voltage == 0.0:
            assert runtime.state.battery_percent == battery
    # Commands are signed with the counter, so it follows the lock.
    assert runtime.state.lock_events == 3204
    assert runtime.state.lock_events_regressions == 1
    assert runtime.state.last_lock_events_regression == (3208, 3204)

    # Later events continue from the restored counter and are accepted.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3205, flags=0x52, voltage=5.9), None
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3205
    assert runtime.state.held_advert_jammed is False


async def test_measured_jammed_advert_is_reported(hass: HomeAssistant) -> None:
    """A jam with a real battery reading and a newer counter is reported."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=10, flags=0x42, voltage=5.9), None
    )
    for events in (11, 11):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(lock_events=events, flags=0x62, voltage=5.8), None
        )
        assert runtime.is_jammed is True
    assert runtime.state.lock_events_regressions == 0


async def test_measured_jam_after_counter_regression_is_held(
    hass: HomeAssistant,
) -> None:
    """A jam with a counter that went back is a restart, even when measured.

    The 0.00 V advert at the start of a restart can be missed, so the
    counter regression alone shows the restart. A jam is reported once a
    later lock event still reports it.
    """

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9), None
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=5.8), None
    )
    assert runtime.is_jammed is False
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True
    assert runtime.state.lock_events_regressions == 1
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3205, flags=0x62, voltage=5.8), None
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_three_cell_restart_sequence_from_issue_47(
    hass: HomeAssistant,
) -> None:
    """Issue #47 follow-up: a 3x CR123A M532 restarting and then moving."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3219, flags=0x52, voltage=8.99), None
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.voltage == pytest.approx(8.99)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=0.0), None
    )
    assert runtime.state.lock_state is None
    assert runtime.state.voltage == pytest.approx(8.99)
    # The real voltage returns, but the position is still unknown.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28), None
    )
    assert runtime.is_jammed is False
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True
    assert runtime.state.voltage == pytest.approx(9.28)
    # The next lock and unlock are reported normally.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x52, voltage=9.28), None
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.held_advert_jammed is False
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3215, flags=0x42, voltage=9.28), None
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 3215


@pytest.mark.usefixtures("enable_bluetooth")
async def test_change_scan_requests_on_existing_lock(hass: HomeAssistant) -> None:
    """Reload the address subscription without changing commands or probes."""

    template, _ = _m532_entry()
    entry = MockConfigEntry(domain="airbnk_ble", data=template.data, options={})
    entry.add_to_hass(hass)
    subscribe = bluetooth.async_register_callback
    cancellations = []

    def track_subscription(*args, **kwargs):
        cancel = Mock(wraps=subscribe(*args, **kwargs))
        cancellations.append(cancel)
        return cancel

    with patch.object(
        bluetooth, "async_register_callback", side_effect=track_subscription
    ) as register:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert register.call_args.args[3] is BluetoothScanningMode.ACTIVE
        assert "request_active_scans" not in entry.options

        async def set_active_scans(enabled: bool) -> None:
            flow = hass.config_entries.options
            form = await flow.async_init(entry.entry_id)
            values = form["data_schema"]({"name": "Front Door"})
            assert values["request_active_scans"] is not enabled
            values["request_active_scans"] = enabled
            result = await flow.async_configure(form["flow_id"], values)
            assert result["type"] == "create_entry"
            await hass.async_block_till_done()
            assert entry.options["request_active_scans"] is enabled
            assert "request_active_scans" not in entry.data

        await set_active_scans(False)
        cancellations[0].assert_called_once_with()
        _, _, matcher, mode = register.call_args.args
        assert mode is BluetoothScanningMode.PASSIVE
        assert matcher == {"address": entry.data["mac_address"]}
        runtime = entry.runtime_data
        assert runtime.connectivity_probe_interval == 0
        advert = _m532_advert(lock_events=7, flags=0x42, voltage=9.0)
        device = BLEDevice(runtime.address, "M532", {})
        info = bluetooth.BluetoothServiceInfoBleak.from_device_and_advertisement_data(
            device,
            AdvertisementData(
                local_name=device.name,
                manufacturer_data=advert.advertisement.manufacturer_data,
                service_data={},
                service_uuids=[],
                tx_power=None,
                rssi=advert.rssi,
                platform_data=(),
            ),
            bluetooth.SOURCE_LOCAL,
            advert.time,
            connectable=True,
        )
        bluetooth.async_get_advertisement_callback(hass)(info)
        assert runtime.is_locked is False
        assert runtime.state.lock_events == 7
        with (
            patch(
                "homeassistant.components.bluetooth.async_ble_device_from_address",
                wraps=bluetooth.async_ble_device_from_address,
            ) as lookup,
            patch.object(runtime._ble_client, "async_send_operation") as send,
        ):
            for action, operation, events, position in (
                ("lock", OPERATION_LOCK, 7, 1),
                ("unlock", OPERATION_UNLOCK, 8, 0),
            ):
                send.return_value = SimpleNamespace(
                    status=parse_status_response(
                        build_status_payload(
                            lock_events=events + 1, raw_state_nibble=position
                        )
                    )
                )
                [entity_id] = hass.states.async_entity_ids("lock")
                await hass.services.async_call(
                    "lock", action, {"entity_id": entity_id}, blocking=True
                )
                lookup.assert_called_with(hass, runtime.address, connectable=True)
                assert send.call_args.kwargs["operation"] == operation
                assert send.call_args.kwargs["current_lock_events"] == events
                assert runtime.is_locked is bool(position)

        await set_active_scans(True)
        cancellations[1].assert_called_once_with()
        assert register.call_args.args[3] is BluetoothScanningMode.ACTIVE
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_lock_after_restart_timeout(hass: HomeAssistant) -> None:
    """Issue #47: a stale restart must still allow a manual lock action."""

    entry, _ = _m532_entry(reverse_commands=True, retry_count=0, expose_cover=True)
    entry.add_to_hass(hass)
    with (
        # Older Core versions start the Bluetooth stack via bluetooth_adapters.
        patch("homeassistant.components.bluetooth.async_setup", return_value=True),
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    runtime = entry.runtime_data
    [entity_id] = hass.states.async_entity_ids("lock")
    [cover_id] = hass.states.async_entity_ids("cover")
    reply = parse_status_response(
        build_status_payload(lock_events=262, voltage=8.95, raw_state_nibble=1)
    )
    with (
        patch.object(runtime, "_current_connectable_ble_device"),
        patch.object(
            runtime._ble_client,
            "async_send_operation",
            return_value=SimpleNamespace(status=reply),
        ) as send,
    ):
        for events, flags, voltage in (
            (265, 0x52, 8.95),
            (261, 0x62, 0.0),
            (261, 0x62, 8.95),
        ):
            runtime._async_handle_bluetooth_event(
                _m532_advert(lock_events=events, flags=flags, voltage=voltage), None
            )
        state = hass.states.get(entity_id)
        assert state.state == "unknown"
        assert state.attributes["advert_jam_unconfirmed"] is True
        assert "state_is_stale" not in state.attributes

        with patch("custom_components.airbnk_ble.device.time") as clock:
            clock.monotonic.return_value = (
                MONOTONIC_TIME() + runtime.unavailable_after + 1
            )
            runtime._async_handle_interval(None)
        assert not runtime.state.available
        assert not runtime.state.reachable
        for control in (entity_id, cover_id):
            state = hass.states.get(control)
            assert state.state == "unknown"
            assert state.attributes["advert_jam_unconfirmed"] is True
            assert state.attributes["state_is_stale"] is True
        send.assert_not_awaited()

        # Losing the BLE path must not manufacture a position or clear the hold.
        send.side_effect = BleakError("Connection failed")
        with pytest.raises(HomeAssistantError, match="Connection failed"):
            await hass.services.async_call(
                "lock", "lock", {"entity_id": entity_id}, blocking=True
            )
        send.assert_awaited_once()
        state = hass.states.get(entity_id)
        assert state.state == "unknown"
        assert state.attributes["advert_jam_unconfirmed"] is True
        assert state.attributes["state_is_stale"] is True

        send.reset_mock(side_effect=True)
        await hass.services.async_call(
            "lock", "lock", {"entity_id": entity_id}, blocking=True
        )
        send.assert_awaited_once()
        assert send.call_args.kwargs["current_lock_events"] == 261
        # The entry swaps commands, just as it did before the restart.
        assert send.call_args.kwargs["operation"] == OPERATION_UNLOCK
        state = hass.states.get(entity_id)
        assert state.state == "locked"
        assert hass.states.get(cover_id).state == "closed"
        assert "advert_jam_unconfirmed" not in state.attributes
        assert "state_is_stale" not in state.attributes


async def test_placeholder_advert_keeps_confirmed_jam(hass: HomeAssistant) -> None:
    """A confirmed jam is not downgraded to unknown by a placeholder advert."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=10, flags=0x62, voltage=5.8), None
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=11, flags=0x62, voltage=0.0), None
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_restart_replaces_confirmed_jam_with_unknown(
    hass: HomeAssistant,
) -> None:
    """A restart (counter back) after a confirmed jam makes the position unknown."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3219, flags=0x62, voltage=8.99), None
    )
    assert runtime.is_jammed is True
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=8.99), None
    )
    assert runtime.is_jammed is False
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True


async def test_out_of_range_voltage_does_not_hide_jam(
    hass: HomeAssistant,
) -> None:
    """Only the 0.00 V restart reading holds a jam; other bad volts do not."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=10, flags=0x42, voltage=9.0), None
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=11, flags=0x62, voltage=13.0), None
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False
    assert runtime.state.voltage == pytest.approx(9.0)


def _held_restart_runtime(hass: HomeAssistant) -> AirbnkLockRuntime:
    """Return an M532 runtime holding a restart at counter 3213."""

    runtime = _m532_runtime(hass)
    for voltage, observed_at in ((0.0, 40.0), (9.28, 41.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=3213, flags=0x62, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
    assert runtime.state.held_advert_jammed is True
    return runtime


async def test_reply_after_restart_beats_repeat_of_signed_advert(
    hass: HomeAssistant,
) -> None:
    """A held advert repeated during disconnect does not undo the command."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    reply = parse_status_response(
        build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
    )
    # The advert the command was signed against arrives again after the
    # reply was read.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=50.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        reply,
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3214
    assert runtime.state.held_advert_jammed is False
    # A later repeat of the same advert does not restart the hold either.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=60.0),
        None,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3214
    # The overridden advert at 50 is the cutoff; dropping the later repeat
    # does not move it, so a real advert in that tick is still applied.
    assert runtime.state.last_status_monotonic == 50.0
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3215, flags=0x42, voltage=9.28, observed_at=60.0),
        None,
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 3215
    # A delayed copy from another receiver, after that real advert, is still
    # a repeat from before the command.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=65.0),
        None,
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 3215
    assert runtime.state.held_advert_jammed is False


async def test_restart_after_reply_ends_signed_advert_marker(
    hass: HomeAssistant,
) -> None:
    """After a later restart, the signed advert is a real jam again."""

    runtime = _held_restart_runtime(hass)
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=runtime.state.last_advert_payload_hex,
    )
    for lock_events, voltage, observed_at in ((3212, 0.0, 50.0), (3213, 9.28, 51.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=lock_events,
                flags=0x62,
                voltage=voltage,
                observed_at=observed_at,
            ),
            None,
        )
    assert runtime.state.lock_events == 3213
    assert runtime.is_jammed is True


async def test_each_command_keeps_its_signed_advert_marker(
    hass: HomeAssistant,
) -> None:
    """A second command does not end the first command's repeat window."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x52, voltage=9.28, observed_at=40.0),
        None,
    )
    first_payload = runtime.state.last_advert_payload_hex
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=0)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=first_payload,
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x42, voltage=9.28, observed_at=50.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3215, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=55.0,
        sent_lock_events=3214,
        signed_payload_hex=runtime.state.last_advert_payload_hex,
    )
    # A delayed copy of the first command's advert arrives.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x52, voltage=9.28, observed_at=60.0),
        None,
    )
    assert runtime.state.lock_events == 3215
    assert runtime.state.last_source == "status_response"


async def test_reload_keeps_jam_confirmed_after_hold(hass: HomeAssistant) -> None:
    """A replayed restart advert after a reload does not hide a confirmed jam."""

    runtime = _held_restart_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x62, voltage=0.0, observed_at=50.0),
        None,
    )
    assert runtime.is_jammed is True
    await runtime.async_stop()
    reloaded = AirbnkLockRuntime(hass, runtime.entry, runtime.bootstrap)
    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        await reloaded.async_start()
    assert reloaded.is_jammed is True
    for voltage, observed_at in ((0.0, 50.0), (9.28, 51.0)):
        reloaded._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=3214, flags=0x62, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
        assert reloaded.is_jammed is True
    await reloaded.async_stop()


async def test_reload_keeps_signed_advert_marker(hass: HomeAssistant) -> None:
    """After a reload, a repeat of the signed advert still does not win."""

    runtime = _held_restart_runtime(hass)
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=runtime.state.last_advert_payload_hex,
    )
    with patch("custom_components.airbnk_ble.device.MONOTONIC_TIME", return_value=50.0):
        await runtime.async_stop()
    reloaded = AirbnkLockRuntime(hass, runtime.entry, runtime.bootstrap)
    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        await reloaded.async_start()
    reloaded._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=55.0),
        None,
    )
    assert reloaded.state.lock_state == 1
    assert reloaded.state.lock_events == 3214
    assert reloaded.state.held_advert_jammed is False
    await reloaded.async_stop()


async def test_second_command_is_not_signed_against_an_old_advert(
    hass: HomeAssistant,
) -> None:
    """Only a command signed against the latest state sets the marker."""

    runtime = _held_restart_runtime(hass)
    held_payload = runtime.state.last_advert_payload_hex
    replies = iter((3214, 3215))

    async def send_operation(**kwargs):
        reply = parse_status_response(
            build_status_payload(
                lock_events=next(replies), voltage=9.28, raw_state_nibble=1
            )
        )
        kwargs["status_update_callback"](reply, "AA")
        return SimpleNamespace(status=reply)

    runtime._ble_client = SimpleNamespace(  # noqa: SLF001
        async_send_operation=send_operation
    )
    with (
        patch(
            "custom_components.airbnk_ble.device.MONOTONIC_TIME",
            side_effect=[49.0, 100.0],
        ),
        patch.object(runtime, "_current_connectable_ble_device", return_value=None),
    ):
        for _ in range(2):
            await runtime._async_send_operation_once(  # noqa: SLF001
                OPERATION_LOCK, OPERATION_LOCK
            )
    assert runtime.state.lock_events == 3215
    assert runtime._in_flight_payload_hex is None  # noqa: SLF001
    # The second command was signed against the first reply, not the held
    # advert, so a restart back to that advert is applied.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=110.0),
        None,
    )
    assert runtime.state.last_advert_payload_hex == held_payload
    assert runtime.state.lock_events == 3213
    assert runtime.state.held_advert_jammed is True


async def test_signed_advert_repeat_window_expires(hass: HomeAssistant) -> None:
    """Long after the reply, an identical advert is a new restart."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    assert runtime.state.lock_events == 3214
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=120.0),
        None,
    )
    assert runtime.state.lock_events == 3213
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True


async def test_restart_during_command_is_not_a_signed_repeat(
    hass: HomeAssistant,
) -> None:
    """A restart while a command is in flight wins over its reply."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    runtime._in_flight_payload_hex = signed_payload  # noqa: SLF001
    runtime._in_flight_lock_events = 3213  # noqa: SLF001
    # The lock restarts during disconnect and goes back to 3212.
    for voltage, observed_at in ((0.0, 50.0), (9.28, 51.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=3212, flags=0x62, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    assert runtime.state.lock_events == 3212
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True


@pytest.mark.parametrize("in_flight", [False, True])
async def test_late_copy_of_restart_advert_does_not_undo_reply(
    hass: HomeAssistant, in_flight: bool
) -> None:
    """A delayed copy of the restart's 0.00 V advert is from before the command."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    reply = parse_status_response(
        build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
    )
    if in_flight:
        runtime._in_flight_payload_hex = signed_payload  # noqa: SLF001
        runtime._in_flight_lock_events = 3213  # noqa: SLF001
        # As the command path captures them when it sends.
        runtime._in_flight_signed_payloads = frozenset(  # noqa: SLF001
            runtime._counter_payloads  # noqa: SLF001
        )
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(lock_events=3213, flags=0x62, voltage=0.0, observed_at=50.0),
            None,
        )
    runtime._apply_status_response(  # noqa: SLF001
        reply,
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    runtime._in_flight_payload_hex = None  # noqa: SLF001
    runtime._in_flight_lock_events = None  # noqa: SLF001
    for voltage, observed_at in ((0.0, 52.0), (9.28, 53.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=3213, flags=0x62, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3214
    assert runtime.state.held_advert_jammed is False


async def test_result_advert_before_reply_keeps_repeat_protection(
    hass: HomeAssistant,
) -> None:
    """The lock's own result advert, seen before the reply, is not a restart."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    runtime._in_flight_payload_hex = signed_payload  # noqa: SLF001
    runtime._in_flight_lock_events = 3213  # noqa: SLF001
    runtime._in_flight_signed_payloads = frozenset(  # noqa: SLF001
        runtime._counter_payloads  # noqa: SLF001
    )
    # Another proxy reports the unlocked result while the connection closes.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x42, voltage=9.28, observed_at=50.0),
        None,
    )
    assert runtime._advert_changed_in_flight is False  # noqa: SLF001
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=0)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    runtime._in_flight_payload_hex = None  # noqa: SLF001
    # A slower proxy then delivers copies of the restart adverts the command
    # was signed against.
    for voltage, observed_at in ((0.0, 51.0), (9.28, 52.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=3213, flags=0x62, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
    assert runtime.state.lock_events == 3214
    assert runtime.state.lock_state == 0
    assert runtime.state.held_advert_jammed is False
    assert runtime.state.lock_events_regressions == 0


async def test_reply_counter_regression_ends_markers(hass: HomeAssistant) -> None:
    """A reply showing a restart makes earlier signed adverts new again."""

    runtime = _held_restart_runtime(hass)
    signed_payload = runtime.state.last_advert_payload_hex
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=signed_payload,
    )
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3212, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=55.0,
        sent_lock_events=3214,
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=60.0),
        None,
    )
    assert runtime.state.last_advert_payload_hex == signed_payload
    assert runtime.is_jammed is True


async def test_restored_hold_does_not_resume_at_lower_counter(
    hass: HomeAssistant,
) -> None:
    """After an HA restart, a jam at a lower counter may follow unseen events."""

    runtime = _m532_runtime(hass)
    runtime.restore_restart_hold(3219)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3216, flags=0x62, voltage=9.0, observed_at=50.0),
        None,
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def _reload_runtime(
    hass: HomeAssistant, runtime: AirbnkLockRuntime, now: float
) -> AirbnkLockRuntime:
    """Stop a runtime at a given Bluetooth time and start a fresh one."""

    with patch("custom_components.airbnk_ble.device.MONOTONIC_TIME", return_value=now):
        await runtime.async_stop()
    reloaded = AirbnkLockRuntime(hass, runtime.entry, runtime.bootstrap)
    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        await reloaded.async_start()
    return reloaded


async def test_reload_after_window_ignores_dropped_repeat(
    hass: HomeAssistant,
) -> None:
    """A repeat dropped in its window is not replayed by later reloads."""

    runtime = _held_restart_runtime(hass)
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=runtime.state.last_advert_payload_hex,
    )
    # The lock's own result advert, then a delayed copy of the old advert.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x52, voltage=9.28, observed_at=55.0),
        None,
    )
    repeat = _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=60.0)
    runtime._async_handle_bluetooth_event(repeat, None)  # noqa: SLF001
    assert runtime.state.lock_events == 3214
    for now in (200.0, 300.0):
        runtime = await _reload_runtime(hass, runtime, now)
        runtime._async_handle_bluetooth_event(repeat, None)  # noqa: SLF001
        assert runtime.state.lock_events == 3214
        assert runtime.state.lock_state == 1
        assert runtime.state.held_advert_jammed is False
    await runtime.async_stop()


async def test_voltage_change_in_flight_keeps_repeat_protection(
    hass: HomeAssistant,
) -> None:
    """A new voltage reading at the signed counter is not a restart."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=5.9, observed_at=40.0),
        None,
    )
    runtime._in_flight_payload_hex = runtime.state.last_advert_payload_hex  # noqa: SLF001
    runtime._in_flight_lock_events = 100  # noqa: SLF001
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=5.89, observed_at=45.0),
        None,
    )
    assert runtime._advert_changed_in_flight is False  # noqa: SLF001
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=101, voltage=5.9, raw_state_nibble=0)
        ),
        observed_at=49.0,
        sent_lock_events=100,
        signed_payload_hex=runtime._in_flight_payload_hex,  # noqa: SLF001
    )
    runtime._in_flight_payload_hex = None  # noqa: SLF001
    runtime._in_flight_lock_events = None  # noqa: SLF001
    for voltage, observed_at in ((5.9, 55.0), (5.89, 56.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=100, flags=0x52, voltage=voltage, observed_at=observed_at
            ),
            None,
        )
    assert runtime.state.lock_events == 101
    assert runtime.state.last_source == "status_response"


async def test_reload_keeps_advert_history_for_next_command(
    hass: HomeAssistant,
) -> None:
    """After a reload, the next command is still protected from old adverts."""

    runtime = _m532_runtime(hass)
    locked = _m532_advert(lock_events=100, flags=0x52, voltage=5.9, observed_at=40.0)
    runtime._async_handle_bluetooth_event(locked, None)  # noqa: SLF001
    # A lock command on a locked door: the counter does not move.
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=100, voltage=5.9, raw_state_nibble=1)
        ),
        observed_at=45.0,
        sent_lock_events=100,
    )
    runtime = await _reload_runtime(hass, runtime, 46.0)
    reply = parse_status_response(
        build_status_payload(lock_events=101, voltage=5.9, raw_state_nibble=0)
    )

    async def send_operation(**kwargs):
        kwargs["status_update_callback"](reply, "AA")
        return SimpleNamespace(status=reply)

    runtime._ble_client = SimpleNamespace(  # noqa: SLF001
        async_send_operation=send_operation
    )
    with (
        patch(
            "custom_components.airbnk_ble.device.MONOTONIC_TIME",
            side_effect=[49.0],
        ),
        patch.object(runtime, "_current_connectable_ble_device", return_value=None),
    ):
        await runtime._async_send_operation_once(  # noqa: SLF001
            OPERATION_UNLOCK, OPERATION_UNLOCK
        )
    assert runtime.state.lock_events == 101
    locked.time = 55.0
    runtime._async_handle_bluetooth_event(locked, None)  # noqa: SLF001
    assert runtime.state.lock_events == 101
    assert runtime.state.last_source == "status_response"
    await runtime.async_stop()


async def test_command_after_unchanged_reply_is_signed_against_advert(
    hass: HomeAssistant,
) -> None:
    """A reply that left the counter alone keeps the advert as the signed one."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=5.9, observed_at=40.0),
        None,
    )
    # A lock command on a locked door: the counter does not move.
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=100, voltage=5.9, raw_state_nibble=1)
        ),
        observed_at=45.0,
        sent_lock_events=100,
    )
    reply = parse_status_response(
        build_status_payload(lock_events=101, voltage=5.9, raw_state_nibble=0)
    )

    async def send_operation(**kwargs):
        kwargs["status_update_callback"](reply, "AA")
        return SimpleNamespace(status=reply)

    runtime._ble_client = SimpleNamespace(  # noqa: SLF001
        async_send_operation=send_operation
    )
    with (
        patch(
            "custom_components.airbnk_ble.device.MONOTONIC_TIME",
            side_effect=[49.0],
        ),
        patch.object(runtime, "_current_connectable_ble_device", return_value=None),
    ):
        await runtime._async_send_operation_once(  # noqa: SLF001
            OPERATION_UNLOCK, OPERATION_UNLOCK
        )
    assert runtime.state.lock_events == 101
    # A slower receiver delivers the locked advert from before the unlock.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=5.9, observed_at=55.0),
        None,
    )
    assert runtime.state.lock_events == 101
    assert runtime.state.last_source == "status_response"


async def test_expired_markers_do_not_force_reload_retention(
    hass: HomeAssistant,
) -> None:
    """Once its window has passed, a marker does not keep advert state."""

    runtime = _held_restart_runtime(hass)
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
        sent_lock_events=3213,
        signed_payload_hex=runtime.state.last_advert_payload_hex,
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x52, voltage=9.28, observed_at=60.0),
        None,
    )
    with patch(
        "custom_components.airbnk_ble.device.MONOTONIC_TIME", return_value=200.0
    ):
        await runtime.async_stop()
    assert runtime.entry.entry_id not in hass.data.get("airbnk_ble", {})


async def test_restored_hold_ends_like_a_live_one(hass: HomeAssistant) -> None:
    """A jam after the lock moved past a saved hold is shown, even at 0.00 V."""

    runtime = _m532_runtime(hass)
    runtime.restore_restart_hold(3213)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x62, voltage=0.0, observed_at=50.0),
        None,
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_late_restore_ends_hold_past_saved_counter(
    hass: HomeAssistant,
) -> None:
    """Restoring after a restart advert past the saved hold shows the jam."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x62, voltage=0.0, observed_at=40.0),
        None,
    )
    assert runtime.state.held_advert_jammed is True
    runtime.restore_restart_hold(3213)
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x62, voltage=9.28, observed_at=41.0),
        None,
    )
    assert runtime.is_jammed is True


async def test_late_restore_keeps_jam_after_restart_since_start(
    hass: HomeAssistant,
) -> None:
    """A restart and a jam since start, back at the first counter, stay shown."""

    runtime = _m532_runtime(hass)
    for lock_events, voltage, observed_at in (
        (3213, 9.28, 40.0),
        (3212, 0.0, 41.0),
        (3213, 9.28, 42.0),
    ):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=lock_events,
                flags=0x62,
                voltage=voltage,
                observed_at=observed_at,
            ),
            None,
        )
    assert runtime.is_jammed is True
    runtime.restore_restart_hold(3213)
    assert runtime.is_jammed is True


async def test_late_restore_keeps_jam_confirmed_since_start(
    hass: HomeAssistant,
) -> None:
    """A saved hold does not hide a jam confirmed before the entity restored."""

    runtime = _m532_runtime(hass)
    for lock_events, voltage, observed_at in ((3210, 0.0, 40.0), (3211, 9.28, 41.0)):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=lock_events,
                flags=0x62,
                voltage=voltage,
                observed_at=observed_at,
            ),
            None,
        )
    assert runtime.is_jammed is True
    runtime.restore_restart_hold(3213)
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_reply_clears_pending_restored_hold(hass: HomeAssistant) -> None:
    """A command reply settles the state, so a restored hold is dropped."""

    runtime = _m532_runtime(hass)
    runtime.restore_restart_hold(3215)
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3214, voltage=9.28, raw_state_nibble=1)
        ),
        observed_at=49.0,
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x62, voltage=9.28, observed_at=50.0),
        None,
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_reload_keeps_restart_hold(hass: HomeAssistant) -> None:
    """Reloading the integration during a restart hold keeps it."""

    runtime = _held_restart_runtime(hass)
    await runtime.async_stop()
    reloaded = AirbnkLockRuntime(hass, runtime.entry, runtime.bootstrap)
    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
    ):
        await reloaded.async_start()
    assert reloaded.state.held_advert_jammed is True
    assert reloaded.state.lock_state is None
    # The cached jammed advert is replayed with a measured voltage.
    reloaded._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3213, flags=0x62, voltage=9.28, observed_at=42.0),
        None,
    )
    assert reloaded.is_jammed is False
    assert reloaded.state.lock_state is None
    assert reloaded.state.held_advert_jammed is True
    await reloaded.async_stop()


@pytest.mark.parametrize(
    ("advert_first", "advert_events"),
    [(False, 3213), (True, 3213), (False, 3216), (True, 3216)],
)
async def test_lock_entity_restore_keeps_restart_hold(
    hass: HomeAssistant, advert_first: bool, advert_events: int
) -> None:
    """After an HA restart, a saved hold hides the same restart's jam only.

    A jam at a later counter happened after the lock moved, so it is shown.
    """

    runtime = _m532_runtime(hass)
    entity = lock.AirbnkBleLock(runtime)
    # The entity is not attached to HA here; record state writes instead.
    entity.async_write_ha_state = Mock()  # type: ignore[method-assign]
    advert = _m532_advert(lock_events=advert_events, flags=0x62, voltage=9.28)
    if advert_first:
        runtime._async_handle_bluetooth_event(advert, None)  # noqa: SLF001
        assert runtime.is_jammed is True

    with (
        patch.object(
            entity,
            "async_get_last_extra_data",
            AsyncMock(
                return_value=RestoredExtraData({"restart_hold_lock_events": 3213})
            ),
        ),
        # A lock that went unavailable saves no state attributes.
        patch.object(
            entity,
            "async_get_last_state",
            AsyncMock(return_value=State("lock.test", "unavailable")),
        ),
        patch(
            "homeassistant.helpers.entity.Entity.async_added_to_hass",
            AsyncMock(return_value=None),
        ),
    ):
        await entity.async_added_to_hass()

    if not advert_first:
        # The restored hold is saved again if HA restarts before any advert.
        extra = entity.extra_restore_state_data
        assert extra is not None
        assert extra.as_dict() == {"restart_hold_lock_events": 3213}
        runtime._async_handle_bluetooth_event(advert, None)  # noqa: SLF001
    if advert_events == 3216:
        assert runtime.is_jammed is True
        assert runtime.state.held_advert_jammed is False
        return
    assert runtime.is_jammed is False
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True
    # Once the lock moves, its state is reported normally.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3214, flags=0x52, voltage=9.28), None
    )
    assert runtime.state.lock_state == 1
    assert entity.extra_restore_state_data is None
    assert entity.async_write_ha_state.called


async def test_placeholder_voltage_keeps_battery_but_updates_low_flag(
    hass: HomeAssistant,
) -> None:
    """Placeholder volts are dropped; the separate low-battery flag is not."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=10, flags=0x42, voltage=5.9), None
    )
    battery = runtime.state.battery_percent
    assert runtime.state.is_low_battery is False
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=11, flags=0x52, voltage=0.0, battery_flags=0x10),
        None,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.voltage == pytest.approx(5.9)
    assert runtime.state.battery_percent == battery
    assert runtime.state.is_low_battery is True


async def test_voltage_plausibility_survives_mis_scaled_profile(
    hass: HomeAssistant,
) -> None:
    """A too-low custom profile must not discard every real reading."""

    runtime = _m532_runtime(hass)
    runtime.battery_profile = get_model_profile("B100").default_battery_profile
    assert runtime._is_plausible_voltage(5.9)  # noqa: SLF001
    assert runtime._is_plausible_voltage(2.8)  # noqa: SLF001
    assert runtime._is_plausible_voltage(9.28)  # noqa: SLF001
    assert not runtime._is_plausible_voltage(13.0)  # noqa: SLF001
    assert not runtime._is_plausible_voltage(0.0)  # noqa: SLF001


async def test_status_response_clears_unconfirmed_jam(hass: HomeAssistant) -> None:
    """A command reply settles the position after a restart."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=0.0, observed_at=10.0),
        None,
    )
    assert runtime.state.held_advert_jammed is True
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3205, voltage=5.9, raw_state_nibble=1)
        ),
        observed_at=11.0,
    )
    assert runtime.state.held_advert_jammed is False
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3205


async def test_command_reply_does_not_roll_back_newer_advert(
    hass: HomeAssistant,
) -> None:
    """An advert received after the reply was read wins over that reply."""

    runtime = _m532_runtime(hass)
    reply = parse_status_response(
        build_status_payload(lock_events=100, voltage=5.9, raw_state_nibble=0)
    )

    async def send_operation(**kwargs):
        # The reply is read at 49.0; an advert arrives at 50.0 while the
        # client is still disconnecting.
        kwargs["status_update_callback"](reply, "AA")
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(lock_events=100, flags=0x52, voltage=5.9, observed_at=50.0),
            None,
        )
        return SimpleNamespace(status=reply)

    runtime._ble_client = SimpleNamespace(  # noqa: SLF001
        async_send_operation=send_operation
    )
    with (
        patch(
            "custom_components.airbnk_ble.device.MONOTONIC_TIME",
            side_effect=[49.0],
        ),
        patch.object(runtime, "_current_connectable_ble_device", return_value=None),
    ):
        await runtime._async_send_operation_once(  # noqa: SLF001
            OPERATION_UNLOCK, OPERATION_UNLOCK
        )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 100
    assert runtime.state.last_status_monotonic == 49.0
    assert runtime.state.last_contact_monotonic == 50.0


async def test_late_advert_with_older_counter_does_not_override_reply(
    hass: HomeAssistant,
) -> None:
    """A late advert from before the command does not undo its reply."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x42, voltage=5.9, observed_at=40.0),
        None,
    )
    assert runtime.state.lock_state == 0
    reply = parse_status_response(
        build_status_payload(lock_events=101, voltage=5.9, raw_state_nibble=1)
    )
    # The pre-command advert is delivered again after the reply was read.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x42, voltage=5.9, observed_at=50.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        reply, observed_at=49.0, sent_lock_events=100
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 101
    assert runtime.state.last_source == "status_response"
    # Contact time does not move back, so an older cached advert is ignored.
    assert runtime.state.last_contact_monotonic == 50.0
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x42, voltage=5.9, observed_at=49.5),
        None,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 101
    # The overridden advert's time is the retained cutoff, so replaying it
    # from the Bluetooth cache (as a reload does) is ignored too.
    assert runtime.state.last_status_monotonic == 50.0
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x42, voltage=5.9, observed_at=50.0),
        None,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 101


async def test_restart_on_signed_counter_keeps_restart_advert(
    hass: HomeAssistant,
) -> None:
    """A restart advert landing on the signed counter beats the reply."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9, observed_at=40.0),
        None,
    )
    reply = parse_status_response(
        build_status_payload(lock_events=3209, voltage=5.9, raw_state_nibble=1)
    )
    # The lock restarts during disconnect and comes back on 3208.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x62, voltage=0.0, observed_at=50.0),
        None,
    )
    assert runtime.state.held_advert_jammed is True
    runtime._apply_status_response(  # noqa: SLF001
        reply, observed_at=49.0, sent_lock_events=3208
    )
    assert runtime.state.lock_events == 3208
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True


async def test_restart_after_reply_keeps_restarted_counter(
    hass: HomeAssistant,
) -> None:
    """A restart between reading the reply and disconnecting wins."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9, observed_at=40.0),
        None,
    )
    reply = parse_status_response(
        build_status_payload(lock_events=3209, voltage=5.9, raw_state_nibble=1)
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=0.0, observed_at=50.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        reply, observed_at=49.0, sent_lock_events=3208
    )
    assert runtime.state.lock_events == 3204
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True
    assert runtime.state.last_status_monotonic == 49.0


async def test_restarted_reply_beats_repeated_pre_command_advert(
    hass: HomeAssistant,
) -> None:
    """A reply whose counter went back beats a repeat of the signed advert."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9, observed_at=40.0),
        None,
    )
    assert runtime.state.lock_state == 0
    reply = parse_status_response(
        build_status_payload(lock_events=3204, voltage=5.9, raw_state_nibble=1)
    )
    # The advert used to sign the command is delivered again while the
    # command disconnects, after the reply was read.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9, observed_at=50.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        reply, observed_at=49.0, sent_lock_events=3208
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 3204
    assert runtime.state.last_source == "status_response"


async def test_restarted_reply_keeps_signed_advert_marker(
    hass: HomeAssistant,
) -> None:
    """A late copy of the signed advert after a restarted reply is a repeat."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x52, voltage=5.9, observed_at=40.0),
        None,
    )
    signed_payload = runtime.state.last_advert_payload_hex
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3204, voltage=5.9, raw_state_nibble=0)
        ),
        observed_at=49.0,
        sent_lock_events=3208,
        signed_payload_hex=signed_payload,
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x52, voltage=5.9, observed_at=55.0),
        None,
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 3204
    assert runtime.state.last_source == "status_response"


async def test_in_flight_voltage_copy_after_result_advert_is_a_repeat(
    hass: HomeAssistant,
) -> None:
    """A reading seen during the command stays marked after the result advert."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=9.28, observed_at=40.0),
        None,
    )
    runtime._in_flight_payload_hex = runtime.state.last_advert_payload_hex  # noqa: SLF001
    runtime._in_flight_lock_events = 100  # noqa: SLF001
    runtime._in_flight_signed_payloads = frozenset(  # noqa: SLF001
        runtime._counter_payloads  # noqa: SLF001
    )
    runtime._in_flight_seen_payloads = set()  # noqa: SLF001
    for lock_events, flags, voltage, observed_at in (
        (100, 0x52, 9.27, 45.0),
        (101, 0x42, 9.27, 48.0),
    ):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(
                lock_events=lock_events,
                flags=flags,
                voltage=voltage,
                observed_at=observed_at,
            ),
            None,
        )
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=101, voltage=9.27, raw_state_nibble=0)
        ),
        observed_at=49.0,
        sent_lock_events=100,
        signed_payload_hex=runtime._in_flight_payload_hex,  # noqa: SLF001
    )
    runtime._in_flight_payload_hex = None  # noqa: SLF001
    runtime._in_flight_lock_events = None  # noqa: SLF001
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=100, flags=0x52, voltage=9.27, observed_at=55.0),
        None,
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 101


async def test_restart_hold_follows_counter_back(hass: HomeAssistant) -> None:
    """A counter stepping back while held is a restart, not a new event."""

    runtime = _m532_runtime(hass)
    for lock_events in (3208, 3204):
        runtime._async_handle_bluetooth_event(  # noqa: SLF001
            _m532_advert(lock_events=lock_events, flags=0x62, voltage=0.0), None
        )
        assert runtime.state.lock_state is None
        assert runtime.state.held_advert_jammed is True
        assert runtime.is_jammed is False
    assert runtime.state.held_jam_lock_events == 3204
    # A later lock event still reporting jammed is reported.
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3205, flags=0x62, voltage=0.0), None
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_reply_after_earlier_advert_reanchors_restarted_counter(
    hass: HomeAssistant,
) -> None:
    """An advert seen before the reply was read does not override the reply."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3208, flags=0x42, voltage=5.9, observed_at=48.0),
        None,
    )
    runtime._apply_status_response(  # noqa: SLF001
        parse_status_response(
            build_status_payload(lock_events=3204, voltage=5.9, raw_state_nibble=1)
        ),
        observed_at=49.0,
    )
    assert runtime.state.lock_events == 3204
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events_regressions == 1


async def test_restored_jam_does_not_block_restart_hold(
    hass: HomeAssistant,
) -> None:
    """A jam restored from before an HA restart is not a confirmed jam."""

    runtime = _m532_runtime(hass)
    runtime.restore_lock_state(2)
    assert runtime.is_jammed is True
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=0.0), None
    )
    assert runtime.state.lock_state is None
    assert runtime.state.held_advert_jammed is True


async def test_jam_reported_once_lock_events_advance(hass: HomeAssistant) -> None:
    """A jam that persists after a new lock event is reported."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=0.0), None
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3204, flags=0x62, voltage=9.0), None
    )
    assert runtime.state.lock_state is None
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=3205, flags=0x62, voltage=9.0), None
    )
    assert runtime.is_jammed is True
    assert runtime.state.held_advert_jammed is False


async def test_three_cell_voltages_are_measured(
    hass: HomeAssistant,
) -> None:
    """3x CR123A readings around 9 V are real, whatever the profile says."""

    runtime = _m532_runtime(hass)
    for voltage in (8.97, 8.99, 9.0, 9.28, 9.9):
        assert runtime._is_plausible_voltage(voltage)  # noqa: SLF001
    assert not runtime._is_plausible_voltage(0.0)  # noqa: SLF001
    assert not runtime._is_plausible_voltage(13.0)  # noqa: SLF001
    runtime.battery_profile = (
        BatteryBreakpoint(7.5, 0.0),
        BatteryBreakpoint(9.3, 100.0),
    )
    assert runtime._is_plausible_voltage(9.28)  # noqa: SLF001
    assert not runtime._is_plausible_voltage(0.0)  # noqa: SLF001


async def test_advert_in_same_tick_as_status_response_is_ignored(
    hass: HomeAssistant,
) -> None:
    """Coarse Bluetooth timestamps can tie; the command reply wins a tie."""

    runtime = _m532_runtime(hass)
    with patch(
        "custom_components.airbnk_ble.device.MONOTONIC_TIME", return_value=100.0
    ):
        runtime._apply_status_response(  # noqa: SLF001
            parse_status_response(
                build_status_payload(lock_events=7, voltage=5.9, raw_state_nibble=0)
            )
        )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=6, flags=0x52, voltage=5.9, observed_at=100.0),
        None,
    )
    assert runtime.state.lock_state == 0
    assert runtime.state.lock_events == 7
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=8, flags=0x52, voltage=5.9, observed_at=100.5),
        None,
    )
    assert runtime.state.lock_state == 1
    assert runtime.state.lock_events == 8


async def test_first_placeholder_jam_advert_leaves_state_unknown(
    hass: HomeAssistant,
) -> None:
    """Without a previous state a placeholder jam stays unknown."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=5, flags=0x62, voltage=0.0), None
    )
    assert runtime.state.lock_state is None
    assert runtime.state.voltage is None
    assert runtime.state.battery_percent is None
    assert runtime.state.lock_events == 5


async def test_lock_events_wraparound_is_not_a_regression(
    hass: HomeAssistant,
) -> None:
    """Counters wrap at 32 bits; a wrap is progress, not a restart."""

    runtime = _m532_runtime(hass)
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=0xFFFFFFFF, flags=0x42, voltage=5.9), None
    )
    runtime._async_handle_bluetooth_event(  # noqa: SLF001
        _m532_advert(lock_events=0, flags=0x62, voltage=5.9), None
    )
    assert runtime.state.lock_events_regressions == 0
    assert runtime.is_jammed is True


async def test_status_response_reanchors_lower_counter(
    hass: HomeAssistant,
) -> None:
    """A command reply's counter wins even when it is lower than the last."""

    runtime = _m532_runtime(hass)
    runtime.state.lock_events = 3208
    runtime.state.voltage = 5.9
    status = parse_status_response(
        build_status_payload(lock_events=3205, voltage=0.0, raw_state_nibble=2)
    )
    runtime._apply_status_response(status)  # noqa: SLF001
    assert runtime.state.lock_events == 3205
    assert runtime.state.lock_events_regressions == 1
    # Command replies report jams directly but not placeholder voltages.
    assert runtime.is_jammed is True
    assert runtime.state.voltage == pytest.approx(5.9)


@pytest.mark.parametrize("refresh_profile", [False, True])
async def test_decoding_reload_rejects_pre_command_advertisement(
    hass: HomeAssistant,
    refresh_profile: bool,
) -> None:
    """A settings reload preserves the command result over older state."""
    bootstrap = BootstrapData(
        lock_sn="M531LOCK00000001",
        lock_model="M531",
        profile="m531",
        manufacturer_key=bytes(16),
        binding_key=bytes(16),
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=get_model_profile("M531").default_battery_profile,
        ),
        options={"use_advertisement_state_aliases": False},
    )
    entry.add_to_hass(hass)
    cached = SimpleNamespace(
        time=MONOTONIC_TIME() - 1,
        rssi=-60,
        source="local",
        connectable=False,
        advertisement=SimpleNamespace(
            manufacturer_data={
                MANUFACTURER_ID_AIRBNK: build_advertisement_payload(
                    serial_fragment=bootstrap.lock_sn[:9],
                    lock_events=4,
                    voltage=4.9,
                    battery_flags=0x10,
                    board_model=21,
                    firmware_version=(1, 2, 4),
                    opens_clockwise=False,
                )
            }
        ),
    )
    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=cached,
        ),
    ):
        runtime = AirbnkLockRuntime(hass, entry, bootstrap)
        await runtime.async_start()
        assert runtime.is_locked
        runtime._apply_status_response(
            parse_status_response(
                build_status_payload(raw_state_nibble=5, lock_events=5, voltage=5.2)
            )
        )
        assert runtime.is_locked is False
        assert runtime.state.battery_percent == 30
        assert runtime.state.is_low_battery is True
        await runtime.async_stop()
        data = dict(entry.data)
        if refresh_profile:
            data["battery_profile"] = [
                {"voltage": 4.8, "percent": 0.0},
                {"voltage": 5.2, "percent": 40.0},
                {"voltage": 5.8, "percent": 100.0},
            ]
        hass.config_entries.async_update_entry(
            entry, data=data, options={"use_advertisement_state_aliases": True}
        )
        reloaded = AirbnkLockRuntime(hass, entry, bootstrap)
        await reloaded.async_start()
        try:
            assert reloaded.has_advertisement is False
            reloaded.restore_lock_state(LOCK_STATE_LOCKED)
            assert reloaded.state.lock_state == LOCK_STATE_UNLOCKED
            assert reloaded.state.last_source == "status_response"
            assert reloaded.state.restored is False
            assert reloaded.state.lock_events == 5
            assert reloaded.state.voltage == pytest.approx(5.2)
            assert reloaded.state.battery_percent == (40 if refresh_profile else 30)
            assert reloaded.state.is_low_battery is True
            assert reloaded.state.firmware_version == "1.2.4"
            assert reloaded.state.board_model == 21
            assert reloaded.state.opens_clockwise is False
            assert _device_text(reloaded.device_info, "sw_version") == "1.2.4"
            assert (
                reloaded.state.last_contact_monotonic
                == runtime.state.last_contact_monotonic
            )
            # Bluetooth clock ticks are coarse; stamp the advert after the reply.
            cached.time = reloaded.state.last_status_monotonic + 1
            fresh = bytearray(
                build_advertisement_payload(
                    serial_fragment=bootstrap.lock_sn[:9], lock_events=6, voltage=5.8
                )
            )
            fresh[-2] = 0x42
            cached.advertisement.manufacturer_data[MANUFACTURER_ID_AIRBNK] = bytes(
                fresh
            )
            reloaded._async_handle_bluetooth_event(
                cached, BluetoothChange.ADVERTISEMENT
            )
            assert reloaded.is_locked
            assert reloaded.state.lock_events == 6
            assert reloaded.state.voltage == pytest.approx(5.8)
            assert reloaded.state.battery_percent == (100 if refresh_profile else 70)
            assert reloaded.state.is_low_battery is False
        finally:
            await reloaded.async_stop()


async def test_runtime_reload_preserves_stale_cached_advertisement(
    hass: HomeAssistant,
) -> None:
    """Reloading the runtime should not refresh a cached advertisement's age."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=build_entry_options(
            name="Front Gate", lock_model="B100", unavailable_after=60
        ),
    )
    observed_at = 100.0
    cached = SimpleNamespace(
        time=observed_at,
        rssi=-60,
        source="local",
        connectable=False,
        advertisement=SimpleNamespace(
            manufacturer_data={MANUFACTURER_ID_AIRBNK: build_advertisement_payload()}
        ),
    )

    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=cached,
        ),
        patch("custom_components.airbnk_ble.device.time") as clock,
    ):
        clock.monotonic.return_value = observed_at + 1
        runtime = AirbnkLockRuntime(hass, entry, bootstrap)
        await runtime.async_start()
        await runtime.async_stop()
        assert runtime.state.available and runtime.state.reachable

        clock.monotonic.return_value = observed_at + runtime.unavailable_after + 1
        reloaded = AirbnkLockRuntime(hass, entry, bootstrap)
        await reloaded.async_start()
        await reloaded.async_stop()

        assert reloaded.state.available is False
        assert reloaded.state.reachable is False
        assert reloaded.state.last_advert_monotonic == observed_at
        assert reloaded.state.last_contact_monotonic == observed_at
        assert reloaded.last_advert_age_seconds == runtime.unavailable_after + 1
        assert reloaded.state.lock_events == 1


@pytest.mark.parametrize(
    ("connectable_is_valid", "replay_on_registration"),
    [
        pytest.param(True, False, id="expired"),
        pytest.param(False, False, id="invalid"),
        pytest.param(True, True, id="registration-replay"),
    ],
)
async def test_runtime_start_uses_fresh_nonconnectable_cache(
    hass: HomeAssistant, connectable_is_valid: bool, replay_on_registration: bool
) -> None:
    """Apply the newest valid state once and keep a valid command fallback."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=build_entry_options(
            name="Front Gate", lock_model="B100", unavailable_after=60
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    now = 100.0
    command_device = object()
    connectable_cache = SimpleNamespace(
        time=now - runtime.unavailable_after - 1 if connectable_is_valid else now,
        rssi=-60,
        source="connectable",
        connectable=True,
        device=command_device,
        advertisement=SimpleNamespace(
            manufacturer_data={
                MANUFACTURER_ID_AIRBNK: (
                    build_advertisement_payload() if connectable_is_valid else b""
                )
            }
        ),
    )
    nonconnectable_cache = SimpleNamespace(
        time=now - 1,
        rssi=-75,
        source="nonconnectable",
        connectable=False,
        device=object(),
        advertisement=SimpleNamespace(
            manufacturer_data={
                MANUFACTURER_ID_AIRBNK: build_advertisement_payload(lock_events=2)
            }
        ),
    )
    state_updated = Mock()
    runtime.register_callback(state_updated)

    def register_callback(_hass, callback, _matcher, _mode):
        if replay_on_registration:
            callback(nonconnectable_cache, BluetoothChange.ADVERTISEMENT)
            state_updated.assert_called_once_with()
        return Mock()

    with (
        patch(
            "homeassistant.components.bluetooth.async_register_callback",
            side_effect=register_callback,
        ),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            side_effect=lambda _hass, _address, *, connectable: (
                connectable_cache if connectable else nonconnectable_cache
            ),
        ),
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address",
            return_value=None,
        ) as device_lookup,
        patch("custom_components.airbnk_ble.device.time") as clock,
    ):
        clock.monotonic.return_value = now
        await runtime.async_start()
        await runtime.async_stop()

        state_updated.assert_called_once_with()
        assert runtime.state.available is True
        assert runtime.state.reachable is True
        assert runtime.state.last_source == "nonconnectable"
        assert runtime.state.last_advert_monotonic == nonconnectable_cache.time
        assert runtime.state.lock_events == 2
        expected_device = command_device if connectable_is_valid else None
        assert runtime._ble_device_callback() is expected_device  # noqa: SLF001
        device_lookup.assert_called_once_with(hass, runtime.address, connectable=True)


async def test_runtime_start_rejects_mismatched_cached_probe_device(
    hass: HomeAssistant,
) -> None:
    """A different lock's cached advertisement cannot supply a probe device."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
        options=build_entry_options(
            name="Front Gate", lock_model="B100", connectivity_probe_interval=30
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    cached = SimpleNamespace(
        time=MONOTONIC_TIME(),
        connectable=True,
        device=object(),
        advertisement=SimpleNamespace(
            manufacturer_data={
                MANUFACTURER_ID_AIRBNK: build_advertisement_payload(
                    serial_fragment="B100LOCK1"
                )
            }
        ),
    )

    with (
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=cached,
        ),
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        patch.object(
            runtime._ble_client, "async_probe_connectivity", return_value=None
        ) as probe,
    ):
        await runtime.async_start()
        runtime._async_handle_interval(None)  # noqa: SLF001
        await runtime.async_stop()

        assert runtime.state.reachable is False
        assert runtime._ble_device_callback() is None  # noqa: SLF001
        assert not runtime.has_advertisement
        probe.assert_not_awaited()


@pytest.mark.parametrize(
    "model,options",
    [
        ("B100", {"supports_remote_lock": False}),
        ("M531", {}),
        (
            "M531",
            {"supports_remote_lock": False, "use_advertisement_state_aliases": True},
        ),
        (
            "M531",
            {"supports_remote_lock": False, "use_advertisement_state_aliases": False},
        ),
    ],
)
async def test_runtime_rejects_lock_when_remote_lock_is_disabled(
    hass: HomeAssistant,
    model: str,
    options: dict,
) -> None:
    """Unlock-only profiles should reject lock commands with a setup hint."""

    profile = get_model_profile(model)
    bootstrap = BootstrapData(
        lock_sn=f"{model}LOCK00000001",
        lock_model=model,
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=options,
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    runtime.state.lock_events = 5

    with (
        patch.object(runtime, "_async_send_operation_once") as send,
        pytest.raises(HomeAssistantError, match="Enable Lock command"),
    ):
        await runtime.async_lock()
    send.assert_not_awaited()

    assert runtime.state.last_requested_operation == OPERATION_LOCK
    assert runtime.state.last_wire_operation is None


async def test_runtime_rejects_unlock_when_remote_unlock_is_disabled(
    hass: HomeAssistant,
) -> None:
    """Unlock overrides should reject unlock commands before BLE activity."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=build_entry_options(
            name="Front Gate",
            lock_model="B100",
            supports_remote_unlock=False,
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    runtime.state.lock_events = 5

    with pytest.raises(
        HomeAssistantError,
        match="Enable Unlock/Open command",
    ):
        await runtime.async_unlock()

    assert runtime.state.last_requested_operation == OPERATION_UNLOCK
    assert runtime.state.last_wire_operation is None


async def test_runtime_counter_and_cancelled_command_state(
    hass: HomeAssistant,
) -> None:
    """Require the counter and clear in-progress state on cancellation."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=build_entry_options(
            name="Front Gate",
            lock_model="B100",
            supports_remote_lock=True,
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)

    with pytest.raises(HomeAssistantError, match="lock counter is unknown"):
        await runtime.async_unlock()

    runtime.state.lock_events = 1
    with (
        patch.object(
            runtime, "_async_send_operation_once", side_effect=asyncio.CancelledError
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await runtime.async_unlock()
    assert runtime.state.command_in_progress is None
    assert not runtime.is_unlocking

    # Cancelling the caller during probe cleanup must also cancel the command.
    cleaning, finish = asyncio.Event(), asyncio.Event()

    async def probe():
        cleaning.set()
        await finish.wait()

    probe_task = runtime._probe_task = asyncio.create_task(probe())
    await cleaning.wait()
    with patch.object(runtime, "_async_send_operation_once") as send:
        command = asyncio.create_task(runtime.async_unlock())
        await asyncio.sleep(0)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        assert not probe_task.done()
        runtime.command_timeout = 0
        with pytest.raises(HomeAssistantError, match="probe is still running"):
            await runtime.async_unlock()
        stop = asyncio.create_task(runtime.async_stop())
        await asyncio.sleep(0)
        assert not stop.done()
        assert runtime._probe_task is probe_task
        finish.set()
        await stop
        await probe_task
    send.assert_not_awaited()


async def test_runtime_helper_logic_for_reverse_restore_and_transient_status(
    hass: HomeAssistant,
) -> None:
    """Small runtime helpers should preserve lock semantics."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=build_entry_options(
            name="Front Gate",
            lock_model="B100",
            reverse_commands=True,
            supports_remote_lock=True,
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)

    assert runtime._wire_operation_for(OPERATION_LOCK) == OPERATION_UNLOCK  # noqa: SLF001
    assert runtime._wire_operation_for(OPERATION_UNLOCK) == OPERATION_LOCK  # noqa: SLF001

    runtime.restore_lock_state(1)
    assert runtime.state.restored is True
    assert runtime.state.last_source == "restored_state"

    transient = parse_status_response(build_status_payload(trailing_byte=0x00))
    runtime._remember_status_debug(transient, payload_hex="AA00")  # noqa: SLF001
    assert runtime.state.last_status_payload_hex == "AA00"


async def test_runtime_probe_failure_marks_reachability_false(
    hass: HomeAssistant,
) -> None:
    """Stale locks should mark reachability false when the probe fails."""

    profile = get_model_profile("B100")
    bootstrap = BootstrapData(
        lock_sn="B100LOCK00000001",
        lock_model="B100",
        profile=profile.key,
        manufacturer_key=b"0123456789ABCDEF",
        binding_key=b"FEDCBA9876543210",
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=[
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.5, "percent": 30.0},
                {"voltage": 2.6, "percent": 60.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        ),
        options=build_entry_options(
            name="Front Gate",
            lock_model="B100",
            connectivity_probe_interval=30,
        ),
    )
    runtime = AirbnkLockRuntime(hass, entry, bootstrap)
    runtime.state.available = False
    runtime.state.reachable = True
    last_contact = 10.0
    runtime.state.last_contact_monotonic = last_contact

    with (
        patch("custom_components.airbnk_ble.device.time") as clock,
        patch.object(runtime, "_current_connectable_ble_device"),
        patch(
            "pyairbnk.ble.establish_connection",
            side_effect=BleakError("connection failed"),
        ) as connect,
    ):
        clock.monotonic.return_value = last_contact + runtime.unavailable_after
        await runtime._async_probe_connectivity()  # noqa: SLF001
        connect.assert_not_awaited()
        assert runtime.state.reachable is True
        assert runtime.state.last_probe_successful is None

        clock.monotonic.return_value += 1
        await runtime._async_probe_connectivity()  # noqa: SLF001

    connect.assert_awaited_once()
    assert runtime.state.reachable is False
    assert runtime.state.last_probe_successful is False


def _restore_test_runtime(hass: HomeAssistant) -> AirbnkLockRuntime:
    profile = get_model_profile("M531")
    bootstrap = BootstrapData(
        lock_sn="M531LOCK00000002",
        lock_model="M531",
        profile=profile.key,
        manufacturer_key=bytes(16),
        binding_key=bytes(16),
    )
    entry = MockConfigEntry(
        domain="airbnk_ble",
        data=build_entry_data(
            mac_address="AA:BB:CC:DD:EE:FF",
            bootstrap=bootstrap,
            battery_profile=profile.default_battery_profile,
        ),
    )
    return AirbnkLockRuntime(hass, entry, bootstrap)


@pytest.mark.parametrize("reply_during_restore", [False, True])
async def test_lock_entity_restore_keeps_command_reply(
    hass: HomeAssistant, reply_during_restore: bool
) -> None:
    """A command reply that lands while HA restores state is not overwritten."""

    runtime = _restore_test_runtime(hass)
    entity = lock.AirbnkBleLock(runtime)

    async def last_state():
        if reply_during_restore:
            runtime._apply_status_response(  # noqa: SLF001
                parse_status_response(
                    build_status_payload(raw_state_nibble=0, lock_events=5)
                )
            )
        return State("lock.test", LockState.LOCKED)

    with (
        patch.object(entity, "async_get_last_state", side_effect=last_state),
        patch(
            "homeassistant.helpers.entity.Entity.async_added_to_hass",
            AsyncMock(return_value=None),
        ),
    ):
        await entity.async_added_to_hass()

    if reply_during_restore:
        assert runtime.state.lock_state == LOCK_STATE_UNLOCKED
        assert runtime.state.last_source == "status_response"
        assert runtime.state.restored is False
    else:
        assert runtime.state.lock_state == LOCK_STATE_LOCKED
        assert runtime.state.last_source == "restored_state"
        assert runtime.state.restored is True
