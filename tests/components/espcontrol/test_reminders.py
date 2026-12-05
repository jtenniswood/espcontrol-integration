"""Panel route and distinct tracked reminder states across a real HA event bus."""
import asyncio
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from tests.ha_helpers import async_fire_time_changed
from test_panel_actions import add_panel, reset_mock_native_entries as reset_mock_native_entries


async def test_reminder_replaces_key_and_ignores_receipts_from_other_panels(hass, freezer):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "kitchen-node")
    registry = dr.async_get(hass)
    native = hass.config_entries.async_loaded_entries("espcontrol")[0].runtime_data.sources.device_id
    assert registry.async_get(native) is not None
    statuses = []
    @callback
    def record_status(event):
        statuses.append(event.data)

    hass.bus.async_listen("espcontrol_notification", record_status)

    async def simulated_panel(call):
        assert call.data["wake"] is False
        assert call.data["message"] == "Laundry finished 🌿"
        hass.bus.async_fire("esphome.notification_displayed", {
            "device_id": native, "message_id": call.data["message_id"],
        })
        await asyncio.sleep(0)

    hass.services.async_register("esphome", "kitchen_node_send_tracked_notification", simulated_panel)

    async def send():
        data = {"device_id": panel.id, "message_key": "laundry",
                "message": "Laundry finished 🌿", "expires_in": 30}
        response = await hass.services.async_call(
            "espcontrol", "send_panel_reminder", data, blocking=True, return_response=True,
        )
        await hass.async_block_till_done()
        return response["delivery_id"]

    first = await send()
    second = await send()
    assert first != second
    hass.bus.async_fire("esphome.notification_acknowledged", {
        "device_id": "different-panel", "message_id": second,
    })
    await hass.async_block_till_done()
    hass.bus.async_fire("esphome.notification_acknowledged", {
        "device_id": native, "message_id": second,
    })
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=36))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert [(event["delivery_id"], event["status"]) for event in statuses] == [
        (first, "sent"), (first, "displayed"), (second, "sent"),
        (first, "superseded"), (second, "displayed"), (second, "acknowledged"),
    ]
    assert all(event["message_key"] == "laundry" for event in statuses)
    third = await send()
    freezer.tick(timedelta(seconds=36))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert statuses[-1]["delivery_id"] == third
    assert statuses[-1]["status"] == "timed_out"
    fourth = await send()
    hass.bus.async_fire("esphome.notification_expired", {
        "device_id": native, "message_id": fourth,
    })
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=36))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert statuses[-1]["delivery_id"] == fourth
    assert statuses[-1]["status"] == "expired"
