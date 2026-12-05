"""Verify that only a persistent, confirmed missing link creates a repair."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest
from homeassistant.core import CoreState
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests.ha_helpers import MockConfigEntry, async_fire_time_changed

from test_mirror import add_native

from custom_components.espcontrol.const import DOMAIN
from custom_components.espcontrol.runtime import NATIVE_LINK_ISSUE


@pytest.fixture
def real_probe():
    return True


def make_panel(hass, number):
    mac = f"aa:bb:cc:dd:ee:{number:02x}"
    host = f"192.0.2.{number}"
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=2, title=f"Panel {number}",
        unique_id=mac, data={"device_id": mac, "host": host},
    )
    entry.add_to_hass(hass)
    return entry


def ident(number):
    return {"mac_suffix": f"ee{number:02x}"}


def issue(hass, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{NATIVE_LINK_ISSUE}_{entry.entry_id}"
    )


async def advance(hass, freezer, seconds=61):
    freezer.tick(seconds)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_individual_panel_repairs_wait_for_evidence_and_clear_on_link(hass, freezer):
    assert await async_setup_component(hass, DOMAIN, {})
    missing, linked, protected, offline, wrong_identity = [
        make_panel(hass, i) for i in range(1, 6)
    ]
    add_native(hass, linked.data["device_id"])
    replies = {
        missing.data["host"]: ident(1),
        linked.data["host"]: ident(2),
        protected.data["host"]: 401,
        offline.data["host"]: TimeoutError(),
        wrong_identity.data["host"]: ident(99),
    }

    @asynccontextmanager
    async def get(url, **_kwargs):
        value = replies[urlsplit(url).hostname]
        if isinstance(value, Exception):
            raise value
        yield SimpleNamespace(
            status=value if isinstance(value, int) else 200,
            json=AsyncMock(return_value=value),
        )

    with patch("custom_components.espcontrol.runtime.async_get_clientsession", return_value=SimpleNamespace(get=get)):
        for entry in (missing, linked, protected, offline, wrong_identity):
            assert await hass.config_entries.async_setup(entry.entry_id)
        assert protected.runtime_data.web_available
        assert protected.runtime_data.web_auth_required
        assert not offline.runtime_data.web_available
        assert linked.runtime_data.sources.device_id
        assert issue(hass, missing) is None
        await advance(hass, freezer)
        assert issue(hass, missing) is None
        await advance(hass, freezer)
        created = issue(hass, missing)
        assert created is not None
        assert created.active and created.severity is ir.IssueSeverity.WARNING
        assert created.translation_placeholders == {"panel": missing.title}
        for entry in (linked, protected, offline, wrong_identity):
            assert issue(hass, entry) is None

        await advance(hass, freezer)
        assert issue(hass, missing).created == created.created
        replies[missing.data["host"]] = TimeoutError()
        await advance(hass, freezer)
        assert not missing.runtime_data.web_available
        assert issue(hass, missing).created == created.created
        add_native(hass, missing.data["device_id"])
        await hass.async_block_till_done()
        assert issue(hass, missing) is None


async def test_startup_false_samples_and_removal(hass, freezer):
    assert await async_setup_component(hass, DOMAIN, {})
    entry = make_panel(hass, 6)
    value = ident(6)

    @asynccontextmanager
    async def get(_url, **_kwargs):
        yield SimpleNamespace(status=200, json=AsyncMock(return_value=value))

    with patch("custom_components.espcontrol.runtime.async_get_clientsession", return_value=SimpleNamespace(get=get)):
        hass.set_state(CoreState.starting)
        try:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await advance(hass, freezer, 61)
            await advance(hass, freezer, 61)
            assert issue(hass, entry) is None
        finally:
            hass.set_state(CoreState.running)
        await advance(hass, freezer)
        value = {"mac_suffix": "bad"}
        await advance(hass, freezer)
        value = ident(6)
        await advance(hass, freezer)
        await advance(hass, freezer)
        assert issue(hass, entry) is None
        await advance(hass, freezer)
        assert issue(hass, entry) is not None
        await hass.config_entries.async_remove(entry.entry_id)
        assert issue(hass, entry) is None
