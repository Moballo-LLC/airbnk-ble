"""Diagnostics tests for Airbnk BLE."""

from __future__ import annotations

from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.airbnk_ble.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)

from .ha_helpers import MockConfigEntry


async def test_diagnostics_redact_sensitive_fields(
    hass: HomeAssistant,
) -> None:
    """Diagnostics should redact keys and identifiers."""

    mock_config_entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data={
            "lock_sn": "SECRET-SN",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "manufacturer_key": "fixture-manufacturer-key",
            "binding_key": "fixture-binding-key",
        },
        options={"name": "Front Gate"},
    )
    runtime = MagicMock()
    runtime.bootstrap.lock_model = "B100"
    runtime.bootstrap.profile = "b100"
    runtime.state.available = True
    runtime.state.reachable = True
    runtime.use_advertisement_state_aliases = False
    runtime.request_active_scans = False
    runtime.supports_remote_lock = False
    runtime.supports_remote_unlock = True
    runtime.state.lock_state = 1
    runtime.state.battery_percent = 80.0
    runtime.state.voltage = 2.8
    runtime.state.last_error = "transport error at fixture-address"
    runtime.state.firmware_version = "1.0.0"
    runtime.state.board_model = 1
    runtime.state.opens_clockwise = False
    runtime.state.lock_events_regressions = 1
    runtime.state.last_lock_events_regression = (3208, 3204)
    runtime.state.held_advert_jammed = True
    runtime.connectivity_probe_interval = 0

    mock_config_entry.runtime_data = runtime

    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert diagnostics["runtime"]["lock_events_regressions"] == 1
    assert diagnostics["runtime"]["last_lock_events_regression"] == (3208, 3204)
    assert diagnostics["runtime"]["held_advert_jammed"] is True
    assert diagnostics["entry"]["lock_sn"] == "**REDACTED**"
    assert diagnostics["entry"]["mac_address"] == "**REDACTED**"
    assert diagnostics["entry"]["binding_key"] == "**REDACTED**"
    assert diagnostics["entry"]["manufacturer_key"] == "**REDACTED**"
    assert diagnostics["runtime"]["has_error"]
    assert diagnostics["runtime"]["use_advertisement_state_aliases"] is False
    assert diagnostics["runtime"]["request_active_scans"] is False
    assert diagnostics["runtime"]["supports_remote_lock"] is False
    assert diagnostics["runtime"]["supports_remote_unlock"] is True
    assert "fixture-address" not in str(diagnostics)
    assert diagnostics["options"]["name"] == "**REDACTED**"


async def test_device_diagnostics_include_device_metadata(
    hass: HomeAssistant,
) -> None:
    """Device diagnostics should wrap device metadata around entry diagnostics."""

    mock_config_entry = MockConfigEntry(
        domain="airbnk_ble",
        title="Front Gate",
        data={
            "lock_sn": "SECRET-SN",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "manufacturer_key": "fixture-manufacturer-key",
            "binding_key": "fixture-binding-key",
        },
        options={"name": "Front Gate"},
    )
    runtime = MagicMock()
    runtime.bootstrap.lock_model = "B100"
    runtime.bootstrap.profile = "b100"
    runtime.state.available = True
    runtime.state.reachable = True
    runtime.state.lock_state = 1
    runtime.state.battery_percent = 80.0
    runtime.state.voltage = 2.8
    runtime.state.last_error = "transport error at fixture-address"
    runtime.state.firmware_version = "1.0.0"
    runtime.state.board_model = 1
    runtime.state.opens_clockwise = False
    runtime.connectivity_probe_interval = 0
    mock_config_entry.runtime_data = runtime

    mock_config_entry.add_to_hass(hass)
    # The registry's public API is stable across Home Assistant releases,
    # unlike the DeviceEntry constructor's keyword arguments.
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={("airbnk_ble", "front-gate")},
        manufacturer="Airbnk",
        model="B100",
        name="Front Gate",
    )

    diagnostics = await async_get_device_diagnostics(hass, mock_config_entry, device)

    assert diagnostics["device"]["id"] == device.id
    assert diagnostics["device"]["model"] == "B100"
    assert diagnostics["config_entry"]["entry"]["lock_sn"] == "**REDACTED**"


async def test_failed_legacy_setup_redacts_bootstrap_without_runtime(hass):
    entry = MockConfigEntry(
        domain="airbnk_ble",
        data={"app_key": "fixture-key", "new_sninfo": "fixture-bootstrap"},
        options={"name": "fixture-serial", "binding_key": "fixture-key"},
    )
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["entry"] == dict.fromkeys(entry.data, "**REDACTED**")
    assert report["options"] == dict.fromkeys(entry.options, "**REDACTED**")
    assert "runtime" not in report
