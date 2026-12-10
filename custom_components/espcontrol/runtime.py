"""Per-display lifetime, web reachability and native source ownership."""

import json
from asyncio import Task
from datetime import datetime, timedelta
from http import HTTPStatus

from aiohttp import ClientError, ClientResponse, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .backup import PanelBackup
from .device import webserver_url
from .tracker import NativeSourceTracker

# The firmware returns a few short strings and a restart flag. Leave room for
# future fields without buffering an arbitrary response from a reused address.
_MAX_IDENTITY_BYTES = 16 * 1024


async def _read_identity(response: ClientResponse) -> dict | None:
    """Bound the decoded body even when the server omits Content-Length."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(4096):
        if len(body) + len(chunk) > _MAX_IDENTITY_BYTES:
            return None
        body.extend(chunk)
    payload = json.loads(body)
    return payload if isinstance(payload, dict) else None


class EspControlRuntime:
    """Owned by ConfigEntry.runtime_data; every subscription ends on unload."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, host: str, web_port: int
    ) -> None:
        self.hass = hass
        self._entry = entry
        self.host = host
        self.web_port = web_port
        self.web_available: bool | None = None
        self.web_auth_required = False
        self.identity: dict | None = None
        self.backup = PanelBackup(hass, entry, host, web_port)
        self.catalog_check_status: str | None = None
        self.catalog_checked_at: datetime | None = None
        self.sources = NativeSourceTracker(hass, entry, host, web_port)
        self._unsubscribe_probe = None
        self._probe_task: Task[bool] | None = None

    @callback
    def async_start(self) -> None:
        self.sources.async_start()
        self._unsubscribe_probe = async_track_time_interval(
            self.hass, self._schedule_probe, timedelta(seconds=60)
        )
        self._schedule_probe()

    @callback
    def _schedule_probe(self, _now: datetime | None = None) -> None:
        """Keep web I/O off the native entity setup path, including on reload."""
        if self._unsubscribe_probe is None or (
            self._probe_task is not None and not self._probe_task.done()
        ):
            return
        self._probe_task = self._entry.async_create_background_task(
            self.hass, self.async_probe(), "EspControl web health"
        )

    @callback
    def async_stop(self) -> None:
        self.sources.async_stop()
        if self._unsubscribe_probe is not None:
            self._unsubscribe_probe()
            self._unsubscribe_probe = None
        if self._probe_task is not None:
            self._probe_task.cancel()
            self._probe_task = None

    async def async_probe(self) -> bool:
        """Publish a complete result only after the web request finishes."""
        identity = None
        auth_required = False
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{webserver_url(self.host, self.web_port)}/api/v1/identity",
                timeout=ClientTimeout(total=3),
                allow_redirects=False,
            ) as response:
                if response.status == HTTPStatus.UNAUTHORIZED:
                    auth_required = True
                elif response.status == HTTPStatus.OK:
                    identity = await _read_identity(response)
        except (ClientError, TimeoutError, ValueError, RecursionError):
            # An offline or malformed endpoint must not affect native entities.
            identity = None
            auth_required = False
        self.identity = identity
        self.web_auth_required = auth_required
        self.web_available = auth_required or identity is not None
        return self.web_available
