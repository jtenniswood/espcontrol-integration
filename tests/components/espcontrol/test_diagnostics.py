"""Panel diagnostics never dump registration data or raw endpoint responses."""

import json
from datetime import UTC, datetime

from homeassistant.helpers import device_registry as dr
from test_lifecycle import panel_entry
from test_panel_actions import add_panel, reset_mock_native_entries

from custom_components.espcontrol.diagnostics import async_get_config_entry_diagnostics


async def test_per_panel_diagnostics_are_redacted(hass):
    panel = panel_entry(hass, options={"private_setting": "secret"})
    assert await hass.config_entries.async_setup(panel.entry_id)
    runtime = panel.runtime_data
    runtime.identity = {"name": "Secret panel", "ip_address": "192.0.2.10"}
    runtime.web_available = True
    data = await async_get_config_entry_diagnostics(hass, panel)
    assert data["configurator"]["reachable"] is True
    assert data["esphome"]["device_linked"] is False
    assert data["installed_firmware"] is None
    assert data["registered_panel_actions"] is None
    assert data["entity_search"]["panel_round_trip_verified"] is None
    exported = json.dumps(data)
    for private in ("Secret panel", "192.0.2.10", "aa:bb:cc:dd:ee:ff", "secret"):
        assert private not in exported
    runtime.catalog_check_status = "verified"
    runtime.catalog_checked_at = datetime(2026, 12, 5, tzinfo=UTC)
    checked = await async_get_config_entry_diagnostics(hass, panel)
    assert checked["entity_search"] == {
        "panel_round_trip_verified": True,
        "status": "verified",
        "checked_at": "2026-12-05T00:00:00+00:00",
    }
    assert await hass.config_entries.async_unload(panel.entry_id)
    assert (await async_get_config_entry_diagnostics(hass, panel))["entry_state"] == "not_loaded"


async def test_diagnostics_report_only_actions_registered_to_the_linked_panel(hass):
    _, device = await add_panel(hass, "aa:bb:cc:dd:ee:01", "private-panel-one")
    await add_panel(hass, "aa:bb:cc:dd:ee:02", "private-panel-two")
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    native_id = entry.runtime_data.sources.device_id
    registry = dr.async_get(hass)
    registry.async_update_device(native_id, sw_version="v2.18.0 (ESPHome 2026.12.0b3)")

    async def action(_call):
        raise AssertionError("Diagnostics must not dispatch any panel action")

    hass.services.async_register("esphome", "private_panel_one_send_quiet_notification", action)
    hass.services.async_register("esphome", "private_panel_two_list_panel_pages", action)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["installed_firmware"] == {"panel": "v2.18.0", "esphome": "2026.12.0b3"}
    assert diagnostics["registered_panel_actions"]["notify"] is True
    assert diagnostics["registered_panel_actions"]["list_pages"] is False
    assert "private" not in json.dumps(diagnostics)

    registry.async_update_device(native_id, sw_version="2026.8.0")
    assert (await async_get_config_entry_diagnostics(hass, entry))["installed_firmware"] == {
        "panel": None, "esphome": "2026.8.0",
    }
    registry.async_update_device(native_id, sw_version="v2.18.0-private-room")
    await add_panel(hass, "aa:bb:cc:dd:ee:03", "private-panel-one")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["installed_firmware"] is None
    assert diagnostics["registered_panel_actions"] is None
