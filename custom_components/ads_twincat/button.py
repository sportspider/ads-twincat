"""One-shot blind calibration commands. PLC clears each pulse."""

from __future__ import annotations

import pyads
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .const import DATA_ADS
from .entity import AdsEntity


async def async_setup_entry(hass, entry, async_add_entities):
    """Offer group controls only for the complete set of eight covers."""
    hub = hass.data[DATA_ADS]
    buttons = [
        CalibrationButton(hub, f"Kalibruj {name}", f"{prefix}_Calibrate")
        for prefix, name in hub.calibration_covers.items()
    ]
    if len(buttons) == 8:
        buttons.extend([
            CalibrationButton(hub, "Kalibruj wszystkie żaluzje", "GVL_Blinds_Control.bCalibrateAll"),
            CalibrationButton(hub, "Stop wszystkie żaluzje", "GVL_Blinds_Control.bStopAll", "mdi:stop"),
        ])
    if buttons:
        async_add_entities(buttons)


class CalibrationButton(AdsEntity, ButtonEntity):
    """Never replay a press after reconnecting."""

    def __init__(self, hub, name, symbol, icon="mdi:blinds-open"):
        super().__init__(hub, name, symbol)
        self._attr_icon = icon

    @property
    def available(self):
        return self._ads_hub.connected

    def press(self):
        if not self._ads_hub.write_by_name(self._ads_var, True, pyads.PLCTYPE_BOOL):
            raise HomeAssistantError(f"ADS write failed for {self._ads_var}")
