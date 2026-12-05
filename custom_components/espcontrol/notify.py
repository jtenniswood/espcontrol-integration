"""Expose notification-capable EspControl panels as Home Assistant targets."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.const import EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_ID, DOMAIN
from .device import ESPHOME_DOMAIN, find_esphome_device, mac_from_entry

if TYPE_CHECKING:
    from aioesphomeapi import UserService
    from homeassistant.components.esphome.entry_data import RuntimeEntryData

    from . import EspControlConfigEntry

_NOTIFICATION_ACTION = "send_quiet_notification"
_NOTIFICATION_FIELDS = {"message", "title"}


def _notification_action(runtime: RuntimeEntryData | None) -> UserService | None:
    if runtime is None:
        return None
    return next(
        (
            action
            for action in runtime.services.values()
            if action.name == _NOTIFICATION_ACTION
            and {arg.name for arg in action.args} == _NOTIFICATION_FIELDS
        ),
        None,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EspControlConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add one target when the matching ESPHome entry advertises notifications."""
    if (mac := mac_from_entry(entry)) is None:
        return

    @callback
    def get_runtime() -> RuntimeEntryData | None:
        if device := find_esphome_device(hass, mac):
            native = hass.config_entries.async_get_entry(device.config_entry_id)
            return getattr(native, "runtime_data", None)
        return None

    native_runtime: RuntimeEntryData | None = None
    unsubscribe_native: Callable[[], None] | None = None
    target: EspControlNotify | None = None

    @callback
    def detach_native() -> None:
        nonlocal unsubscribe_native
        if unsubscribe_native is not None:
            unsubscribe_native()
            unsubscribe_native = None

    @callback
    def reconcile() -> None:
        nonlocal native_runtime, unsubscribe_native, target
        runtime = get_runtime()
        if runtime is not native_runtime:
            detach_native()
            native_runtime = runtime
            if runtime is not None:
                unsubscribe_native = runtime.async_subscribe_device_updated(reconcile)

        if target is not None:
            target.async_refresh()
        elif _notification_action(runtime) is not None:
            target = EspControlNotify(entry, get_runtime)
            async_add_entities([target])

    @callback
    def service_changed(event: Event) -> None:
        # ESPHome publishes its actions after notifying device subscribers.
        if event.data["domain"] == ESPHOME_DOMAIN and event.data["service"].endswith(
            f"_{_NOTIFICATION_ACTION}"
        ):
            reconcile()

    entry.async_on_unload(detach_native)
    for event_type in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED):
        entry.async_on_unload(hass.bus.async_listen(event_type, service_changed))
    entry.async_on_unload(entry.runtime_data.sources.async_subscribe(reconcile))


class EspControlNotify(NotifyEntity):
    """Deliver a text notification through the panel's native ESPHome session."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(
        self,
        entry: EspControlConfigEntry,
        get_runtime: Callable[[], RuntimeEntryData | None],
    ) -> None:
        device_id = entry.data[CONF_DEVICE_ID]
        self._attr_unique_id = f"{device_id}_notifications"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self._get_runtime = get_runtime
        self._added = False

    @property
    def available(self) -> bool:
        runtime = self._get_runtime()
        return (
            runtime is not None
            and runtime.available
            and _notification_action(runtime) is not None
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._added = True

    async def async_will_remove_from_hass(self) -> None:
        self._added = False
        await super().async_will_remove_from_hass()

    @callback
    def async_refresh(self) -> None:
        if self._added:
            self.async_write_ha_state()

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        title = title or ""
        if not message.strip(" \t\r\n\f\v") or len(message.encode()) > 384 or len(title.encode()) > 96:
            raise HomeAssistantError("Enter a message up to 384 UTF-8 bytes and an optional title up to 96 bytes")
        runtime = self._get_runtime()
        action = _notification_action(runtime)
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
            raise HomeAssistantError("Could not send the notification to the display") from err
