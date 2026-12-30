"""Diagnostics support for Airbnk BLE."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .const import (
    CONF_APP_KEY,
    CONF_BINDING_KEY,
    CONF_LOCK_SN,
    CONF_MAC_ADDRESS,
    CONF_MANUFACTURER_KEY,
    CONF_NEW_SNINFO,
)

_REDACT_CONFIG = {
    CONF_NAME,
    CONF_APP_KEY,
    CONF_BINDING_KEY,
    CONF_MAC_ADDRESS,
    CONF_MANUFACTURER_KEY,
    CONF_NEW_SNINFO,
    CONF_LOCK_SN,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""

    result = {
        "entry": async_redact_data(dict(entry.data), _REDACT_CONFIG),
        "options": async_redact_data(dict(entry.options), _REDACT_CONFIG),
    }
    if (runtime := getattr(entry, "runtime_data", None)) is not None:
        result["runtime"] = {
            "available": runtime.state.available,
            "reachable": runtime.state.reachable,
            "lock_model": runtime.bootstrap.lock_model,
            "profile": runtime.bootstrap.profile,
            "lock_state": runtime.state.lock_state,
            "use_advertisement_state_aliases": runtime.use_advertisement_state_aliases,
            "supports_remote_lock": runtime.supports_remote_lock,
            "supports_remote_unlock": runtime.supports_remote_unlock,
            "battery_percent": runtime.state.battery_percent,
            "voltage": runtime.state.voltage,
            "has_error": runtime.state.last_error != "ok",
            "firmware_version": runtime.state.firmware_version,
            "board_model": runtime.state.board_model,
            "opens_clockwise": runtime.state.opens_clockwise,
            "lock_events_regressions": runtime.state.lock_events_regressions,
            "last_lock_events_regression": (runtime.state.last_lock_events_regression),
            "held_advert_jammed": runtime.state.held_advert_jammed,
            "request_active_scans": runtime.request_active_scans,
            "connectivity_probe_interval": runtime.connectivity_probe_interval,
        }
    return result


async def async_get_device_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device: DeviceEntry,
) -> dict[str, Any]:
    """Return diagnostics for a device entry."""

    return {
        "device": {
            "id": device.id,
            "model": device.model,
            "manufacturer": device.manufacturer,
        },
        "config_entry": await async_get_config_entry_diagnostics(hass, entry),
    }
