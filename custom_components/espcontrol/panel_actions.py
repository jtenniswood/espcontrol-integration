"""Device-targeted wrappers around the panel's registered ESPHome UI actions."""

import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import CONF_DEVICE_ID, DOMAIN
from .device import ESPHOME_DOMAIN

PAGE_LABEL = vol.All(str, vol.Strip, vol.Length(min=1, max=120))
SLOT = r"(?:[1-9]|[12][0-9]|3[0-2])"
PAGE_KEY = re.compile(rf"{SLOT}(?:/{SLOT})?-[0-9a-f]{{16}}")
MAX_PAGE_CURSOR = 1024
PAGE_BATCH_SIZE = 12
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
        if call.service == "list_panel_pages":
            action = f"{prefix}_list_panel_pages"
            if (not hass.services.has_service(ESPHOME_DOMAIN, action)
                    or hass.services.supports_response(ESPHOME_DOMAIN, action) is SupportsResponse.NONE):
                raise HomeAssistantError("Update the panel firmware to list its configured pages")
            response = await hass.services.async_call(
                ESPHOME_DOMAIN, action, data, blocking=True,
                return_response=True, context=call.context,
            )
            return _validated_page_list(response, data["cursor"])

        exact_page = call.service == "open_subpage" and "page_key" in data
        if call.service == "open_subpage" and not exact_page and "label" not in data:
            raise HomeAssistantError("Enter a page label or choose a page key")
        checked = f"{prefix}_request_{'open_page' if exact_page else call.service}"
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
            if exact_page:
                raise HomeAssistantError("Update the panel firmware to open an exact page by key")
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
        ("open_subpage", {
            vol.Exclusive("label", "page"): PAGE_LABEL,
            vol.Exclusive("page_key", "page"): vol.All(str, vol.Match(PAGE_KEY.pattern + r"\Z")),
        }),
        ("open_modal", {vol.Required("entity_id"): cv.entity_id}),
        ("return_home", {}),
    ):
        hass.services.async_register(
            DOMAIN, action, dispatch,
            schema=vol.Schema({vol.Required("device_id"): cv.string, **fields}),
            supports_response=SupportsResponse.OPTIONAL,
        )

    hass.services.async_register(
        DOMAIN, "list_panel_pages", dispatch,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Optional("cursor", default=0): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=MAX_PAGE_CURSOR),
            ),
        }),
        supports_response=SupportsResponse.ONLY,
    )


def _validated_page_list(response: object, cursor: int) -> dict:
    invalid = "The panel returned an unsupported page list"
    if not isinstance(response, dict) or type(response.get("version")) is not int or response["version"] != 1:
        raise HomeAssistantError(invalid)
    if response.get("status") == "not_ready":
        raise HomeAssistantError("The panel layout is not ready. Try again after it has started")
    if response.get("status") != "ok" or "next_cursor" not in response:
        raise HomeAssistantError(invalid)
    pages = response.get("pages")
    following = response["next_cursor"]
    if not isinstance(pages, list) or len(pages) > PAGE_BATCH_SIZE:
        raise HomeAssistantError(invalid)
    if following is not None and (
        type(following) is not int or len(pages) != PAGE_BATCH_SIZE
        or following != cursor + len(pages) or following > MAX_PAGE_CURSOR
    ):
        raise HomeAssistantError(invalid)
    found = []
    keys = set()
    for page in pages:
        if not isinstance(page, dict):
            raise HomeAssistantError(invalid)
        key, path = page.get("key"), page.get("path")
        if (not isinstance(key, str) or not PAGE_KEY.fullmatch(key) or key in keys
                or not isinstance(path, str) or not path or len(path.encode()) > 255):
            raise HomeAssistantError(invalid)
        keys.add(key)
        found.append({"key": key, "path": path})
    return {"pages": found, "next_cursor": following}
