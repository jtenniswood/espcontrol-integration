"""Per-panel diagnostics that include only bounded, non-identifying values."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant

from . import EspControlConfigEntry
from .const import CONF_PROTOCOL, PROTOCOL_VERSION


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: EspControlConfigEntry,
) -> dict[str, object]:
    """Report the web and native connection independently."""
    if config_entry.state is not ConfigEntryState.LOADED:
        return {"home_assistant": HA_VERSION, "entry_state": config_entry.state.value}
    runtime = config_entry.runtime_data
    protocol = config_entry.data.get(CONF_PROTOCOL)
    catalog_status = getattr(runtime, "catalog_check_status", None)
    checked_at = getattr(runtime, "catalog_checked_at", None)
    return {
        "home_assistant": HA_VERSION,
        "entry_state": config_entry.state.value,
        "discovery_protocol": PROTOCOL_VERSION if protocol == PROTOCOL_VERSION else None,
        "configurator": {
            "reachable": runtime.web_available,
            "requires_sign_in": getattr(runtime, "web_auth_required", None),
        },
        "esphome": {
            "device_linked": runtime.sources.device_id is not None,
            "available_sources": runtime.sources.available_sources,
        },
        # A running HA action alone does not establish panel-to-HA round-trip success.
        "entity_search": {
            "panel_round_trip_verified": catalog_status == "verified" if catalog_status else None,
            "status": catalog_status,
            "checked_at": checked_at.isoformat() if checked_at else None,
        },
    }
