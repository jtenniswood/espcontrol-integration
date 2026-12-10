"""Exercise the public native action, including its firmware-facing schema."""

import json
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from test_mirror import MAC, add_native, add_source, copy_id
from test_mirror import panel as panel  # noqa: PLC0414 -- pytest fixture re-export
from tests.ha_helpers import MockConfigEntry

from custom_components.espcontrol import catalog
from custom_components.espcontrol.catalog_contract import (
    METADATA_FIELDS,
    PANEL_AREAS_FIELD,
    PANEL_ROOM_FIELD,
)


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


async def test_field_rules_cover_known_and_future_domains(hass, catalog_action):
    for entity_id in ("light.example", "switch.example", "future_domain.example"):
        hass.states.async_set(entity_id, "on")
    lights = await catalog_action(field="light")
    assert [row["entity_id"] for row in lights["entities"]] == ["light.example"]
    all_entities = await catalog_action(field="entity")
    assert {row["entity_id"] for row in all_entities["entities"]} == {
        "light.example",
        "switch.example",
        "future_domain.example",
    }


async def test_search_orders_ties_and_only_builds_the_requested_page(
    hass, catalog_action
):
    for suffix in ("d", "b", "c", "a"):
        hass.states.async_set(
            f"light.{suffix}",
            "on",
            {"friendly_name": "Straße" if suffix < "c" else "STRASSE"},
        )
    hass.states.async_set("sensor.a", "1", {"friendly_name": "Straße"})
    with patch.object(
        catalog, "_record_for_entity", wraps=catalog._record_for_entity
    ) as build:
        page = await catalog_action(field="light", query="Strasse", limit=2)
        assert build.call_count == 2
    assert [row["entity_id"] for row in page["entities"]] == ["light.a", "light.b"]
    assert page["next_cursor"] == 2
    second = await catalog_action(field="light", query="Strasse", limit=2, cursor=2)
    assert [row["entity_id"] for row in second["entities"]] == ["light.c", "light.d"]
    assert second["next_cursor"] is None
    hass.states.async_remove("light.a")
    fresh = await catalog_action(field="light", limit=2)
    assert [row["entity_id"] for row in fresh["entities"]] == ["light.b", "light.c"]


async def test_device_search_includes_only_matching_registry_entries(hass, catalog_action):
    native = add_native(hass)
    source = add_source(hass, native, "light", "kitchen")
    disabled = add_source(
        hass, native, "light", "disabled", disabled_by=er.RegistryEntryDisabler.USER
    )
    add_source(hass, native, "sensor", "temperature")
    add_source(hass, add_native(hass, "11:22:33:44:55:66"), "light", "hallway")
    hass.states.async_set("light.unregistered", "on")
    options = {"device_id": native[1].id, "field": "light"}
    page = await catalog_action(**options)
    assert [item["entity_id"] for item in page["entities"]] == [source.entity_id]
    page = await catalog_action(**options, include_disabled=True)
    assert [item["entity_id"] for item in page["entities"]] == [
        disabled.entity_id,
        source.entity_id,
    ]
    assert page["entities"][0]["disabled"] and not page["entities"][0]["available"]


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
