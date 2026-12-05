"""Exercise notification discovery and delivery through Home Assistant."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from aioesphomeapi import (
    APIConnectionError,
    UserService,
    UserServiceArg,
    UserServiceArgType,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from tests.ha_helpers import MockConfigEntry
import pytest

from custom_components.espcontrol.const import DOMAIN
from test_mirror import MAC, add_native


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

    def __init__(self, hass, mac=MAC):
        self.hass = hass
        self.entry, _device = add_native(hass, mac)
        self.entry.runtime_data = self
        self.available = True
        self.services = {}
        self.listeners = set()
        self.client = SimpleNamespace(execute_service=AsyncMock())

    @callback
    def async_subscribe_device_updated(self, listener):
        self.listeners.add(listener)
        return lambda: self.listeners.remove(listener)

    def set_available(self, available):
        self.available = available
        for listener in tuple(self.listeners):
            listener()

    def advertise(
        self, name="send_quiet_notification", fields=("message", "title")
    ):
        action = UserService(
            name=name,
            key=len(self.services) + 1,
            args=[
                UserServiceArg(name=field, type=UserServiceArgType.STRING)
                for field in fields
            ],
        )
        self.services[action.key] = action
        self.hass.services.async_register("esphome", f"native_panel_{name}", AsyncMock())
        return action

    def remove(self, action):
        del self.services[action.key]
        self.hass.services.async_remove("esphome", f"native_panel_{action.name}")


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
