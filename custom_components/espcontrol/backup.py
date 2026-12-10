"""Save the panel's native, importable export once per Home Assistant local day."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import logging
from pathlib import Path
import struct

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError, write_utf8_file_atomic

from .const import CONF_BACKUP_PASSWORD, CONF_BACKUP_USERNAME
from .device import mac_from_entry, webserver_url

_LOGGER = logging.getLogger(__name__)
MAX_EXPORT_BYTES = 8 * 1024 * 1024
KEEP_EXPORTS = 7


class ExportError(ValueError):
    """An export failure safe to describe in the HA log."""


def _save_export(path: Path, content: bytearray, mac: str | None) -> dict:
    """Check the complete export before publishing the original bytes."""
    data = json.loads(content)
    if not isinstance(data, dict) or data.get("format") != "espcontrol.backup":
        raise ExportError("Unexpected export format")
    version = data.get("version")
    native = data.get("native_config")
    if (
        version not in (2, 3)
        or not isinstance(native, dict)
        or not isinstance(data.get("buttons"), list)
        or not isinstance(data.get("settings"), dict)
        or not isinstance(data.get("screen"), dict)
        or not isinstance(data.get("device"), str)
        or not data["device"]
        or native.get("device_profile") != data["device"]
        or native.get("document_version") != version - 1
        or not isinstance(native.get("payload"), str)
    ):
        raise ExportError("Unsupported or incomplete export")
    payload = base64.b64decode(native["payload"], validate=True)
    if len(payload) < 16:
        raise ExportError("Incomplete native layout")
    magic, document_version, header_size, body_size = struct.unpack_from("<4sHHI", payload)
    if (magic, document_version, header_size, body_size) != (
        b"EPCF", version - 1, 16, len(payload) - 16
    ) or not body_size:
        raise ExportError("Invalid native layout header")
    identity = data.get("identity")
    if mac and isinstance(identity, dict) and "mac_suffix" in identity:
        if str(identity["mac_suffix"]).lower() != mac.replace(":", "")[-4:].lower():
            raise ExportError("Export belongs to a different panel")

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_utf8_file_atomic(str(path), bytes(content), private=True, mode="wb")
    dated = sorted(path.parent.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json"))
    for old in dated[:-KEEP_EXPORTS]:
        old.unlink(missing_ok=True)
    return {"file": path.name, "format_version": version, "sha256": sha256(content).hexdigest()}


class PanelBackup:
    """Own the lock, saved snapshots and update signal for one panel."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, host: str, port: int) -> None:
        self.hass = hass
        self.entry = entry
        self.directory = Path(hass.config.path("espcontrol_backups", entry.entry_id))
        self.url = f"{webserver_url(host, port)}/api/v1/backup"
        self.signal = f"espcontrol_backup_{entry.entry_id}"
        self.last_backup: datetime | None = None
        self._lock = asyncio.Lock()

    def _latest_timestamp(self) -> datetime | None:
        dated = sorted(self.directory.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json"))
        for path in reversed(dated):
            try:
                return datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(microsecond=0)
            except FileNotFoundError:
                continue
        return None

    async def async_refresh(self) -> None:
        """Read recorded time from the most recent successful file on disk."""
        async with self._lock:
            await self._async_refresh()

    async def _async_refresh(self) -> None:
        self.last_backup = await self.hass.async_add_executor_job(self._latest_timestamp)
        async_dispatcher_send(self.hass, self.signal)

    async def async_snapshot(self, *, force: bool = False) -> dict | None:
        """Download and validate a snapshot before atomically replacing today's file."""
        async with self._lock:
            path = self.directory / f"{dt_util.now().date().isoformat()}.json"
            if not force and await self.hass.async_add_executor_job(path.is_file):
                return None
            username = self.entry.options.get(CONF_BACKUP_USERNAME)
            password = self.entry.options.get(CONF_BACKUP_PASSWORD)
            middleware = (DigestAuthMiddleware(username, password),) if username and password else ()
            async with async_get_clientsession(self.hass).get(
                self.url, timeout=ClientTimeout(total=30), allow_redirects=False,
                middlewares=middleware,
            ) as response:
                if response.status != 200:
                    raise ExportError(f"Panel returned HTTP {response.status}")
                content = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(content) + len(chunk) > MAX_EXPORT_BYTES:
                        raise ExportError("Panel export exceeds size limit")
                    content.extend(chunk)
            saved = await self.hass.async_add_executor_job(
                _save_export, path, content, mac_from_entry(self.entry),
            )
            await self._async_refresh()
            return saved

    @callback
    def async_schedule_daily(self) -> None:
        """Try now and hourly until today's snapshot exists."""
        task: asyncio.Task | None = None

        async def run() -> None:
            try:
                await self.async_snapshot()
            except BACKUP_ERRORS as err:
                _LOGGER.warning(
                    "Daily backup for %s failed (%s). Will retry in an hour",
                    self.entry.title, backup_error_reason(err),
                )

        @callback
        def schedule(_now: datetime | None = None) -> None:
            nonlocal task
            if task is None or task.done():
                task = self.entry.async_create_background_task(
                    self.hass, run(), "EspControl daily backup",
                )

        self.entry.async_on_unload(async_track_time_interval(self.hass, schedule, timedelta(hours=1)))
        schedule()


BACKUP_ERRORS = (ClientError, TimeoutError, OSError, ValueError, RecursionError, WriteError)


def backup_error_reason(err: Exception) -> str:
    """Keep raw request and configuration text out of error messages."""
    return str(err) if isinstance(err, ExportError) else type(err).__name__
