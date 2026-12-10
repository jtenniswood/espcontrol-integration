"""A panel test must observe its unique query on the local instance."""

from aiohttp import web
from homeassistant.helpers import device_registry as dr
import pytest

from test_lifecycle import panel_entry

from custom_components.espcontrol import catalog_check
from custom_components.espcontrol.const import DOMAIN


@pytest.mark.parametrize(("mode", "expected"), [
    ("local", "verified"),
    ("different", "different_instance"),
    ("old", "unsupported_firmware"),
    ("protected", "web_auth_required"),
    ("busy", "panel_busy"),
    ("incompatible", "incompatible_protocol"),
    ("invalid", "invalid_response"),
    ("timeout", "timed_out"),
])
async def test_panel_search_check(hass, socket_enabled, aiohttp_server, monkeypatch, mode, expected):
    polls = []
    query = None
    monkeypatch.setattr(catalog_check, "POLL_DELAY", 0)

    async def panel(request):
        nonlocal query
        if mode == "old":
            return web.Response(status=404)
        if mode == "protected":
            return web.Response(status=401)
        if mode == "busy":
            return web.Response(status=429)
        if "query" in request.query:
            assert request.query["limit"] == "1"
            query = request.query["query"]
            assert query.startswith("espcontrol-search-check-")
            # Exercise the old firmware adapter's nonstandard pending HTTP status.
            return web.json_response({"status": "pending", "request_id": 42}, status=500)
        polls.append(request.query["request_id"])
        if mode == "timeout":
            return web.Response(status=504)
        if mode == "invalid":
            return web.json_response({"status": "pending", "request_id": 10})
        if mode == "local":
            response = await hass.services.async_call(
                DOMAIN, "search_entities", {"query": query, "limit": 1},
                blocking=True, return_response=True,
            )
        else:
            response = {"protocol_version": 42 if mode == "incompatible" else 1,
                        "entities": [], "next_cursor": None}
        return web.json_response(response)

    app = web.Application()
    app.router.add_get("/api/v1/ha/entities/search", panel)
    server = await aiohttp_server(app)
    entry = panel_entry(hass, options={"host": "127.0.0.1", "web_port": server.port})
    assert await hass.config_entries.async_setup(entry.entry_id)
    device = dr.async_get(hass).async_get_devices(identifiers={(DOMAIN, entry.data["device_id"])})[0]
    result = await hass.services.async_call(
        DOMAIN, "test_entity_search", {"device_id": device.id},
        blocking=True, return_response=True,
    )
    assert result["status"] == expected
    assert result["esphome_device_linked"] is False
    assert entry.runtime_data.catalog_check_status == expected
    assert query is None or query not in str(result)
    if mode not in ("old", "busy", "protected"):
        assert polls == ["42"]
