"""Runtime tests for Airbnk BLE."""

from __future__ import annotations

import asyncio
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.components.lock import LockState
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import typing as ha_typing

from custom_components.airbnk_ble import lock
from custom_components.airbnk_ble.airbnk import (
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
            rssi=-60, source="local", connectable=False, device=None, time=monotonic()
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
    for flags, expected in ((0x42, 1), (0x52, 0), (0x62, 2)):
        status = parse_status_response(
            build_status_payload(raw_state_nibble=flags >> 4)
        )
        runtime._apply_status_response(status)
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
            time=monotonic(),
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

    with patch("custom_components.airbnk_ble.device.time") as clock:
        clock.monotonic.return_value = 100.0
        runtime._apply_status_response(status)  # noqa: SLF001
        clock.monotonic.return_value = 101.0
        runtime._async_handle_bluetooth_event(cached, None)  # noqa: SLF001

    assert runtime.state.lock_state == status.lock_state
    assert runtime.state.lock_events == status.lock_events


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
        time=monotonic() - 1,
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
            cached.time = monotonic()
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
        time=monotonic(),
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
