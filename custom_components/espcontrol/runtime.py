"""Per-display lifetime, web reachability and native source ownership."""

from datetime import datetime, timedelta
from http import HTTPStatus

from aiohttp import ClientError, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .backup import PanelBackup
from .const import DOMAIN
from .device import mac_from_entry, webserver_url
from .tracker import NativeSourceTracker


NATIVE_LINK_ISSUE = "missing_native_link"
NATIVE_LINK_GRACE = timedelta(minutes=2)
WEB_PROBE_INTERVAL = timedelta(minutes=1)
LINK_GUIDE = "https://espcontrol.app/getting-started/troubleshooting#home-assistant-reports-a-missing-esphome-link"


@callback
def async_delete_native_link_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear a repair when the link is restored or this entry is removed."""
    ir.async_delete_issue(hass, DOMAIN, f"{NATIVE_LINK_ISSUE}_{entry_id}")


class EspControlRuntime:
    """Owned by ConfigEntry.runtime_data; every subscription ends on unload."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, host: str, web_port: int
    ) -> None:
        self.hass = hass
        self._entry = entry
        mac = mac_from_entry(entry)
        self._expected_suffix = mac.replace(":", "")[-4:] if mac else None
        self._missing_link_since: datetime | None = None
        self._missing_link_samples = 0
        self._link_issue_reported = False
        self._active = False
        self.host = host
        self.web_port = web_port
        self.web_available: bool | None = None
        self.web_auth_required = False
        self.identity: dict | None = None
        self.catalog_check_status: str | None = None
        self.catalog_checked_at: datetime | None = None
        self.backup = PanelBackup(hass, entry, host, web_port)
        self.sources = NativeSourceTracker(hass, entry, host, web_port)
        self._unsubscribe_probe = None

    async def async_start(self) -> None:
        self._active = True
        self.sources.async_start()
        self.sources.async_subscribe(self._async_handle_native_link)
        await self.async_probe()
        self._unsubscribe_probe = async_track_time_interval(
            self.hass, self.async_probe, WEB_PROBE_INTERVAL
        )

    @callback
    def async_stop(self) -> None:
        self._active = False
        self.sources.async_stop()
        if self._entry.disabled_by is not None:
            async_delete_native_link_issue(self.hass, self._entry.entry_id)
        if self._unsubscribe_probe is not None:
            self._unsubscribe_probe()
            self._unsubscribe_probe = None

    @callback
    def _async_handle_native_link(self) -> None:
        if self.sources.device_id is not None:
            self._missing_link_since = None
            self._missing_link_samples = 0
            self._link_issue_reported = False
            async_delete_native_link_issue(self.hass, self._entry.entry_id)

    @callback
    def _async_check_native_link(self) -> None:
        suffix = self.identity.get("mac_suffix") if self.identity else None
        if (
            self.hass.state is not CoreState.running
            or self.sources.device_id is not None
            or not self._expected_suffix
            or not isinstance(suffix, str)
            or suffix.lower() != self._expected_suffix
        ):
            # An unverified response resets the evidence for opening a new
            # issue. A previously confirmed missing link still needs action.
            self._missing_link_since = None
            self._missing_link_samples = 0
            return

        observed_at = dt_util.utcnow()
        if self._missing_link_since is None:
            self._missing_link_since = observed_at
        self._missing_link_samples += 1
        if (
            not self._link_issue_reported
            and self._missing_link_samples >= 3
            and observed_at - self._missing_link_since >= NATIVE_LINK_GRACE
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{NATIVE_LINK_ISSUE}_{self._entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=NATIVE_LINK_ISSUE,
                translation_placeholders={"panel": self._entry.title},
                learn_more_url=LINK_GUIDE,
            )
            self._link_issue_reported = True

    async def async_probe(self, _now: datetime | None = None) -> bool:
        """Report current web reachability independently of native sensors."""
        try:
            return await self._async_read_web_status()
        finally:
            if self._active:
                self._async_check_native_link()

    async def _async_read_web_status(self) -> bool:
        self.identity = None
        self.web_available = False
        self.web_auth_required = False
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{webserver_url(self.host, self.web_port)}/api/v1/identity",
                timeout=ClientTimeout(total=3),
            ) as response:
                if response.status == HTTPStatus.UNAUTHORIZED:
                    self.web_available = True
                    self.web_auth_required = True
                    return True
                if response.status != HTTPStatus.OK:
                    return False
                payload = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        self.identity = payload
        self.web_available = True
        return True
