"""Panel diagnostics never dump registration data or raw endpoint responses."""

import json
from datetime import UTC, datetime

from test_lifecycle import panel_entry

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
