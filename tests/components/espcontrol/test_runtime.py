"""Web health recovery is independent of native source availability."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.util import dt as dt_util
from tests.ha_helpers import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.espcontrol.runtime import EspControlRuntime
from custom_components.espcontrol.system_health import async_register


@pytest.fixture
def real_probe():
    return True


async def test_ipv6_probe_recovers_and_clears_stale_identity(hass):
    entry = MockConfigEntry(
        domain="espcontrol", data={"device_id": "panel", "host": "2001:db8::10"}
    )
    runtime = EspControlRuntime(hass, entry, "2001:db8::10", 8080)
    replies = [
        TimeoutError(),
        {"device_id": "panel"},
        ["invalid"],
        {"device_id": "panel"},
    ]
    urls = []

    @asynccontextmanager
    async def get(url, **kwargs):
        urls.append(url)
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        yield SimpleNamespace(status=200, json=AsyncMock(return_value=result))

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        assert not await runtime.async_probe()
        assert runtime.web_available is False
        assert await runtime.async_probe()
        assert runtime.identity == {"device_id": "panel"}
        assert not await runtime.async_probe()
        assert runtime.identity is None
        assert await runtime.async_probe()
    assert urls == ["http://[2001:db8::10]:8080/api/v1/identity"] * 4
    assert runtime.sources.device_id is None


async def test_offline_startup_recovers_on_timer_and_stops_on_unload(hass, freezer):
    entry = MockConfigEntry(
        domain="espcontrol",
        title="Panel",
        data={"device_id": "panel", "host": "192.0.2.10"},
    )
    entry.add_to_hass(hass)
    calls = []

    @asynccontextmanager
    async def get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise TimeoutError
        yield SimpleNamespace(
            status=200, json=AsyncMock(return_value={"device_id": "panel"})
        )

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.runtime_data.web_available is False
        freezer.tick(61)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert entry.runtime_data.web_available is True
        assert await hass.config_entries.async_unload(entry.entry_id)
        freezer.tick(61)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert len(calls) == 2


async def test_password_protected_panel_reports_reachable_and_requires_sign_in(hass):
    entry = MockConfigEntry(
        domain="espcontrol",
        title="Panel",
        data={"device_id": "panel", "host": "192.0.2.10"},
    )
    entry.add_to_hass(hass)
    identity = AsyncMock(return_value={"friendly_name": "Panel"})
    protected = AsyncMock()
    replies = iter(
        [
            SimpleNamespace(status=401, json=protected),
            SimpleNamespace(status=200, json=identity),
            TimeoutError(),
        ]
    )

    @asynccontextmanager
    async def get(_url, **_kwargs):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        yield reply

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = entry.runtime_data
        register = Mock()
        async_register(hass, register)
        health = register.async_register_info.call_args.args[0]

        assert health()["web_reachable_displays"] == 1
        assert health()["web_auth_required_displays"] == 1
        assert runtime.identity is None
        protected.assert_not_awaited()

        assert await runtime.async_probe()
        assert health()["web_auth_required_displays"] == 0
        assert runtime.identity == {"friendly_name": "Panel"}

        assert not await runtime.async_probe()
        assert health()["web_reachable_displays"] == 0
        assert health()["web_auth_required_displays"] == 0
        assert runtime.identity is None
        assert await hass.config_entries.async_unload(entry.entry_id)
