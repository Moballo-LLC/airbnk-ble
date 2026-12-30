"""Config flow tests for Airbnk BLE."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector

from custom_components.airbnk_ble import async_setup_entry
from custom_components.airbnk_ble.cloud_api import (
    AirbnkCloudError,
    AirbnkCloudLock,
    AirbnkCloudSession,
)
from custom_components.airbnk_ble.config_flow import _confirm_lock_schema
from custom_components.airbnk_ble.const import (
    CONF_LOCK_SN,
    CONF_MAC_ADDRESS,
    DOMAIN,
    MANUFACTURER_ID_AIRBNK,
)

from .common import build_advertisement_payload, build_bootstrap_fixture
from .ha_helpers import MockConfigEntry


@pytest.fixture(autouse=True)
async def mock_bluetooth_hardware(hass: HomeAssistant) -> AsyncIterator[None]:
    """Isolate hardware until scheduled entry setup has finished."""
    with (
        patch("homeassistant.components.bluetooth.async_setup", return_value=True),
        patch(
            "homeassistant.components.usb.USBDiscovery.async_setup", return_value=None
        ),
        patch("homeassistant.components.bluetooth.async_register_callback"),
        patch("homeassistant.components.bluetooth.async_track_unavailable"),
        patch(
            "homeassistant.components.bluetooth.async_last_service_info",
            return_value=None,
        ),
        patch(
            "homeassistant.components.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
    ):
        yield
        await hass.async_block_till_done()


async def test_manual_flow_creates_entry_without_raw_bootstrap_secrets(
    hass: HomeAssistant,
) -> None:
    """Manual setup should store only derived values."""

    fixture = build_bootstrap_fixture()

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_USER},
    )
    assert result["type"] == "menu"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"next_step_id": "manual"},
    )
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "lock_sn": fixture["lock_sn"],
            "new_sninfo": fixture["new_sninfo"],
            "app_key": "x" * 21,
        },
    )
    assert result["errors"] == {"base": "invalid_airbnk_bootstrap"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "name": "Front Gate",
            "lock_sn": fixture["lock_sn"],
            "new_sninfo": fixture["new_sninfo"],
            "app_key": fixture["app_key"],
        },
    )
    assert result["step_id"] == "confirm_lock"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "name": "Front Gate",
            "lock_icon": "mdi:mailbox-up-outline",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "reverse_commands": False,
            "supports_remote_lock": False,
            "supports_remote_unlock": True,
            "expose_cover": False,
            "retry_count": 3,
            "command_timeout": 15,
            "connectivity_probe_interval": 0,
            "unavailable_after": 60,
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    with (
        patch(
            "custom_components.airbnk_ble.AirbnkLockRuntime.async_start",
            side_effect=RuntimeError("simulated partial startup"),
        ),
        patch("custom_components.airbnk_ble.AirbnkLockRuntime.async_stop") as stop,
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        stop.assert_awaited_once_with()
    assert "app_key" not in result["data"]
    assert "new_sninfo" not in result["data"]
    assert "name" not in result["data"]
    assert result["options"]["name"] == "Front Gate"
    assert result["options"]["lock_icon"] == "mdi:mailbox-up-outline"
    assert result["options"]["supports_remote_unlock"] is True
    assert result["options"]["expose_cover"] is False
    assert result["options"]["request_active_scans"] is True


@pytest.mark.parametrize("model,override", [("M531", False), ("M530", True)])
async def test_setup_preserves_per_lock_decoding_override(
    hass: HomeAssistant, model: str, override: bool
) -> None:
    """Setup must persist either choice separately from motor direction."""
    fixture = build_bootstrap_fixture(lock_model=model, lock_sn=f"{model}LOCK00000001")
    flow = hass.config_entries.flow
    result = await flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    result = await flow.async_configure(
        result["flow_id"],
        {key: fixture[key] for key in ("lock_sn", "new_sninfo", "app_key")},
    )
    assert result["step_id"] == "confirm_lock"
    result = await flow.async_configure(
        result["flow_id"],
        {
            "name": "Test lock",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "use_advertisement_state_aliases": override,
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = result["result"]
    assert "use_advertisement_state_aliases" not in entry.data
    assert entry.options["use_advertisement_state_aliases"] is override
    assert entry.runtime_data.use_advertisement_state_aliases is override
    assert entry.runtime_data.reverse_commands is False
    assert entry.runtime_data.supports_remote_lock is (model == "M531")
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("override", [None, False, True])
async def test_refresh_preserves_decoding_preference_and_permissions(
    hass: HomeAssistant, override: bool | None
) -> None:
    """Refreshing keys should not turn a model default into a saved override."""
    fixture = build_bootstrap_fixture(lock_model="M531", lock_sn="M531LOCK00000001")
    key = "use_advertisement_state_aliases"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=fixture["lock_sn"],
        data={
            "lock_sn": fixture["lock_sn"],
            "lock_model": "M531",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "battery_profile": [
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
        },
        options={"request_active_scans": False}
        if override is None
        else {key: override, "request_active_scans": False},
    )
    entry.add_to_hass(hass)
    flow = hass.config_entries.flow
    result = await flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    for step in ("refresh_bootstrap", "manual_refresh"):
        result = await flow.async_configure(result["flow_id"], {"next_step_id": step})
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await flow.async_configure(
            result["flow_id"],
            {field: fixture[field] for field in ("new_sninfo", "app_key")},
        )
        await hass.async_block_till_done()
    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert entry.options["supports_remote_lock"] is False
    assert entry.options["request_active_scans"] is False
    if override is None:
        assert key not in entry.options
    else:
        assert entry.options[key] is override


async def test_cloud_flow_prefers_matching_discovered_lock(
    hass: HomeAssistant,
) -> None:
    """Cloud setup should auto-select the lock that matches discovery."""

    fixture = build_bootstrap_fixture()
    discovery = SimpleNamespace(
        address="AA:BB:CC:DD:EE:FF",
        manufacturer_data={
            0xBABA: build_advertisement_payload(serial_fragment=fixture["lock_sn"][:9])
        },
        rssi=-60,
    )

    fake_session = AirbnkCloudSession(
        email="user@example.com",
        user_id="user-id",
        token="token",
    )
    fake_lock = AirbnkCloudLock(
        serial_number=fixture["lock_sn"],
        device_name="Front Gate",
        lock_model=fixture["lock_model"],
        hardware_version="1",
        app_key=fixture["app_key"],
        new_sninfo=fixture["new_sninfo"],
    )

    with (
        patch(
            "homeassistant.config_entries.async_process_deps_reqs",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.async_discovered_service_info",
            return_value=[discovery],
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.AirbnkCloudClient.async_request_verification_code"
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.AirbnkCloudClient.async_authenticate",
            return_value=fake_session,
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.AirbnkCloudClient.async_get_locks",
            return_value=[fake_lock],
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.AirbnkCloudClient.async_get_battery_profile",
            return_value=None,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_BLUETOOTH},
            data=discovery,
        )
        assert result["type"] == "menu"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"next_step_id": "cloud"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "user@example.com"},
        )
        assert result["step_id"] == "cloud_verify"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"auth_code": "123456"},
        )
        assert result["step_id"] == "confirm_lock"
        assert result["description_placeholders"]["serial"] == fixture["lock_sn"]

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "name": "Front Gate",
                "discovered_address": "AA:BB:CC:DD:EE:FF",
                "mac_address": "",
                "reverse_commands": False,
                "supports_remote_lock": False,
                "supports_remote_unlock": True,
                "expose_cover": True,
                "request_active_scans": False,
                "retry_count": 3,
                "command_timeout": 15,
                "connectivity_probe_interval": 0,
                "unavailable_after": 60,
            },
        )
        assert result["type"] == "create_entry"
        assert result["data"][CONF_LOCK_SN] == fixture["lock_sn"]
        assert result["data"][CONF_MAC_ADDRESS] == "AA:BB:CC:DD:EE:FF"
        assert result["options"]["name"] == "Front Gate"
        assert result["options"]["expose_cover"] is True
        assert result["options"]["request_active_scans"] is False
        assert "request_active_scans" not in result["data"]


async def test_bluetooth_discovery_prefills_manual_setup(
    hass: HomeAssistant,
) -> None:
    """Bluetooth discovery should carry the detected lock into manual setup."""

    fixture = build_bootstrap_fixture()
    discovery = SimpleNamespace(
        address="AA:BB:CC:DD:EE:FF",
        manufacturer_data={
            0xBABA: build_advertisement_payload(serial_fragment=fixture["lock_sn"][:9])
        },
        rssi=-60,
    )

    with patch(
        "homeassistant.config_entries.async_process_deps_reqs",
        new=AsyncMock(return_value=None),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_BLUETOOTH},
            data=discovery,
        )
        assert result["type"] == "menu"
        assert result["step_id"] == "user"
        assert result["menu_options"] == ["cloud", "manual"]
        progress = hass.config_entries.flow.async_get(result["flow_id"])
        assert progress["context"]["title_placeholders"]["name"] == (
            f"Airbnk lock {fixture['lock_sn'][:9]}"
        )
        assert (
            progress["context"]["title_placeholders"]["serial_number"]
            == fixture["lock_sn"][:9]
        )
        assert progress["context"]["unique_id"] == "AA:BB:CC:DD:EE:FF"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"next_step_id": "manual"},
        )

        assert result["type"] == "form"
        assert result["step_id"] == "manual"
        lock_sn_field = next(
            field
            for field in result["data_schema"].schema
            if getattr(field, "schema", None) == "lock_sn"
        )
        assert lock_sn_field.default() == fixture["lock_sn"][:9]


async def test_cloud_flow_keeps_email_after_verification_code_request_failure(
    hass: HomeAssistant,
) -> None:
    """Cloud setup should preserve the typed email when code requests fail."""

    with (
        patch(
            "homeassistant.config_entries.async_process_deps_reqs",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.airbnk_ble.config_flow.AirbnkCloudClient.async_request_verification_code",
            side_effect=AirbnkCloudError("Update app"),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_USER},
        )
        assert result["type"] == "menu"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"next_step_id": "cloud"},
        )
        assert result["type"] == "form"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "user@example.com"},
        )
        assert result["type"] == "form"
        assert result["step_id"] == "cloud"
        assert result["errors"] == {"base": "code_request_failed"}
        email_field = next(
            field
            for field in result["data_schema"].schema
            if getattr(field, "schema", None) == CONF_EMAIL
        )
        assert email_field.default() == "user@example.com"


@pytest.mark.parametrize(
    "profile,aliases,remote_lock",
    [("b100", False, False), ("m531", True, True), ("m532", False, True)],
)
async def test_confirmation_uses_independent_model_defaults(
    profile, aliases, remote_lock
):
    schema = _confirm_lock_schema(
        user_input=None,
        candidates={},
        name="Test",
        profile_key=profile,
        preferred_address=None,
    )
    defaults = {
        field.schema: field.default()
        for field in schema.schema
        if field.schema
        in {
            "use_advertisement_state_aliases",
            "reverse_commands",
            "supports_remote_lock",
            "supports_remote_unlock",
        }
    }
    assert defaults == {
        "use_advertisement_state_aliases": aliases,
        "reverse_commands": False,
        "supports_remote_lock": remote_lock,
        "supports_remote_unlock": True,
    }


async def test_options_flow_updates_entry_options_without_touching_connection_data(
    hass: HomeAssistant,
) -> None:
    """Options updates should reload cleanly without touching connection data."""

    fixture = build_bootstrap_fixture()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Gate",
        data={
            "lock_sn": fixture["lock_sn"],
            "lock_model": fixture["lock_model"],
            "profile": "b100",
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "manufacturer_key": fixture["manufacturer_key"].hex(),
            "binding_key": fixture["binding_key"].hex(),
            "battery_profile": [
                {"voltage": 2.3, "percent": 0.0},
                {"voltage": 2.9, "percent": 100.0},
            ],
            "hardware_version": "",
        },
        options={
            "name": "Front Gate",
            "lock_icon": "mdi:mailbox-up-outline",
            "reverse_commands": False,
            "supports_remote_lock": False,
            "supports_remote_unlock": True,
            "expose_cover": False,
            "retry_count": 3,
            "command_timeout": 15,
            "connectivity_probe_interval": 0,
            "unavailable_after": 60,
        },
        unique_id=fixture["lock_sn"],
    )
    entry.add_to_hass(hass)

    runtime = SimpleNamespace(
        async_start=AsyncMock(),
        async_stop=MagicMock(),
    )

    with (
        patch(
            "custom_components.airbnk_ble.AirbnkLockRuntime",
            return_value=runtime,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch(
            "homeassistant.config_entries.async_process_deps_reqs",
            new=AsyncMock(return_value=None),
        ),
    ):
        assert await async_setup_entry(hass, entry) is True
        result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    lock_icon_field = next(
        field
        for field in result["data_schema"].schema
        if getattr(field, "schema", None) == "lock_icon"
    )
    assert lock_icon_field.default() == "mdi:mailbox-up-outline"
    assert isinstance(
        result["data_schema"].schema[lock_icon_field],
        selector.IconSelector,
    )
    assert not any(
        getattr(field, "schema", None) == "publish_diagnostic_entities"
        for field in result["data_schema"].schema
    )

    with (
        patch(
            "homeassistant.config_entries.async_process_deps_reqs",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "name": "Front Door",
                "lock_icon": "mdi:mailbox-up-outline",
                "reverse_commands": True,
                "use_advertisement_state_aliases": True,
                "supports_remote_lock": False,
                "supports_remote_unlock": True,
                "expose_cover": True,
                "retry_count": 5,
                "command_timeout": 20,
                "connectivity_probe_interval": 30,
                "unavailable_after": 120,
            },
        )

    assert result["type"] == "create_entry"
    assert entry.data["mac_address"] == "AA:BB:CC:DD:EE:FF"
    assert entry.options["name"] == "Front Door"
    assert entry.options["use_advertisement_state_aliases"] is True
    assert entry.options["lock_icon"] == "mdi:mailbox-up-outline"
    assert entry.options["supports_remote_unlock"] is True
    assert entry.options["expose_cover"] is True
    assert entry.options["retry_count"] == 5
    assert entry.title == "Front Door"


def test_manifest_bluetooth_matchers_cover_vendor_and_service_uuid() -> None:
    """Manifest discovery should use narrow vendor and advert-service matchers."""

    bluetooth_matchers = [matcher for matcher in _load_manifest()["bluetooth"]]

    assert bluetooth_matchers == [
        {
            "connectable": True,
            "manufacturer_id": MANUFACTURER_ID_AIRBNK,
        },
        {
            "connectable": True,
            "service_uuid": "0000abab-0000-1000-8000-00805f9b34fb",
        },
    ]
    assert {
        "connectable": True,
        "manufacturer_id": MANUFACTURER_ID_AIRBNK,
    } in bluetooth_matchers
    assert {
        "connectable": True,
        "service_uuid": "0000abab-0000-1000-8000-00805f9b34fb",
    } in bluetooth_matchers


def test_pyairbnk_requirement_matches_manifest_pin() -> None:
    """Keep the pip-visible pyairbnk pin aligned with the HA manifest."""

    root = Path(__file__).resolve().parents[1]
    manifest_requirement = next(
        requirement
        for requirement in _load_manifest()["requirements"]
        if requirement.startswith("pyairbnk==")
    )
    test_requirement = next(
        line.strip()
        for line in (root / "requirements_test_common.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith("pyairbnk==")
    )

    assert manifest_requirement == test_requirement


def _load_manifest() -> dict:
    """Load the integration manifest for metadata assertions."""

    import json

    manifest_path = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "airbnk_ble"
        / "manifest.json"
    )
    return json.loads(manifest_path.read_text(encoding="utf-8"))
