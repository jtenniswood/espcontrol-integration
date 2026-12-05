"""Check the Home Assistant bindings in a saved panel layout without editing it."""

from collections import OrderedDict
from http import HTTPStatus
import json

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
import voluptuous as vol

from .const import CONF_BACKUP_PASSWORD, CONF_BACKUP_USERNAME, CONF_DEVICE_ID, DOMAIN
from .device import webserver_url

MAX_REFERENCE_BYTES = 2 * 1024 * 1024
RECENT_RENAME_LIMIT = 1024


async def _read_references(hass, entry):
    runtime = entry.runtime_data
    url = f"{webserver_url(runtime.host, runtime.web_port)}/api/v1/entity-references"
    username = entry.options.get(CONF_BACKUP_USERNAME)
    password = entry.options.get(CONF_BACKUP_PASSWORD)
    middleware = (DigestAuthMiddleware(username, password),) if username and password else ()
    try:
        async with async_get_clientsession(hass).get(
            url, timeout=ClientTimeout(total=20), allow_redirects=False, middlewares=middleware,
        ) as response:
            if response.status == HTTPStatus.UNAUTHORIZED:
                raise HomeAssistantError("Enter the panel's web credentials in EspControl settings")
            if response.status == HTTPStatus.NOT_FOUND:
                raise HomeAssistantError("This firmware does not support checking panel bindings")
            if response.status != HTTPStatus.OK:
                raise HomeAssistantError(f"The panel could not report bindings (HTTP {response.status})")
            content = bytearray()
            async for chunk in response.content.iter_chunked(32768):
                if len(content) + len(chunk) > MAX_REFERENCE_BYTES:
                    raise HomeAssistantError("The panel binding report is too large")
                content.extend(chunk)
        return json.loads(content)
    except (ClientError, TimeoutError, ValueError, RecursionError) as err:
        raise HomeAssistantError("The panel binding report could not be read") from err


def _reference_location(row):
    field = row.get("field")
    if field == "clock_bar":
        item = row.get("clock_item")
        if isinstance(item, str) and 0 < len(item) <= 24:
            return {"field": field, "clock_item": item}
    if field in ("entity", "sensor"):
        fields = ("page", "card", "slot")
        if all(type(row.get(key)) is int and 0 <= row[key] < 65535 for key in fields):
            return {**{key: row[key] for key in fields}, "field": field}
    raise HomeAssistantError("The panel returned an invalid binding location")


@callback
def async_register_binding_check(hass: HomeAssistant) -> None:
    """Register the read-only report and remember bounded, verifiable recent renames."""
    renames: OrderedDict[str, str] = OrderedDict()

    @callback
    def record_rename(event):
        data = event.data
        if (old := data.get("old_entity_id")) and (entry := er.async_get(hass).async_get(data["entity_id"])):
            renames[old] = entry.id
            renames.move_to_end(old)
            if len(renames) > RECENT_RENAME_LIMIT:
                renames.popitem(last=False)

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, record_rename)

    async def check(call: ServiceCall) -> dict:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        if device is None:
            raise HomeAssistantError("Choose a configured EspControl panel")
        entries = [
            entry for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if entry.entry_id in device.config_entries and
            (DOMAIN, entry.data[CONF_DEVICE_ID]) in device.identifiers
        ]
        if len(entries) != 1:
            raise HomeAssistantError("Choose a configured EspControl panel")
        report = await _read_references(hass, entries[0])
        if (not isinstance(report, dict) or report.get("version") != 1 or
                type(report.get("generation")) is not int or
                not isinstance(report.get("references"), list)):
            raise HomeAssistantError("The panel returned an unsupported binding report")
        registry = er.async_get(hass)
        issues = []
        for row in report["references"]:
            entity_id = row.get("entity_id") if isinstance(row, dict) else None
            if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
                raise HomeAssistantError("The panel returned an invalid entity reference")
            location = _reference_location(row)
            registered = registry.async_get(entity_id)
            state = hass.states.get(entity_id)
            if registered is not None and registered.disabled:
                reason = "disabled"
            elif state is None and registered is None:
                reason = "missing"
            elif state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                reason = "unavailable"
            else:
                continue
            issue = {**location, "entity_id": entity_id, "status": reason}
            if isinstance(label := row.get("label"), str) and len(label) <= 128:
                issue["label"] = label
            if reason == "missing" and (registry_id := renames.get(entity_id)):
                replacement = registry.async_get(registry_id)
                if replacement is not None and not replacement.disabled:
                    issue["suggested_entity_id"] = replacement.entity_id
            issues.append(issue)
        return {"generation": report["generation"], "checked": len(report["references"]), "issues": issues}

    async_register_admin_service(
        hass, DOMAIN, "check_panel_bindings", check,
        schema=vol.Schema({vol.Required("device_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
