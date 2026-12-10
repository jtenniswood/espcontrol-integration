"""Device-targeted wrappers around the panel's registered ESPHome UI actions."""

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import CONF_DEVICE_ID, DOMAIN
from .device import ESPHOME_DOMAIN

PAGE_LABEL = vol.All(str, vol.Strip, vol.Length(min=1, max=120))
# ESPHome persists the verified node name on its config entry in both supported HA versions.
ESPHOME_NODE_KEY = "device_name"

STATUS_MESSAGES = {
    "accepted": "The panel accepted the navigation request",
    "locked": "The panel screen is locked",
    "alarm_active": "The panel is displaying an active alarm",
    "unknown_page": "The requested page is not configured on this panel",
    "missing_control": "No configured card can open a control for that entity",
    "not_ready": "The panel display is not ready",
    "busy": "The panel is already handling a navigation request",
    "cancelled": "The panel cancelled the request before applying it",
    "unavailable": "The requested page or control could not be opened",
    "dispatched": "The ESPHome action was sent without a navigation result",
}


@callback
def resolve_panel_entry(hass: HomeAssistant, device_id: str) -> ConfigEntry:
    """Resolve a loaded companion device without requiring a live native link."""
    device = dr.async_get(hass).async_get(device_id)
    entries = [
        entry for entry in hass.config_entries.async_entries(DOMAIN)
        if device is not None
        and entry.entry_id == device.config_entry_id
        and (DOMAIN, entry.data[CONF_DEVICE_ID]) in device.identifiers
        and entry.state is ConfigEntryState.LOADED
    ]
    if len(entries) != 1:
        raise HomeAssistantError("Choose a configured EspControl panel")
    return entries[0]


@callback
def resolve_native_panel(hass: HomeAssistant, device_id: str) -> tuple[str, str]:
    """Return the matched ESPHome device ID and its verified action prefix."""
    entry = resolve_panel_entry(hass, device_id)
    native_id = entry.runtime_data.sources.device_id
    native = dr.async_get(hass).async_get(native_id) if native_id else None
    esphome_entries = hass.config_entries.async_loaded_entries(ESPHOME_DOMAIN)
    linked = [
        candidate for candidate in esphome_entries
        if native is not None and candidate.entry_id == native.config_entry_id
    ]
    if len(linked) != 1:
        raise HomeAssistantError("Connect this panel to ESPHome first")
    node = linked[0].data.get(ESPHOME_NODE_KEY)
    if not node:
        raise HomeAssistantError("Reload the panel's ESPHome integration to refresh its node name")
    prefix = node.replace("-", "_")
    if any(
        other is not linked[0]
        and other.data.get(ESPHOME_NODE_KEY, "").replace("-", "_") == prefix
        for other in esphome_entries
    ):
        raise HomeAssistantError("Multiple ESPHome devices have this action name")

    return native.id, prefix


@callback
def async_register_panel_actions(hass: HomeAssistant) -> None:
    """Register safe navigation actions that keep the original caller context."""

    async def dispatch(call: ServiceCall) -> dict | None:
        _, prefix = resolve_native_panel(hass, call.data["device_id"])
        data = {key: value for key, value in call.data.items() if key != "device_id"}
        checked = f"{prefix}_request_{call.service}"
        if hass.services.has_service(ESPHOME_DOMAIN, checked):
            if hass.services.supports_response(ESPHOME_DOMAIN, checked) is SupportsResponse.NONE:
                raise HomeAssistantError("The registered panel action does not support navigation results")
            response = await hass.services.async_call(
                ESPHOME_DOMAIN, checked, data, blocking=True,
                return_response=True, context=call.context,
            )
            status = response.get("status") if isinstance(response, dict) else None
            if (not isinstance(response, dict) or response.get("version") != 1
                    or not isinstance(status, str) or status == "dispatched"
                    or status not in STATUS_MESSAGES):
                raise HomeAssistantError("The panel returned an unsupported navigation result")
        else:
            action = call.service
            if action == "return_home":
                action, data = "navigate", {"target": "home"}
            native_action = f"{prefix}_{action}"
            if not hass.services.has_service(ESPHOME_DOMAIN, native_action):
                raise HomeAssistantError("The panel's ESPHome action is unavailable. Check its node name and connection")
            await hass.services.async_call(
                ESPHOME_DOMAIN, native_action, data, blocking=True, context=call.context,
            )
            status = "dispatched"

        message = STATUS_MESSAGES[status]
        if call.return_response:
            return {"status": status, "message": message}
        if status not in ("accepted", "dispatched"):
            raise HomeAssistantError(message)
        return None

    for action, fields in (
        ("open_subpage", {vol.Required("label"): PAGE_LABEL}),
        ("open_modal", {vol.Required("entity_id"): cv.entity_id}),
        ("return_home", {}),
    ):
        hass.services.async_register(
            DOMAIN, action, dispatch,
            schema=vol.Schema({vol.Required("device_id"): cv.string, **fields}),
            supports_response=SupportsResponse.OPTIONAL,
        )
