"""Expose notification-capable EspControl panels as Home Assistant targets."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_ID, DOMAIN
from .device import ESPHOME_DOMAIN

if TYPE_CHECKING:
    from aioesphomeapi import UserService
    from homeassistant.components.esphome.entry_data import RuntimeEntryData

    from . import EspControlConfigEntry

_NOTIFICATION_ACTION = "send_quiet_notification"
_NOTIFICATION_FIELDS = {"message", "title"}


def _notification_action(
    runtime: RuntimeEntryData | None, mac: str
) -> UserService | None:
    """Check the live panel as well as the registry before sending private text."""
    if (
        runtime is None
        or runtime.device_info is None
        or format_mac(runtime.device_info.mac_address) != mac
    ):
        return None
    for action in runtime.services.values():
        if action.name != _NOTIFICATION_ACTION:
            continue
        # ESPHome is optional. Its client library is installed with the native
        # integration and is only needed once a panel advertises this action.
        from aioesphomeapi import UserServiceArgType

        if (
            len(action.args) == len(_NOTIFICATION_FIELDS)
            and {arg.name for arg in action.args} == _NOTIFICATION_FIELDS
            and all(arg.type == UserServiceArgType.STRING for arg in action.args)
        ):
            return action
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EspControlConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add one target when the matching ESPHome entry advertises notifications."""
    tracker = entry.runtime_data.sources
    mac = tracker.mac
    if mac is None:
        return

    native: ConfigEntry | None = None
    runtime: RuntimeEntryData | None = None
    target: EspControlNotify | None = None
    service_name: str | None = None
    entry_listeners = ExitStack()
    session_listeners = ExitStack()

    @callback
    def get_runtime() -> RuntimeEntryData | None:
        if native is None or native.state is not ConfigEntryState.LOADED:
            return None
        return getattr(native, "runtime_data", None)

    @callback
    def refresh(_event: Event | None = None) -> None:
        nonlocal service_name, target
        info = runtime.device_info if runtime is not None else None
        service_name = (
            f"{info.name.replace('-', '_')}_{_NOTIFICATION_ACTION}".lower()
            if info is not None
            else None
        )
        action = _notification_action(runtime, mac)
        available = runtime is not None and runtime.available and action is not None
        if target is not None:
            target.async_set_available(available)
        elif action is not None:
            target = EspControlNotify(
                entry.data[CONF_DEVICE_ID], mac, get_runtime, available
            )
            async_add_entities([target])

    @callback
    def is_panel_action(data: dict[str, str]) -> bool:
        # ESPHome publishes actions after the device update. Use the service
        # name only to filter events, never to route a message.
        return data["domain"] == ESPHOME_DOMAIN and data["service"] == service_name

    @callback
    def bind_session() -> None:
        nonlocal runtime
        session_listeners.close()
        runtime = get_runtime()
        if runtime is not None:
            session_listeners.callback(runtime.async_subscribe_device_updated(refresh))
            for event_type in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED):
                session_listeners.callback(
                    hass.bus.async_listen(
                        event_type, refresh, event_filter=is_panel_action
                    )
                )
        refresh()

    @callback
    def bind_entry() -> None:
        nonlocal native
        # The shared tracker has already resolved the device by MAC. Entity
        # registry updates on that same panel need no further discovery.
        entry_id = tracker.native_entry_id
        current = hass.config_entries.async_get_entry(entry_id) if entry_id else None
        if current is native:
            return
        entry_listeners.close()
        native = current
        if native is not None:
            entry_listeners.callback(native.async_on_state_change(bind_session))
        bind_session()

    entry.async_on_unload(session_listeners.close)
    entry.async_on_unload(entry_listeners.close)
    entry.async_on_unload(tracker.async_subscribe(bind_entry))


class EspControlNotify(NotifyEntity):
    """Deliver a text notification through the panel's native ESPHome session."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(
        self,
        device_id: str,
        mac: str,
        get_runtime: Callable[[], RuntimeEntryData | None],
        available: bool,
    ) -> None:
        self._attr_unique_id = f"{device_id}_notifications"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self._attr_available = available
        self._mac = mac
        self._get_runtime = get_runtime
        self._added = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._added = True

    async def async_will_remove_from_hass(self) -> None:
        self._added = False
        await super().async_will_remove_from_hass()

    @callback
    def async_set_available(self, available: bool) -> None:
        """Publish only connection or capability changes."""
        if self._attr_available == available:
            return
        self._attr_available = available
        if self._added:
            self.async_write_ha_state()

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        title = title or ""
        if (
            not message.strip(" \t\r\n\f\v")
            or len(message.encode()) > 384
            or len(title.encode()) > 96
        ):
            raise HomeAssistantError(
                "Enter a message up to 384 UTF-8 bytes and an optional title up to 96 bytes"
            )
        runtime = self._get_runtime()
        action = _notification_action(runtime, self._mac)
        if runtime is None or not runtime.available or action is None:
            raise HomeAssistantError("The display is unavailable for notifications")

        # ESPHome owns this connection. Dispatch the action advertised by this
        # panel, even when multiple panels have the same name in Home Assistant.
        from aioesphomeapi import APIConnectionError

        try:
            await runtime.client.execute_service(
                action, {"message": message, "title": title}
            )
        except APIConnectionError as err:
            raise HomeAssistantError(
                "Could not send the notification to the display"
            ) from err
