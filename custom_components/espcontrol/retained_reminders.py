"""Per-panel durable queue for explicitly retained Home Assistant reminders."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from math import floor
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

MAX_PER_PANEL = 6
RETRY_INTERVAL = timedelta(seconds=10)
PANEL_READY_EVENT = "esphome.notification_panel_ready"
FinishCallback = Callable[[str, Callable[[], None]], None]
DispatchReminder = Callable[[dict, Context, FinishCallback | None], Awaitable[dict]]
REMINDER_DISPATCH = f"{DOMAIN}.dispatch_reminder"
REMINDER_CLEANUP = f"{DOMAIN}.cleanup_reminders"


@dataclass(frozen=True)
class RetainedReminder:
    """A saved revision of one key and its original expiry time."""

    device_id: str
    message_key: str
    title: str
    message: str
    wake: bool
    deadline: float
    revision: str

    def remaining(self) -> int:
        return max(0, min(3600, floor(self.deadline - dt_util.utcnow().timestamp())))


def reminder_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[list[dict]]:
    return Store(hass, 1, f"{DOMAIN}.reminders.{entry.entry_id}", private=True, atomic_writes=True)


class RetainedReminderQueue:
    """Persist pending reminders and present no more than one retained item at a time."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, dispatch: DispatchReminder) -> None:
        self.hass = hass
        self.entry = entry
        self.dispatch = dispatch
        self.store = reminder_store(hass, entry)
        self.items: dict[str, RetainedReminder] = {}
        self.active: str | None = None
        self._generation = 0
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def async_start(self) -> None:
        saved = await self.store.async_load()
        for row in saved if isinstance(saved, list) else []:
            try:
                item = RetainedReminder(**row)
                if item.remaining():
                    self.items[item.message_key] = item
            except (TypeError, ValueError, OverflowError):
                continue
        self.items = dict(list(self.items.items())[:MAX_PER_PANEL])
        if saved is not None and saved != [asdict(item) for item in self.items.values()]:
            await self._async_save(self.items)
        self.entry.async_on_unload(
            async_track_time_interval(self.hass, self.async_schedule, RETRY_INTERVAL)
        )
        self.entry.async_on_unload(self.hass.bus.async_listen(PANEL_READY_EVENT, self._panel_ready))
        self.entry.async_on_unload(self.async_stop)
        self.async_schedule()

    @callback
    def async_stop(self) -> None:
        self._stopped = True

    async def _async_save(self, items: dict[str, RetainedReminder]) -> None:
        if items:
            rows = [asdict(item) for item in items.values()]
            await self.store.async_save(rows)
            # HA's Store logs write failures instead of raising them.
            if await self.store.async_load() != rows:
                raise HomeAssistantError("Home Assistant could not save the retained reminders")
        else:
            await self.store.async_remove()
        self.items = items

    async def async_enqueue(self, data: dict) -> str:
        item = RetainedReminder(
            data["device_id"], data["message_key"], data["title"], data["message"],
            data["wake"], dt_util.utcnow().timestamp() + data["expires_in"], uuid4().hex,
        )
        async with self._lock:
            entries = {key: existing for key, existing in self.items.items() if existing.remaining()}
            replacing = entries.get(item.message_key)
            if not replacing and len(entries) >= MAX_PER_PANEL:
                raise HomeAssistantError("This panel already has six retained reminders")
            await self._async_save({**entries, item.message_key: item})
            if replacing and replacing.revision == self.active:
                self.active = None
        self.async_schedule()
        return item.revision

    @callback
    def _panel_ready(self, event: Event) -> None:
        source_id = self.entry.runtime_data.sources.device_id
        if source_id and event.data.get("device_id") == source_id:
            self._generation += 1
            self.active = None
            self.async_schedule()

    @callback
    def async_schedule(self, _now=None) -> None:
        if not self._stopped and self.items and (self._task is None or self._task.done()):
            self._task = self.entry.async_create_background_task(
                self.hass, self.async_process(), "Deliver retained EspControl reminder",
            )

    async def async_process(self) -> None:
        async with self._lock:
            entries = {key: item for key, item in self.items.items() if item.remaining()}
            if len(entries) != len(self.items):
                await self._async_save(entries)
            if self.active and any(item.revision == self.active for item in entries.values()):
                return
            if not entries:
                self.active = None
                return
            item = next(iter(entries.values()))
            generation = self._generation
            remaining = item.remaining()
            if not remaining:
                return

            @callback
            def finished(status: str, report: Callable[[], None]) -> None:
                if self._stopped:
                    return
                self.entry.async_create_task(
                    self.hass, self.async_finish(item, generation, status, report),
                    "Finish retained EspControl reminder",
                )

            self.active = item.revision
            try:
                await self.dispatch({
                    "device_id": item.device_id, "message_key": item.message_key,
                    "title": item.title, "message": item.message, "wake": item.wake,
                    "expires_in": remaining,
                }, Context(), finished)
            except (HomeAssistantError, TimeoutError):
                if generation == self._generation:
                    self.active = None

    async def async_finish(
        self, item: RetainedReminder, generation: int, status: str,
        report: Callable[[], None],
    ) -> None:
        """Commit acknowledgement or expiry before publishing the final event."""
        advance = False
        async with self._lock:
            if self._stopped:
                return
            current = self.items.get(item.message_key)
            if current is not None and current.revision == item.revision and (
                status in {"acknowledged", "expired"} or not current.remaining()
            ):
                await self._async_save({key: value for key, value in self.items.items()
                                        if key != item.message_key})
                advance = True
            if generation == self._generation and self.active == item.revision:
                self.active = None
        report()
        if advance:
            self.async_schedule()
