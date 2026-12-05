"""Send tracked wall-panel reminders and publish delivery transitions."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import uuid4

from homeassistant.core import Context, Event, HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later
import voluptuous as vol

from .const import DOMAIN
from .device import ESPHOME_DOMAIN
from .panel_actions import resolve_native_panel, resolve_panel_entry
from .retained_reminders import FinishCallback, REMINDER_CLEANUP, REMINDER_DISPATCH

DELIVERY_EVENT = "espcontrol_notification"
MAX_PENDING = 64
NATIVE_EVENTS = {
    "esphome.notification_displayed": "displayed",
    "esphome.notification_acknowledged": "acknowledged",
    "esphome.notification_expired": "expired",
    "esphome.notification_blocked": "blocked",
    "esphome.notification_superseded": "superseded",
}


def utf8_text(max_bytes: int, *, required: bool = False):
    """Apply the same byte bounds as the firmware and exclude embedded NUL."""
    def validate(value: str) -> str:
        if "\0" in value or (required and not value.strip()):
            raise vol.Invalid("Expected text with no NUL characters")
        try:
            length = len(value.encode())
        except UnicodeEncodeError as err:
            raise vol.Invalid("Expected valid Unicode text") from err
        if length > max_bytes:
            raise vol.Invalid(f"Text must fit in {max_bytes} UTF-8 bytes")
        return value
    return vol.All(str, validate)


@dataclass
class Delivery:
    device_id: str
    native_id: str
    entry_id: str
    message_key: str
    context: Context
    finished: FinishCallback | None = None
    cancel: Callable[[], None] | None = None
    ready: bool = False
    displayed: bool = False
    early: list[str] = field(default_factory=list)


@callback
def async_register_reminders(hass: HomeAssistant) -> None:
    """Track live receipts for messages sent by the advanced action."""
    deliveries: dict[str, Delivery] = {}

    @callback
    def remove(token: str) -> None:
        delivery = deliveries.pop(token, None)
        if delivery is not None and delivery.cancel is not None:
            delivery.cancel()

    @callback
    def cleanup(entry_id: str) -> None:
        for token, delivery in tuple(deliveries.items()):
            if delivery.entry_id == entry_id:
                remove(token)

    @callback
    def publish(token: str, delivery: Delivery, status: str) -> None:
        if status == "displayed":
            if delivery.displayed:
                return
            delivery.displayed = True
            for older, pending in tuple(deliveries.items()):
                if older == token:
                    break
                if pending.ready and (pending.device_id, pending.message_key) == (
                    delivery.device_id, delivery.message_key
                ):
                    publish(older, pending, "superseded")
        elif status != "sent":
            remove(token)

        @callback
        def report() -> None:
            hass.bus.async_fire(DELIVERY_EVENT, {
                "device_id": delivery.device_id,
                "message_key": delivery.message_key,
                "delivery_id": token,
                "status": status,
            }, context=delivery.context)

        if status not in {"sent", "displayed"} and delivery.finished is not None:
            delivery.finished(status, report)
        else:
            report()

    @callback
    def receipt(event: Event) -> None:
        token = event.data.get("message_id")
        delivery = deliveries.get(token) if isinstance(token, str) else None
        if delivery is None or event.data.get("device_id") != delivery.native_id:
            return
        status = NATIVE_EVENTS[event.event_type]
        if delivery.ready:
            publish(token, delivery, status)
        elif not delivery.early or delivery.early == ["displayed"] and status != "displayed":
            delivery.early.append(status)

    for event_type in NATIVE_EVENTS:
        hass.bus.async_listen(event_type, receipt)

    async def dispatch(data: dict, context: Context, finished: FinishCallback | None = None) -> dict:
        device_id = data["device_id"]
        native_id, prefix = resolve_native_panel(hass, device_id)
        native_service = f"{prefix}_send_tracked_notification"
        if not hass.services.has_service(ESPHOME_DOMAIN, native_service):
            raise HomeAssistantError("This panel does not currently offer tracked notifications")
        if len(deliveries) >= MAX_PENDING:
            raise HomeAssistantError("Too many tracked notifications are waiting for a panel response")
        entry_id = resolve_panel_entry(hass, device_id).entry_id
        delivery = Delivery(device_id, native_id, entry_id, data["message_key"], context, finished)
        token = uuid4().hex
        deliveries[token] = delivery
        try:
            async with asyncio.timeout(10):
                await hass.services.async_call(
                    ESPHOME_DOMAIN, native_service,
                    {"title": data["title"], "message": data["message"], "message_id": token,
                     "timeout_sec": data["expires_in"], "wake": data["wake"]},
                    blocking=True, context=context,
                )
        except (Exception, asyncio.CancelledError):
            remove(token)
            raise

        if token not in deliveries:
            raise HomeAssistantError("The panel was unloaded before the reminder could be tracked")

        @callback
        def timed_out(_now) -> None:
            publish(token, delivery, "timed_out")

        # The native expiry event takes precedence. This grace period leaves
        # room for the panel's transport and the HA event loop to deliver it.
        delivery.cancel = async_call_later(hass, data["expires_in"] + 5, timed_out)
        delivery.ready = True
        publish(token, delivery, "sent")
        for status in delivery.early:
            if token in deliveries:
                publish(token, delivery, status)
        delivery.early.clear()
        return {"delivery_id": token, "status": "sent"}

    hass.data[REMINDER_DISPATCH] = dispatch
    hass.data[REMINDER_CLEANUP] = cleanup

    async def send(call: ServiceCall) -> dict:
        if call.data["retain"]:
            entry = resolve_panel_entry(hass, call.data["device_id"])
            revision = await entry.runtime_data.retained_reminders.async_enqueue(dict(call.data))
            return {"revision": revision, "status": "queued"}
        return await dispatch(dict(call.data), call.context)

    hass.services.async_register(
        DOMAIN, "send_panel_reminder", send,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Required("message_key"): vol.All(str, vol.Match(r"^[a-zA-Z0-9_-]{1,64}\Z")),
            vol.Required("message"): utf8_text(384, required=True),
            vol.Optional("title", default=""): utf8_text(96),
            vol.Optional("expires_in", default=60): vol.All(vol.Coerce(int), vol.Range(min=1, max=3600)),
            vol.Optional("wake", default=False): cv.boolean,
            vol.Optional("retain", default=False): cv.boolean,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
