"""Verify device targeting uses the ESPHome node identity and caller context."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
import pytest
import voluptuous as vol
from tests.ha_helpers import MockConfigEntry

from custom_components.espcontrol.const import DOMAIN


@pytest.fixture(autouse=True)
def reset_mock_native_entries(hass):
    yield
    for entry in hass.config_entries.async_loaded_entries("esphome"):
        entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)


async def add_panel(hass, mac, node):
    native = MockConfigEntry(
        domain="esphome", title="Same display name",
        state=ConfigEntryState.LOADED, data={"device_name": node},
    )
    native.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=native.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, mac)},
        name="Same display name",
    )
    panel = MockConfigEntry(
        domain=DOMAIN, title="Same display name", unique_id=mac,
        version=1, minor_version=2,
        data={"device_id": mac, "host": "192.0.2.10"},
    )
    panel.add_to_hass(hass)
    assert await hass.config_entries.async_setup(panel.entry_id)
    device = registry.async_get_devices(identifiers={(DOMAIN, mac)})[0]
    return native, device


async def test_panel_actions_route_by_linked_identity(hass):
    first, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "first-node")
    _, other = await add_panel(hass, "aa:bb:cc:dd:ee:02", "second-node")
    calls = []

    async def native(call):
        calls.append((call.service, dict(call.data), call.context))

    for node in ("first_node", "second_node", "renamed_node"):
        for action in ("open_subpage", "open_modal", "navigate"):
            hass.services.async_register("esphome", f"{node}_{action}", native)

    context = Context()
    for action, data in (
        ("open_subpage", {"label": "Entrance"}),
        ("open_modal", {"entity_id": "light.hallway"}),
        ("return_home", {}),
    ):
        await hass.services.async_call(
            DOMAIN, action, {"device_id": panel.id, **data},
            blocking=True, context=context,
        )
    hass.config_entries.async_update_entry(first, data={"device_name": "renamed-node"})
    await hass.services.async_call(
        DOMAIN, "return_home", {"device_id": panel.id}, blocking=True,
    )
    assert [(name, data) for name, data, _ in calls] == [
        ("first_node_open_subpage", {"label": "Entrance"}),
        ("first_node_open_modal", {"entity_id": "light.hallway"}),
        ("first_node_navigate", {"target": "home"}),
        ("renamed_node_navigate", {"target": "home"}),
    ]
    assert calls[0][2] is context
    assert panel.id != other.id


async def test_missing_action_and_ambiguous_node_fail_visibly(hass):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "first-node")
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await hass.services.async_call(
            DOMAIN, "return_home", {"device_id": panel.id}, blocking=True,
        )
    await add_panel(hass, "aa:bb:cc:dd:ee:02", "first-node")
    with pytest.raises(HomeAssistantError, match="Multiple"):
        await hass.services.async_call(
            DOMAIN, "return_home", {"device_id": panel.id}, blocking=True,
        )


async def test_checked_navigation_prefers_response_without_replaying_legacy(hass):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "first-node")
    _, other = await add_panel(hass, "aa:bb:cc:dd:ee:02", "second-node")
    responses = iter([
        {"version": 1, "status": "unknown_page"},
        {"version": 1, "status": "accepted"},
        {"version": 1, "status": "locked"},
        {"version": 1, "status": "alarm_active"},
        {"version": 1, "status": "missing_control"},
        {"version": 1, "status": "cancelled"},
        {"version": 2, "status": "accepted"},
    ])
    calls = []

    async def checked(call):
        calls.append((call.service, dict(call.data), call.context, call.return_response))
        return next(responses)

    async def legacy(call):
        calls.append((call.service, dict(call.data), call.context, call.return_response))

    for name in ("request_open_subpage", "request_return_home", "request_open_modal"):
        hass.services.async_register(
            "esphome", f"first_node_{name}", checked,
            supports_response=SupportsResponse.OPTIONAL,
        )
    hass.services.async_register("esphome", "first_node_open_subpage", legacy)
    hass.services.async_register("esphome", "second_node_navigate", legacy)

    context = Context()

    async def call(action, data=None, *, device=panel, respond=True):
        return await hass.services.async_call(
            DOMAIN, action, {"device_id": device.id, **(data or {})}, blocking=True,
            context=context, return_response=respond,
        )

    folder = {"label": "Entrance"}
    assert await call("open_subpage", folder) == {
        "status": "unknown_page", "message": "The requested page is not configured on this panel",
    }
    assert (await call("open_subpage", folder))["status"] == "accepted"
    with pytest.raises(HomeAssistantError, match="locked"):
        await call("return_home", respond=False)
    assert (await call("return_home"))["status"] == "alarm_active"
    assert (await call("open_modal", {"entity_id": "light.ceiling"}))["status"] == "missing_control"
    assert (await call("open_subpage", folder))["status"] == "cancelled"
    with pytest.raises(HomeAssistantError, match="unsupported navigation result"):
        await call("open_subpage", folder)
    assert (await call("return_home", device=other))["status"] == "dispatched"
    assert calls[0] == ("first_node_request_open_subpage", folder, context, True)
    assert calls[-1] == ("second_node_navigate", {"target": "home"}, context, False)
    assert all(name != "first_node_open_subpage" for name, *_ in calls)


async def test_lists_one_panel_and_targets_the_selected_folder(hass):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "first-node")
    _, other = await add_panel(hass, "aa:bb:cc:dd:ee:02", "second-node")
    pages = [
        {"key": f"{slot}-abcdef0987654321", "path": f"Home / Rooms [slot {slot}]"}
        for slot in range(1, 13)
    ]
    nested = {"key": "12/2-fedcba1234567890", "path": "Home / Rooms [slot 12] / Nested"}
    calls = []

    async def listed(call):
        calls.append((call.service, dict(call.data), call.context))
        cursor = call.data["cursor"]
        if cursor == 0:
            return {"version": 1, "status": "ok", "pages": pages, "next_cursor": 12}
        if cursor == 12:
            return {"version": 1, "status": "ok", "pages": [nested], "next_cursor": None}
        return {"version": 1, "status": "ok", "pages": [nested, nested], "next_cursor": None}

    async def opened(call):
        calls.append((call.service, dict(call.data), call.context))
        return {"version": 1, "status": "accepted"}

    async def legacy(call):
        calls.append((call.service, dict(call.data), call.context))

    hass.services.async_register("esphome", "first_node_list_panel_pages", listed,
                                 supports_response=SupportsResponse.ONLY)
    hass.services.async_register("esphome", "first_node_request_open_page", opened,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register("esphome", "second_node_open_subpage", legacy)
    context = Context()

    async def call(action, data=None, *, device=panel):
        return await hass.services.async_call(
            DOMAIN, action, {"device_id": device.id, **(data or {})}, blocking=True,
            return_response=True, context=context,
        )

    first = await call("list_panel_pages")
    assert first == {"pages": pages, "next_cursor": 12}
    assert await call("list_panel_pages", {"cursor": first["next_cursor"]}) == {
        "pages": [nested], "next_cursor": None,
    }
    assert (await call("open_subpage", {"page_key": nested["key"]}))["status"] == "accepted"
    with pytest.raises(HomeAssistantError, match="unsupported page list"):
        await call("list_panel_pages", {"cursor": 99})
    with pytest.raises(HomeAssistantError, match="firmware to list"):
        await call("list_panel_pages", device=other)
    with pytest.raises(HomeAssistantError, match="firmware to open"):
        await call("open_subpage", {"page_key": nested["key"]}, device=other)
    with pytest.raises(HomeAssistantError, match="page label"):
        await call("open_subpage")
    with pytest.raises(vol.Invalid):
        await call("open_subpage", {"label": "Rooms", "page_key": nested["key"]})
    with pytest.raises(vol.Invalid):
        await call("open_subpage", {"page_key": "Rooms"})
    assert (await call("open_subpage", {"label": "Rooms"}, device=other))["status"] == "dispatched"
    assert calls == [
        ("first_node_list_panel_pages", {"cursor": 0}, context),
        ("first_node_list_panel_pages", {"cursor": 12}, context),
        ("first_node_request_open_page", {"page_key": nested["key"]}, context),
        ("first_node_list_panel_pages", {"cursor": 99}, context),
        ("second_node_open_subpage", {"label": "Rooms"}, context),
    ]
