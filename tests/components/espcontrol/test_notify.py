"""Exercise notification discovery and delivery through Home Assistant."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aioesphomeapi import (
    APIConnectionError,
    UserService,
    UserServiceArg,
    UserServiceArgType,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_report_event
from test_mirror import MAC, add_native
from tests.ha_helpers import MockConfigEntry

from custom_components.espcontrol.const import DOMAIN


@pytest.fixture(autouse=True)
def native_entries(hass):
    """Release simulated ESPHome entries before HA tries to unload real hardware."""
    yield
    for entry in hass.config_entries.async_entries("esphome"):
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


def add_panel(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        unique_id=MAC,
        data={"device_id": MAC, "host": "192.0.2.10"},
    )
    entry.add_to_hass(hass)
    return entry


class NativePanel:
    """Model ESPHome's action discovery and connection lifecycle."""

    def __init__(self, hass, mac=MAC, *, entry=None, name="native-panel"):
        self.hass = hass
        self.entry = entry or add_native(hass, mac)[0]
        self.device_info = SimpleNamespace(name=name, mac_address=mac.upper())
        self.entry.runtime_data = self
        self.available = True
        self.services = {}
        self.listeners = set()
        self.client = SimpleNamespace(execute_service=AsyncMock())
        self.entry.mock_state(hass, ConfigEntryState.LOADED)

    @callback
    def async_subscribe_device_updated(self, listener):
        self.listeners.add(listener)
        return lambda: self.listeners.remove(listener)

    def set_available(self, available):
        self.available = available
        for listener in tuple(self.listeners):
            listener()

    def advertise(
        self,
        name="send_quiet_notification",
        fields=("message", "title"),
        message_type=UserServiceArgType.STRING,
    ):
        action = UserService(
            name=name,
            key=len(self.services) + 1,
            args=[
                UserServiceArg(
                    name=field,
                    type=(
                        message_type if field == "message" else UserServiceArgType.STRING
                    ),
                )
                for field in fields
            ],
        )
        self.services[action.key] = action
        self.hass.services.async_register(
            "esphome", self.service_name(name), AsyncMock()
        )
        return action

    def service_name(self, name):
        return f"{self.device_info.name.replace('-', '_')}_{name}"

    def remove(self, action):
        del self.services[action.key]
        self.hass.services.async_remove("esphome", self.service_name(action.name))


async def send(hass, entity_id, message, **kwargs):
    await hass.services.async_call(
        "notify",
        "send_message",
        {"entity_id": entity_id, "message": message, **kwargs},
        blocking=True,
    )


async def test_device_target_sends_title_and_respects_panel_defaults(hass):
    native = NativePanel(hass)
    action = native.advertise()
    foreign = NativePanel(hass, "11:22:33:44:55:66")
    foreign.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    target = er.async_get(hass).async_get("notify.kitchen")
    assert target.config_entry_id == entry.entry_id
    assert (DOMAIN, MAC) in dr.async_get(hass).async_get(target.device_id).identifiers
    assert hass.states.get(target.entity_id).attributes["supported_features"] == 1

    await send(hass, target.entity_id, "Dinner is ready", title="Kitchen timer")
    native.client.execute_service.assert_awaited_once_with(
        action, {"message": "Dinner is ready", "title": "Kitchen timer"}
    )
    first_notification = hass.states.get(target.entity_id).state
    native.client.execute_service.reset_mock()
    await send(hass, target.entity_id, "No title")
    native.client.execute_service.assert_awaited_once_with(
        action, {"message": "No title", "title": ""}
    )
    assert hass.states.get(target.entity_id).state >= first_notification
    foreign.client.execute_service.assert_not_awaited()

    native.client.execute_service.reset_mock()
    for invalid in ("  ", "洗" * 129):
        with pytest.raises(HomeAssistantError, match="up to 384 UTF-8 bytes"):
            await send(hass, target.entity_id, invalid)
    with pytest.raises(HomeAssistantError, match="up to 96 bytes"):
        await send(hass, target.entity_id, "Laundry", title="a" * 97)
    native.client.execute_service.assert_not_awaited()

    native.client.execute_service.side_effect = APIConnectionError("offline")
    last_notification = hass.states.get(target.entity_id).state
    with pytest.raises(HomeAssistantError, match="Could not send"):
        await send(hass, target.entity_id, "This send failed")
    assert hass.states.get(target.entity_id).state == last_notification


