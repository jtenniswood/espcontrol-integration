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
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .mirror import EspControlMirror, async_setup_mirrors


def _display_metadata(state: State | None) -> tuple[str | None, str | None]:
    """Only these source attributes affect HA's unit and precision choices."""
    if state is None:
        return None, None
    return (
        state.attributes.get(ATTR_DEVICE_CLASS),
        state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
    )


def _parse_timestamp(value: str) -> datetime | None:
    """HA requires timezone-aware values for timestamps and uptime."""
    try:
        parsed = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


class EspControlSensorMirror(EspControlMirror, SensorEntity):
    """A read-only native sensor copy, including text and timestamp sensors."""

    @property
    def suggested_display_precision(self) -> int | None:
        """Show percentages and byte counts as integers without losing history."""
        if self.native_unit_of_measurement in {PERCENTAGE, UnitOfInformation.BYTES}:
            return 0
        return None

    @callback
    def _source_updated(self, event: Event | None = None) -> None:
        # A source can publish its unit late or change it while disabled.
        # HA handles changes to the mirror's own registry options separately.
        if event is None or (
            _display_metadata(event.data["old_state"])
            != _display_metadata(event.data["new_state"])
        ):
            self.async_registry_entry_updated()
        super()._source_updated(event)

    @property
    def native_value(self) -> str | float | date | datetime | None:
        state = self._state()
        if state is None or state.state in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            return None
        device_class = self.device_class
        if device_class in (SensorDeviceClass.TIMESTAMP, SensorDeviceClass.UPTIME):
            return _parse_timestamp(state.state)
        if device_class == SensorDeviceClass.DATE:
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
        return _parse_timestamp(value) if isinstance(value, str) else None

    @property
    def options(self) -> list[str] | None:
        state = self._state()
        return state.attributes.get("options") if state else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_setup_mirrors(
        hass, entry, "sensor", EspControlSensorMirror, async_add_entities
    )
