"""Common lifecycle for ADS TwinCAT entities."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.entity import Entity

from .const import STATE_KEY_STATE
from .hub import AdsHub


class AdsEntity(Entity):
    """Update values and availability on the Home Assistant event loop."""

    _attr_should_poll = False

    def __init__(self, ads_hub: AdsHub, name: str, ads_var: str | None) -> None:
        self._state_dict: dict[str, Any] = {STATE_KEY_STATE: None}
        self._ads_hub = ads_hub
        self._ads_var = ads_var
        self._attr_unique_id = ads_var
        self._attr_name = name
        self._subscriptions = []
        self._removed = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._removed = False
        self._ads_hub.add_connection_callback(self._connection_changed)

    def _connection_changed(self) -> None:
        if not self._ads_hub.connected:
            for key in self._state_dict:
                self._state_dict[key] = None
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._removed = True
        self._ads_hub.remove_connection_callback(self._connection_changed)
        for sub in self._subscriptions:
            await self.hass.async_add_executor_job(
                self._ads_hub.remove_device_notification, sub
            )
        self._subscriptions.clear()
        await super().async_will_remove_from_hass()

    async def async_initialize_device(
        self,
        ads_var: str,
        plctype: type,
        state_key: str = STATE_KEY_STATE,
        factor: int | None = None,
    ) -> None:
        """Attach a variable. The hub delivers an initial value and later updates."""

        def update(value):
            if self._removed:
                return
            if value is not None and factor:
                value /= factor
            self._state_dict[state_key] = value
            self.async_write_ha_state()

        sub = await self.hass.async_add_executor_job(
            self._ads_hub.add_device_notification, ads_var, plctype, update
        )
        self._subscriptions.append(sub)

    @property
    def available(self) -> bool:
        return self._ads_hub.connected and self._state_dict[STATE_KEY_STATE] is not None
