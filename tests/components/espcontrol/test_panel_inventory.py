"""Check manual backup and panel inventory with real registry and HTTP I/O."""

from hashlib import sha256
import json

from aiohttp import web
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from tests.ha_helpers import MockConfigEntry
import pytest

from test_daily_backups import export
from test_lifecycle import panel_entry
from test_mirror import add_native

from custom_components.espcontrol.const import DOMAIN


async def test_inventory_and_manual_backup_round_trip(
    hass, tmp_path, socket_enabled, aiohttp_server,
):
    requests = []
    raw = export(3)
    failed = False

    async def respond(request):
        requests.append(request.path)
        return web.Response(body=b"busy" if failed else raw, status=503 if failed else 200)

    app = web.Application()
    app.router.add_get("/api/v1/backup", respond)
    server = await aiohttp_server(app)
    hass.config.config_dir = str(tmp_path)
    _, native = add_native(hass)
    devices = dr.async_get(hass)
    devices.async_update_device(native.id, model="4-inch P4", sw_version="v2.18.0")
    entry = panel_entry(hass, options={"host": "127.0.0.1", "web_port": server.port})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    device = devices.async_get_devices(identifiers={(DOMAIN, entry.data["device_id"])})[0]
    devices.async_update_device(device.id, name_by_user="Kitchen panel")
    registry = er.async_get(hass)
    sensor_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.data['device_id']}_last_panel_backup",
    )
    assert hass.states.get(sensor_id).state == "unknown"

    async def call(action, data=None, context=None):
        return await hass.services.async_call(
            DOMAIN, action, data or {}, blocking=True, return_response=True, context=context,
        )

    assert (await call("list_panels"))["panels"][0]["last_backup"] is None
    assert len(requests) == 0
    with pytest.raises(Unauthorized):
        await call("backup_panel_now", {"device_id": device.id}, Context(user_id="no-such-user"))
    saved = await call("backup_panel_now", {"device_id": device.id})
    assert saved["format_version"] == 3
    assert saved["sha256"] == sha256(raw).hexdigest()
    path = tmp_path / "espcontrol_backups" / entry.entry_id / saved["file"]
    assert path.read_bytes() == raw
    with pytest.raises(Unauthorized):
        await call("verify_panel_backup", {"device_id": device.id}, Context(user_id="no-such-user"))
    assert await call("verify_panel_backup", {"device_id": device.id}) == {
        "file": saved["file"], "status": "verified", "format_version": 3,
        "document_version": 2, "sha256": saved["sha256"],
    }
    assert await call("verify_panel_backup", {"device_id": device.id, "date": path.stem}) == {
        "file": saved["file"], "status": "verified", "format_version": 3,
        "document_version": 2, "sha256": saved["sha256"],
    }
    with pytest.raises(HomeAssistantError, match="No saved panel backup"):
        await call("verify_panel_backup", {"device_id": device.id, "date": "2020-01-01"})
    failed = True
    with pytest.raises(HomeAssistantError, match="HTTP 503"):
        await call("backup_panel_now", {"device_id": device.id})
    assert path.read_bytes() == raw
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    second = MockConfigEntry(domain=DOMAIN, title="Bedroom panel", unique_id="bedroom",
                             data={"device_id": "bedroom", "host": "192.0.2.44"})
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()
    bedroom, record = (await call("list_panels"))["panels"]
    with pytest.raises(HomeAssistantError, match="no saved panel backups"):
        await call("verify_panel_backup", {"device_id": bedroom["device_id"]})
    assert bedroom["name"] == "Bedroom panel"
    assert bedroom["firmware"] is None
    assert bedroom["last_backup"] is None
    assert record["name"] == "Kitchen panel"
    assert record["firmware"] == "v2.18.0"
    assert record["profile"] == "4-inch P4"
    assert record["last_backup"] == hass.states.get(sensor_id).state
    assert record["daily_backups"] is False
    assert "127.0.0.1" not in json.dumps(record)
    assert len(requests) == 2
