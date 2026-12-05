"""Mirror native ESPHome sensors on the EspControl device."""

from __future__ import annotations

from datetime import date, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfInformation,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_DEVICE_ID, DOMAIN
from .mirror import EspControlMirror, async_setup_mirrors


class EspControlSensorMirror(EspControlMirror, SensorEntity):
    """A read-only native sensor copy, including text and timestamp sensors."""

    @property
    def suggested_display_precision(self) -> int | None:
        """Show percentages and byte counts as integers without losing history."""
        if self.native_unit_of_measurement in {PERCENTAGE, UnitOfInformation.BYTES}:
            return 0
        return None

    @callback
    def _source_updated(self, event: Event) -> None:
        # A source may publish its unit after setup. HA normally initializes
        # suggested precision when the registry entry is added or updated.
        self.async_registry_entry_updated()
        super()._source_updated(event)

    @property
    def native_value(self) -> str | float | date | datetime | None:
        state = self._state()
        if state is None or state.state in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            return None
        if self.device_class == SensorDeviceClass.TIMESTAMP:
            return dt_util.parse_datetime(state.state)
        if self.device_class == SensorDeviceClass.DATE:
            return dt_util.parse_date(state.state)
        # HA exposes the source's display value in its display unit. Leave
        # numeric conversion to SensorEntity so text sensors keep their text.
        return state.state

    @property
    def native_unit_of_measurement(self) -> str | None:
        state = self._state()
        return state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None

    @property
    def device_class(self) -> SensorDeviceClass | None:
        state = self._state()
        value = state.attributes.get(ATTR_DEVICE_CLASS) if state else None
        try:
            return SensorDeviceClass(value) if value else None
        except ValueError:
            return None

    @property
    def state_class(self) -> SensorStateClass | None:
        state = self._state()
        value = state.attributes.get("state_class") if state else None
        try:
            return SensorStateClass(value) if value else None
        except ValueError:
            return None

    @property
    def last_reset(self) -> datetime | None:
        state = self._state()
        value = state.attributes.get("last_reset") if state else None
        return dt_util.parse_datetime(value) if isinstance(value, str) else None

    @property
    def options(self) -> list[str] | None:
        state = self._state()
        return state.attributes.get("options") if state else None


class PanelLastBackup(SensorEntity):
    """Timestamp of the last successful configuration snapshot on this HA host."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_panel_backup"

    def __init__(self, entry: ConfigEntry) -> None:
        self._backup = entry.runtime_data.backup
        self._attr_unique_id = f"{entry.data[CONF_DEVICE_ID]}_last_panel_backup"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.data[CONF_DEVICE_ID])}, name=entry.title)

    @property
    def native_value(self) -> datetime | None:
        return self._backup.last_backup

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, self._backup.signal, self.async_write_ha_state,
        ))
        try:
            await self._backup.async_refresh()
        except OSError:
            # The entity starts unknown if the backup directory cannot be read.
            pass


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_setup_mirrors(
        hass, entry, "sensor", EspControlSensorMirror, async_add_entities
    )
    async_add_entities([PanelLastBackup(entry)])
