"""Entity helpers for Airbnk BLE."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.entity import Entity

from .device import AirbnkLockRuntime


class AirbnkBaseEntity(Entity):
    """Base entity shared by all AirBnk entities."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, runtime: AirbnkLockRuntime) -> None:
        self._runtime = runtime

    @property
    def device_info(self):
        """Return the device info for the shared Airbnk device."""

        return self._runtime.device_info

    async def async_added_to_hass(self) -> None:
        """Subscribe to runtime updates."""

        self.async_on_remove(self._runtime.register_callback(self.async_write_ha_state))
        await super().async_added_to_hass()


class AirbnkControlEntity(AirbnkBaseEntity):
    """Share availability and recovery indicators across lock and cover controls."""

    @property
    def _has_retained_state(self) -> bool:
        """A restart leaves a command counter even when the position is unknown."""

        return (
            self._runtime.state.lock_state is not None
            or self._runtime.state.held_advert_jammed
        )

    @property
    def available(self) -> bool:
        """Keep manual commands available while the last state is stale."""

        # Home Assistant skips unavailable entities when dispatching actions.
        return (
            self._has_retained_state
            or (not self._runtime.has_advertisement)
            or self._runtime.state.available
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Report command support and any unresolved or stale position."""

        attrs: dict[str, Any] = {
            "remote_lock_supported": self._runtime.supports_remote_lock,
            "remote_unlock_supported": self._runtime.supports_remote_unlock,
        }
        if self._runtime.state.held_advert_jammed:
            attrs["advert_jam_unconfirmed"] = True
        if self._has_retained_state and not self._runtime.state.available:
            attrs["state_is_stale"] = True
        return attrs