async def test_target_tracks_late_action_and_connection_without_duplicate(hass):
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get("notify.kitchen") is None

    native = NativePanel(hass)
    legacy = native.advertise("send_notification", ("message", "title", "message_id"))
    await hass.async_block_till_done()
    assert registry.async_get("notify.kitchen") is None
    native.remove(legacy)
    incompatible = native.advertise(fields=("message",))
    await hass.async_block_till_done()
    assert registry.async_get("notify.kitchen") is None

    native.remove(incompatible)
    action = native.advertise()
    await hass.async_block_till_done()
    target = registry.async_get("notify.kitchen")
    assert target is not None

    native.set_available(False)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    await send(hass, target.entity_id, "Offline")
    native.client.execute_service.assert_not_awaited()

    native.set_available(True)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE
    native.remove(action)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE

    action = native.advertise()
    await hass.async_block_till_done()
    await send(hass, target.entity_id, "Back online")
    native.client.execute_service.assert_awaited_once_with(
        action, {"message": "Back online", "title": ""}
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not native.listeners
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(target.entity_id).id == target.id
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE


@pytest.mark.parametrize(
    ("fields", "message_type"),
    [
        (("message", "title"), UserServiceArgType.INT),
        (("message", "title", "title"), UserServiceArgType.STRING),
    ],
)
async def test_incompatible_action_is_not_a_target(hass, fields, message_type):
    native = NativePanel(hass)
    native.advertise(fields=fields, message_type=message_type)
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get("notify.kitchen") is None


async def test_native_reload_without_service_events_rebinds_target(hass):
    native = NativePanel(hass)
    action = native.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    target = er.async_get(hass).async_get("notify.kitchen")

    # ESPHome can unload without removing its services or notifying subscribers.
    native.entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    assert not native.listeners
    await send(hass, target.entity_id, "During unload")
    native.client.execute_service.assert_not_awaited()
    native.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)

    replacement = NativePanel(hass, entry=native.entry)
    replacement.services[action.key] = action
    replacement.set_available(True)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(target.entity_id).id == target.id
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE
    await send(hass, target.entity_id, "After reload")
    replacement.client.execute_service.assert_awaited_once_with(
        action, {"message": "After reload", "title": ""}
    )
    native.client.execute_service.assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not replacement.listeners
    replacement.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    replacement.entry.mock_state(hass, ConfigEntryState.LOADED)
    assert not replacement.listeners


async def test_unrelated_and_repeated_updates_do_not_republish_target(hass):
    native = NativePanel(hass)
    native.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reports = []

    @callback
    def record_report(event):
        reports.append(event)

    unsubscribe = async_track_state_report_event(hass, "notify.kitchen", record_report)
    try:
        other = NativePanel(hass, "11:22:33:44:55:66", name="hall-panel")
        for _ in range(10):
            other.remove(other.advertise())
            native.set_available(True)
        await hass.async_block_till_done()
        assert not reports, f"{len(reports)} redundant notification state reports"
    finally:
        unsubscribe()


async def test_live_panel_identity_is_checked_before_delivery(hass):
    native = NativePanel(hass)
    native.advertise()
    native.set_available(False)
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("notify.kitchen").state == STATE_UNAVAILABLE
    native.set_available(True)
    await hass.async_block_till_done()

    # A replacement session can report its MAC before registry events arrive.
    native.device_info.mac_address = "11:22:33:44:55:66"
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await send(hass, "notify.kitchen", "Private message")
    native.client.execute_service.assert_not_awaited()
    native.set_available(True)
    await hass.async_block_till_done()
    assert hass.states.get("notify.kitchen").state == STATE_UNAVAILABLE

    native.device_info.mac_address = MAC
    native.set_available(True)
    await hass.async_block_till_done()
    await send(hass, "notify.kitchen", "Reconnected")
    native.client.execute_service.assert_awaited_once()


async def test_native_device_removal_and_rediscovery(hass):
    original = NativePanel(hass)
    original.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    target = er.async_get(hass).async_get("notify.kitchen")

    dr.async_get(hass).async_remove_device(entry.runtime_data.sources.device_id)
    await hass.async_block_till_done()
    assert not original.listeners
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE

    replacement = NativePanel(hass, name="replacement")
    replacement.advertise()
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(target.entity_id).id == target.id
    original.set_available(False)
    await send(hass, target.entity_id, "New connection")
    replacement.client.execute_service.assert_awaited_once()
    original.client.execute_service.assert_not_awaited()
