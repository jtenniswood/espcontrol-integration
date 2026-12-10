"""Check a real HA registry against a panel's compact reference response."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.exceptions import HomeAssistantError
from test_lifecycle import panel_entry

from custom_components.espcontrol.const import DOMAIN


async def test_binding_report_separates_missing_disabled_and_unavailable(
    hass, socket_enabled, aiohttp_server,
):
    registry = er.async_get(hass)
    original = registry.async_get_or_create("sensor", "test", "oven")
    old_id = original.entity_id
    disabled = registry.async_get_or_create(
        "sensor", "test", "disabled", disabled_by=er.RegistryEntryDisabler.USER,
    )
    absent = registry.async_get_or_create("sensor", "test", "absent")
    response = {
        "version": 1,
        "generation": 7,
        "page_paths": {"0": ["Home"], "2": ["Home", "Kitchen", "Heating"]},
        "references": [
            {"page": 0, "card": 1, "slot": 1, "field": "entity", "entity_id": old_id,
             "label": "Oven"},
            {"page": 2, "card": 8, "slot": 1, "field": "sensor",
             "entity_id": disabled.entity_id},
            {"field": "clock_bar", "clock_item": "outside", "entity_id": absent.entity_id},
            {"page": 0, "card": 2, "slot": 2, "field": "entity", "entity_id": "light.ok"},
        ],
    }

    reads = []

    async def references(request):
        reads.append(request.method)
        return web.json_response(response)

    app = web.Application()
    app.router.add_get("/api/v1/entity-references", references)
    server = await aiohttp_server(app)
    panel = panel_entry(hass, options={"host": "127.0.0.1", "web_port": server.port})
    assert await hass.config_entries.async_setup(panel.entry_id)
    device = dr.async_get(hass).async_get_devices(
        identifiers={(DOMAIN, panel.data["device_id"])}
    )[0]
    renamed = registry.async_update_entity(old_id, new_entity_id="sensor.kitchen_oven")
    hass.states.async_set("light.ok", "on")
    await hass.async_block_till_done()

    async def check():
        return await hass.services.async_call(
            DOMAIN, "check_panel_bindings", {"device_id": device.id},
            blocking=True, return_response=True,
        )

    result = await check()
    assert result["generation"] == 7
    assert result["checked"] == 4
    assert [row["status"] for row in result["issues"]] == ["missing", "disabled", "unavailable"]
    assert result["issues"][0]["suggested_entity_id"] == renamed.entity_id
    link = urlsplit(result["issues"][0]["review_url"])
    assert link.path == "/" and link.query == ""
    proposal = json.loads(parse_qs(link.fragment)["binding-repair"][0])
    assert {key: proposal[key] for key in (
        "generation", "page", "card", "slot", "field", "entity_id", "replacement",
    )} == {
        "generation": 7, "page": 0, "card": 1, "slot": 1, "field": "entity",
        "entity_id": old_id, "replacement": renamed.entity_id,
    }
    assert result["issues"][0]["label"] == "Oven"
    assert result["issues"][0]["path"] == "Home → Oven"
    assert result["issues"][1]["path"] == "Home → Kitchen → Heating → Card 1"
    assert result["issues"][2]["path"] == "Clock bar → outside"
    assert result["issues"][2]["clock_item"] == "outside"
    async def prepare(replacement, field="entity"):
        return await hass.services.async_call(
            DOMAIN, "prepare_panel_binding_repair", {
                "device_id": device.id, "card": 1, "field": field,
                "entity_id": old_id, "replacement": replacement,
            },
            blocking=True, return_response=True,
        )

    assert await prepare(renamed.entity_id) == {"review_url": result["issues"][0]["review_url"]}
    with pytest.raises(HomeAssistantError, match="existing, enabled"):
        await prepare(disabled.entity_id)
    with pytest.raises(HomeAssistantError, match="same type"):
        await prepare("light.ok")
    with pytest.raises(HomeAssistantError, match="saved binding changed"):
        await prepare(renamed.entity_id, field="sensor")
    assert reads == ["GET", "GET", "GET"]
    response["references"].append(
        {"page": 2, "card": 9, "slot": 2, "field": "action_state", "label": "Dinner", "entity_id": old_id}
    )
    action_state = (await check())["issues"][-1]
    assert action_state["path"] == "Home → Kitchen → Heating → Dinner"
    assert action_state["suggested_entity_id"] == renamed.entity_id
    assert "review_url" not in action_state
    response["page_paths"] = {"0": [42], "2": ["Home", "x" * 129]}
    assert all("path" not in item for item in (await check())["issues"][:2])
    del response["page_paths"]
    assert all("path" not in item for item in (await check())["issues"][:2])
    response["references"] = [{}]
    with pytest.raises(HomeAssistantError, match="invalid entity"):
        await check()
