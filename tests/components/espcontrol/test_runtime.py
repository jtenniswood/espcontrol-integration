"""Web health recovery is independent of native source availability."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.util import dt as dt_util
from tests.ha_helpers import (
    MockConfigEntry,
    async_fire_time_changed,
)

from test_mirror import add_native, add_source, copy_id
from test_mirror import panel as panel  # noqa: PLC0414 -- pytest fixture re-export

from custom_components.espcontrol.runtime import EspControlRuntime, _MAX_IDENTITY_BYTES
from custom_components.espcontrol.system_health import async_register


@pytest.fixture
def real_probe():
    return True


def _response(payload):
    async def chunks(size):
        body = json.dumps(payload).encode()
        for offset in range(0, len(body), size):
            yield body[offset : offset + size]

    return SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))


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
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"].total == 3
        urls.append(url)
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        yield _response(result)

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
        yield _response({"device_id": "panel"})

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
    replies = iter(
        [
            SimpleNamespace(status=401),
            _response({"friendly_name": "Panel"}),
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

        assert await runtime.async_probe()
        assert health()["web_auth_required_displays"] == 0
        assert runtime.identity == {"friendly_name": "Panel"}

        assert not await runtime.async_probe()
        assert health()["web_reachable_displays"] == 0
        assert health()["web_auth_required_displays"] == 0
        assert runtime.identity is None
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_slow_web_probe_does_not_block_native_setup_or_survive_unload(
    hass, panel, freezer
):
    source = add_source(hass, add_native(hass))
    hass.states.async_set(source.entity_id, "21")
    started = asyncio.Event()
    cancelled = asyncio.Event()
    calls = 0

    @asynccontextmanager
    async def get(_url, **_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        try:
            await asyncio.Event().wait()
            yield _response({})
        finally:
            cancelled.set()

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        async with asyncio.timeout(5):
            assert await hass.config_entries.async_setup(panel.entry_id)
            await started.wait()
        assert panel.runtime_data.web_available is None
        assert hass.states.get(copy_id(hass, panel, source)).state == "21"
        freezer.tick(61)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert calls == 1
        assert await hass.config_entries.async_unload(panel.entry_id)
        assert cancelled.is_set()


async def test_pending_refresh_preserves_previous_health_until_failure(hass, panel):
    refreshing = asyncio.Event()
    finish = asyncio.Event()
    first = True

    @asynccontextmanager
    async def get(_url, **_kwargs):
        nonlocal first
        if first:
            first = False
            yield SimpleNamespace(status=401)
            return
        refreshing.set()
        await finish.wait()
        raise TimeoutError

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        assert await hass.config_entries.async_setup(panel.entry_id)
        runtime = panel.runtime_data
        assert runtime.web_auth_required
        refresh = panel.async_create_background_task(hass, runtime.async_probe(), "test")
        await asyncio.wait_for(refreshing.wait(), timeout=5)
        assert runtime.web_available and runtime.web_auth_required
        finish.set()
        assert not await refresh
        assert not runtime.web_available and not runtime.web_auth_required
        assert await hass.config_entries.async_unload(panel.entry_id)


async def test_web_probe_limits_streamed_data_and_recovers(hass, panel):
    runtime = EspControlRuntime(hass, panel, "192.0.2.10", 80)

    async def oversized(size):
        yield b'{"name":"'
        for _ in range(_MAX_IDENTITY_BYTES // size):
            yield b"x" * size
        pytest.fail("The probe kept reading after the size limit")

    async def invalid(_size):
        yield b"not json"

    replies = iter(
        [
            _response({"name": "Kitchen"}),
            SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=oversized)),
            SimpleNamespace(status=302),
            SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=invalid)),
            _response({"name": "Kitchen"}),
        ]
    )

    @asynccontextmanager
    async def get(_url, **_kwargs):
        yield next(replies)

    with patch(
        "custom_components.espcontrol.runtime.async_get_clientsession",
        return_value=SimpleNamespace(get=get),
    ):
        assert await runtime.async_probe()
        for _ in range(3):
            assert not await runtime.async_probe()
            assert runtime.identity is None and not runtime.web_auth_required
        assert await runtime.async_probe()
        assert runtime.identity == {"name": "Kitchen"}
