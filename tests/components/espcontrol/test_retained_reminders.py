"""Verify retained reminders across HA entry reload, reconnect and removal."""

from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError

from homeassistant.util import dt as dt_util
from tests.ha_helpers import async_fire_time_changed
from test_panel_actions import add_panel, reset_mock_native_entries as reset_mock_native_entries

from custom_components.espcontrol.retained_reminders import reminder_store


@pytest.fixture
def hass_storage():
    """Use real temporary files, including for the old HA storage test plugin."""
    return {}


@pytest.fixture
def hass_config_dir(tmp_path):
    return str(tmp_path)


async def test_retained_reminder_keeps_deadline_and_acknowledgement(hass, freezer):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "kitchen-node")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]
    native_id = entry.runtime_data.sources.device_id
    store = reminder_store(hass, entry)
    sent = []

    async def snapshot_queue():
        await hass.async_block_till_done(wait_background_tasks=True)
        return await store.async_load()

    async def send(key, lifetime, message):
        response = await hass.services.async_call(
            "espcontrol", "send_panel_reminder",
            {"device_id": panel.id, "message_key": key, "message": message,
             "retain": True, "expires_in": lifetime},
            blocking=True, return_response=True,
        )
        assert response["status"] == "queued"
        return response["revision"]

    expired = await send("old", 5, "Already outdated")
    original = await send("laundry", 60, "Old laundry")
    current = await send("laundry", 120, "Laundry finished")
    rows = await snapshot_queue()
    assert Path(store.path).stat().st_mode & 0o077 == 0
    assert {row["revision"] for row in rows} == {expired, current}
    assert original != current
    assert entry.runtime_data.retained_reminders.active is None

    async def panel_action(call):
        sent.append(dict(call.data))

    hass.services.async_register("esphome", "kitchen_node_send_tracked_notification", panel_action)
    freezer.tick(timedelta(seconds=12))
    assert await hass.config_entries.async_reload(entry.entry_id)

    async def ready(device_id):
        hass.bus.async_fire("esphome.notification_panel_ready", {"device_id": device_id})
        await snapshot_queue()

    await ready(native_id)
    assert len(sent) == 1
    assert sent[0]["message"] == "Laundry finished"
    assert sent[0]["timeout_sec"] <= 108
    assert sent[0]["wake"] is False
    await ready("wrong-native-id")
    assert len(sent) == 1

    freezer.tick(timedelta(seconds=4))
    await ready(native_id)
    assert len(sent) == 2
    assert sent[1]["timeout_sec"] < sent[0]["timeout_sec"]
    assert sent[1]["message_id"] != sent[0]["message_id"]

    hass.bus.async_fire("esphome.notification_acknowledged", {
        "device_id": native_id, "message_id": sent[1]["message_id"],
    })
    assert await snapshot_queue() is None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await ready(native_id)
    assert len(sent) == 2

    await send("later", 60, "Another reminder")
    assert await snapshot_queue()
    last = sent[-1]["message_id"]
    await hass.config_entries.async_remove(entry.entry_id)
    hass.bus.async_fire("esphome.notification_acknowledged", {
        "device_id": native_id, "message_id": last,
    })
    assert await snapshot_queue() is None


async def test_retained_reminders_do_not_replay_after_expiry(hass, freezer):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "kitchen-node")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]
    await hass.services.async_call(
        "espcontrol", "send_panel_reminder",
        {"device_id": panel.id, "message_key": "expire", "message": "Short-lived",
         "retain": True, "expires_in": 3},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    freezer.tick(timedelta(seconds=12))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await reminder_store(hass, entry).async_load() is None


async def test_retained_queue_has_a_fixed_limit_and_replaces_in_place(hass):
    _, panel = await add_panel(hass, "aa:bb:cc:dd:ee:01", "kitchen-node")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]

    async def queue(key, message):
        return await hass.services.async_call(
            "espcontrol", "send_panel_reminder",
            {"device_id": panel.id, "message_key": key, "message": message,
             "retain": True, "expires_in": 60},
            blocking=True, return_response=True,
        )

    for i in range(6):
        await queue(f"key{i}", f"Reminder {i}")
    with pytest.raises(HomeAssistantError, match="six retained reminders"):
        await queue("seventh", "Overflow")
    await queue("key0", "Updated")
    await hass.async_block_till_done(wait_background_tasks=True)
    rows = await reminder_store(hass, entry).async_load()
    assert len(rows) == 6
    assert rows[0]["message_key"] == "key0"
    assert rows[0]["message"] == "Updated"
