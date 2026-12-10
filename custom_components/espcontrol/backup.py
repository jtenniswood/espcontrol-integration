"""Save the panel's native, importable export once per Home Assistant local day."""

import asyncio
import base64
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import struct

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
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


def _save_export(path: Path, content: bytearray, mac: str | None) -> None:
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


def start_daily_backups(hass: HomeAssistant, entry: ConfigEntry, host: str, port: int) -> None:
    """Try on enable/startup and hourly until today's snapshot exists."""
    directory = Path(hass.config.path("espcontrol_backups", entry.entry_id))
    url = f"{webserver_url(host, port)}/api/v1/backup"
    task: asyncio.Task | None = None

    async def run() -> None:
        path = directory / f"{dt_util.now().date().isoformat()}.json"
        try:
            if await hass.async_add_executor_job(path.is_file):
                return
            username = entry.options.get(CONF_BACKUP_USERNAME)
            middleware = (
                (DigestAuthMiddleware(username, entry.options[CONF_BACKUP_PASSWORD]),)
                if username else ()
            )
            async with async_get_clientsession(hass).get(
                url, timeout=ClientTimeout(total=30), allow_redirects=False,
                middlewares=middleware,
            ) as response:
                if response.status != 200:
                    raise ExportError(f"Panel returned HTTP {response.status}")
                content = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(content) + len(chunk) > MAX_EXPORT_BYTES:
                        raise ExportError("Panel export exceeds size limit")
                    content.extend(chunk)
            await hass.async_add_executor_job(_save_export, path, content, mac_from_entry(entry))
        except (ClientError, TimeoutError, OSError, ValueError, RecursionError, WriteError) as err:
            # Parser and client exceptions can include private response or request data.
            reason = str(err) if isinstance(err, ExportError) else type(err).__name__
            _LOGGER.warning("Daily backup for %s failed (%s). Will retry in an hour", entry.title, reason)

    @callback
    def schedule(_now: datetime | None = None) -> None:
        nonlocal task
        if task is None or task.done():
            task = entry.async_create_background_task(hass, run(), "EspControl daily backup")

    entry.async_on_unload(async_track_time_interval(hass, schedule, timedelta(hours=1)))
    schedule()
