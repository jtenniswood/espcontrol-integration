"""Per-panel diagnostics that include only bounded, non-identifying values."""

import re

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from . import EspControlConfigEntry
from .const import CONF_DEVICE_ID, CONF_PROTOCOL, DOMAIN, PROTOCOL_VERSION
from .device import ESPHOME_DOMAIN
from .panel_actions import resolve_native_panel

_VERSION = r"v?\d{1,4}(?:\.\d{1,3}){2}(?:-?(?:dev|a|b|rc|alpha|beta|preview)\.?\d{0,4})?"
_FIRMWARE_VERSIONS = re.compile(
    rf"(?:(?P<panel>{_VERSION}) \(ESPHome (?P<esphome>{_VERSION})\)|(?P<legacy>{_VERSION}))"
)
_PANEL_ACTIONS = {
    "open_subpage": ("open_subpage", "request_open_subpage"),
    "open_control": ("open_modal", "request_open_modal"),
    "return_home": ("navigate", "request_return_home"),
    "list_pages": ("list_panel_pages",),
    "open_page_by_key": ("request_open_page",),
    "notify": ("send_quiet_notification",),
    "tracked_reminder": ("send_tracked_notification",),
}


def _read_panel_features(
    hass: HomeAssistant, config_entry: EspControlConfigEntry, native_id: str | None,
) -> tuple[dict[str, str | None] | None, dict[str, bool] | None]:
    """Report known version strings and live action registration without exposing the node name."""
    devices = dr.async_get(hass)
    native = devices.async_get(native_id) if native_id else None
    if native is None:
        return None, None
    match = _FIRMWARE_VERSIONS.fullmatch(native.sw_version or "")
    versions = {"panel": match["panel"], "esphome": match["esphome"] or match["legacy"]} if match else None
    companions = devices.async_get_devices(identifiers={(DOMAIN, config_entry.data[CONF_DEVICE_ID])})
    if len(companions) != 1:
        return versions, None
    try:
        _, prefix = resolve_native_panel(hass, companions[0].id)
    except HomeAssistantError:
        return versions, None
    return versions, {
        capability: any(hass.services.has_service(ESPHOME_DOMAIN, f"{prefix}_{name}") for name in names)
        for capability, names in _PANEL_ACTIONS.items()
    }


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
    versions, actions = _read_panel_features(hass, config_entry, runtime.sources.device_id)
    return {
        "home_assistant": HA_VERSION,
        "installed_firmware": versions,
        "registered_panel_actions": actions,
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
