"""Exercise the public native action, including its firmware-facing schema."""

import json

import pytest
import voluptuous as vol
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from tests.ha_helpers import MockConfigEntry

from test_mirror import MAC, add_native, add_source, copy_id, panel

from custom_components.espcontrol.catalog_contract import METADATA_FIELDS, PANEL_AREAS_FIELD, PANEL_ROOM_FIELD


@pytest.fixture
async def catalog_action(hass):
    assert await async_setup_component(hass, "espcontrol", {})

    async def call(**data):
        return await hass.services.async_call(
            "espcontrol", "search_entities", data, blocking=True, return_response=True
        )

    return call


async def test_public_action_paginates_safe_metadata(hass, catalog_action):
    for index in range(60):
        hass.states.async_set(
            f"light.test_{index:02}",
            "on",
            {
                "friendly_name": f"Light {index:02}",
                "brightness": 100,
                "camera_url": "https://private",
                "access_token": "secret",
            },
        )
    page = await catalog_action()
    assert page["protocol_version"] == 1
    assert len(page["entities"]) == 25
    assert page["next_cursor"] == 25
    assert all(set(record) == set(METADATA_FIELDS) for record in page["entities"])
    assert "secret" not in json.dumps(page) and "https://private" not in json.dumps(
        page
    )
    page = await catalog_action(cursor=25, limit=50)
    assert len(page["entities"]) == 35 and page["next_cursor"] is None


@pytest.mark.parametrize(
    "data",
    [
        {"limit": 0},
        {"limit": 51},
        {"cursor": -1},
        {"cursor": 10001},
        {"query": "x" * 121},
        {"field": "x" * 41},
        {"area": "x" * 121},
        {"device_id": "x" * 121},
        {"capabilities": ["x" * 81]},
        {"unknown": True},
    ],
)
async def test_public_action_rejects_invalid_requests(catalog_action, data):
    with pytest.raises(vol.Invalid):
        await catalog_action(**data)


@pytest.mark.parametrize(
    "capabilities", ["brightness, effect", ["brightness", "effect"]]
)
async def test_firmware_csv_and_ha_list_capabilities(
    hass, catalog_action, capabilities
):
    hass.states.async_set("light.full", "on", {"brightness": 1, "effect": "none"})
    hass.states.async_set("light.partial", "on", {"brightness": 1})
    page = await catalog_action(capabilities=capabilities, include_disabled="false")
    assert [record["entity_id"] for record in page["entities"]] == ["light.full"]


async def test_unknown_field_keeps_future_domains_selectable(hass, catalog_action):
    hass.states.async_set("future_domain.example", "ready")
    page = await catalog_action(field="future_field")
    assert page["entities"][0]["entity_id"] == "future_domain.example"


async def test_room_lookup_follows_live_device_assignment(hass, catalog_action):
    areas = ar.async_get(hass)
    devices = dr.async_get(hass)
    kitchen = areas.async_get_or_create("Kitchen")
    office = areas.async_get_or_create("Office")
    _, panel = add_native(hass)
    _, other_panel = add_native(hass, "22:33:44:55:66:77")
    devices.async_update_device(other_panel.id, area_id=office.id)

    async def lookup(mac=MAC):
        return await catalog_action(field=PANEL_ROOM_FIELD, device_id=mac)

    assert await lookup() == {
        "protocol_version": 1, "entities": [], "next_cursor": None, "panel_area": None,
    }
    companion = MockConfigEntry(domain="espcontrol")
    companion.add_to_hass(hass)
    companion_device = devices.async_get_or_create(
        config_entry_id=companion.entry_id, identifiers={("espcontrol", MAC)},
    )
    devices.async_update_device(companion_device.id, area_id=office.id)
    assert (await lookup())["panel_area"] == "Office"
    devices.async_update_device(panel.id, area_id=kitchen.id)
    assert (await lookup(MAC.replace(":", "").upper()))["panel_area"] == "Kitchen"
    areas.async_update(kitchen.id, name="Kitchen and dining")
    assert (await lookup())["panel_area"] == "Kitchen and dining"
    assert (await lookup("22:33:44:55:66:77"))["panel_area"] == "Office"
    assert (await lookup("invalid"))["panel_area"] is None


async def test_area_list_is_independent_of_entities_and_paginated(hass, catalog_action):
    areas = ar.async_get(hass)
    for name in ("Office", "Kitchen", "bathroom", "é" * 61):
        areas.async_get_or_create(name)
    hass.states.async_set("light.private", "on")

    assert await catalog_action(field=PANEL_AREAS_FIELD, limit=2) == {
        "protocol_version": 1, "entities": [], "next_cursor": 2,
        "areas": ["bathroom", "Kitchen"],
    }
    assert await catalog_action(field=PANEL_AREAS_FIELD, limit=2, cursor=2) == {
        "protocol_version": 1, "entities": [], "next_cursor": None, "areas": ["Office"],
    }
    assert (await catalog_action(field=PANEL_AREAS_FIELD, cursor=5))["areas"] == []


async def test_catalog_reports_only_verified_mirror_lineage(hass, panel, catalog_action):
    native = add_native(hass)
    source = add_source(hass, native)
    other = add_source(hass, add_native(hass, "22:33:44:55:66:77"), name="foreign")
    for entry in (source, other):
        hass.states.async_set(entry.entity_id, "21", {"friendly_name": "Temperature"})
    await hass.async_block_till_done()
    mirror = copy_id(hass, panel, source)
    assert mirror
    hass.states.async_set("sensor.fake_lineage", "21", {"source_entity_id": source.entity_id})

    async def sources():
        page = await catalog_action(field="sensor", limit=50)
        return {item["entity_id"]: item.get("mirror_source_entity_id") for item in page["entities"]}

    relationships = await sources()
    assert relationships[mirror] == source.entity_id
    assert relationships[source.entity_id] is None
    assert relationships["sensor.fake_lineage"] is None

    hass.states.async_set(mirror, "21", {"source_entity_id": other.entity_id})
    assert (await sources())[mirror] is None

    renamed = er.async_get(hass).async_update_entity(source.entity_id, new_entity_id="sensor.renamed")
    hass.states.async_set(renamed.entity_id, "25")
    await hass.async_block_till_done()
    assert (await sources())[mirror] == renamed.entity_id
