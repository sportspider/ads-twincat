"""Connection and notification counters for HA's Download diagnostics action."""

from .const import DATA_ADS


async def async_get_config_entry_diagnostics(hass, entry):
    """Exclude config entry data, PLC addresses, symbol names and values."""
    hub = hass.data.get(DATA_ADS)
    if hub is None:
        return {"connected": False}
    return await hass.async_add_executor_job(hub.diagnostics)
