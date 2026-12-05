"""Home Assistant actions for surveying installed panels and taking a snapshot."""

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .backup import BACKUP_ERRORS, backup_error_reason
from .const import CONF_DAILY_BACKUPS, CONF_DEVICE_ID, CONF_MODEL, DOMAIN


@callback
def async_register_inventory_actions(hass: HomeAssistant) -> None:
    """Expose only inventory metadata and keep manual backups administrator-only."""

    def matching_panels():
        registry = dr.async_get(hass)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            devices = registry.async_get_devices(identifiers={(DOMAIN, entry.data[CONF_DEVICE_ID])})
            if devices and entry.entry_id == devices[0].config_entry_id:
                yield entry, devices[0]

    async def list_panels(_call: ServiceCall) -> dict:
        devices = dr.async_get(hass)
        areas = ar.async_get(hass)
        panels = []
        for entry, device in matching_panels():
            runtime = entry.runtime_data
            native_id = runtime.sources.device_id
            native = devices.async_get(native_id) if native_id else None
            area_id = device.area_id or (native.area_id if native else None)
            area = areas.async_get_area(area_id) if area_id else None
            try:
                await runtime.backup.async_refresh()
            except OSError:
                last_backup = None
            else:
                last_backup = runtime.backup.last_backup
            panels.append({
                "device_id": device.id,
                "name": device.name_by_user or device.name or entry.title,
                "area": area.name if area else None,
                "profile": entry.data.get(CONF_MODEL) or (native.model if native else None),
                "firmware": native.sw_version if native else None,
                "configurator_reachable": runtime.web_available,
                "native_linked": native is not None,
                "available_native_entities": runtime.sources.available_sources,
                "native_entity_domains": sorted({source.domain for source in runtime.sources.sources.values()}),
                "daily_backups": bool(entry.options.get(CONF_DAILY_BACKUPS)),
                "last_backup": last_backup.isoformat() if last_backup else None,
            })
        return {"panels": sorted(panels, key=lambda panel: (panel["name"].casefold(), panel["device_id"]))}

    def backup_for(device_id):
        for entry, device in matching_panels():
            if device.id == device_id:
                return entry.runtime_data.backup
        raise HomeAssistantError("Choose a configured EspControl panel")

    async def backup_now(call: ServiceCall) -> dict:
        backup = backup_for(call.data["device_id"])
        try:
            return await backup.async_snapshot(force=True)
        except BACKUP_ERRORS as err:
            raise HomeAssistantError(f"Panel backup failed: {backup_error_reason(err)}") from None

    async def verify_backup(call: ServiceCall) -> dict:
        backup = backup_for(call.data["device_id"])
        try:
            return await backup.async_verify(call.data.get("date"))
        except BACKUP_ERRORS as err:
            raise HomeAssistantError(f"Could not verify the panel backup: {backup_error_reason(err)}") from None

    async_register_admin_service(hass, DOMAIN, "list_panels", list_panels, supports_response=SupportsResponse.ONLY)
    async_register_admin_service(
        hass, DOMAIN, "backup_panel_now", backup_now,
        schema=vol.Schema({vol.Required("device_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

    async_register_admin_service(
        hass, DOMAIN, "verify_panel_backup", verify_backup,
        schema=vol.Schema({vol.Required("device_id"): cv.string, vol.Optional("date"): cv.date}),
        supports_response=SupportsResponse.ONLY,
    )
