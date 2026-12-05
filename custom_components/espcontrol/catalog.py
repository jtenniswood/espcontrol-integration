"""Entity catalogue and matching helpers used by the EspControl API."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .catalog_model import EntityRecord, entity_matches_rule
from .const import (
    DEFAULT_CATALOG_LIMIT,
    DOMAIN,
    ENTITY_RULES,
    MAX_CATALOG_LIMIT,
)
from .mirror import mirror_unique_id
from .runtime import EspControlRuntime


def _entry_value(entry: Any, name: str, default: Any = None) -> Any:
    """Read registry values across supported Home Assistant versions."""

    return getattr(entry, name, default)


def _capabilities(attributes: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract capability names without exposing raw entity attributes."""

    result: set[str] = set()
    supported = attributes.get("supported_features")
    if supported is not None:
        result.add("supported_features")
        result.add(f"supported_features:{supported}")
    for key in (
        "brightness",
        "color_temp",
        "effect",
        "fan_modes",
        "preset_modes",
        "swing_modes",
        "hvac_modes",
        "target_temp_step",
        "min_temp",
        "max_temp",
        "current_position",
        "current_tilt_position",
        "media_title",
        "volume_level",
        "source_list",
        "options",
        "percentage",
    ):
        if key in attributes:
            result.add(key)
    return tuple(sorted(result))


def _verified_mirror_source(
    hass: HomeAssistant,
    entry: er.RegistryEntry | None,
    attributes: Mapping[str, Any],
    registry: er.EntityRegistry,
) -> str | None:
    """Check registry ownership and the companion's stable native-source binding."""
    if entry is None or _entry_value(entry, "platform") != DOMAIN:
        return None
    source_id = attributes.get("source_entity_id")
    if not isinstance(source_id, str) or (source := registry.async_get(source_id)) is None:
        return None
    config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
    runtime = getattr(config_entry, "runtime_data", None)
    if (
        config_entry is not None
        and config_entry.domain == DOMAIN
        and isinstance(runtime, EspControlRuntime)
        and runtime.sources.sources.get(source.id) == source
        and source.domain == entry.domain
        and mirror_unique_id(config_entry, source) == entry.unique_id
    ):
        return source.entity_id
    return None


def _record_for_entity(
    hass: HomeAssistant,
    entity_id: str,
    state: State | None,
    entry: Any,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
) -> EntityRecord:
    """Build one catalogue item from state and registry metadata.

    Entity registry entries are included even when an entity has no state. This
    is required for disabled entities and for integrations that have not yet
    published a state object.
    """

    device = None
    if entry and entry.device_id:
        device = device_registry.async_get(entry.device_id)
    attributes = state.attributes if state else {}
    name = (
        _entry_value(entry, "name")
        or _entry_value(entry, "original_name")
        or attributes.get("friendly_name")
        or entity_id
    )
    device_name = None
    if device:
        device_name = _entry_value(device, "name_by_user") or _entry_value(
            device, "name"
        )
    area_id = _entry_value(entry, "area_id") or _entry_value(device, "area_id")
    area = area_registry.async_get_area(area_id) if area_id else None
    state_value = state.state if state else "unknown"
    return EntityRecord(
        entity_id=entity_id,
        domain=entity_id.split(".", 1)[0],
        device_id=entry.device_id if entry else None,
        name=str(name),
        device_name=device_name,
        area_name=area.name if area else None,
        device_class=attributes.get("device_class"),
        icon=attributes.get("icon"),
        unit=attributes.get("unit_of_measurement"),
        state=state_value,
        available=state is not None and state_value not in {"unknown", "unavailable"},
        disabled=bool(_entry_value(entry, "disabled_by")),
        hidden=bool(_entry_value(entry, "hidden_by")),
        capabilities=_capabilities(attributes),
        mirror_source_entity_id=_verified_mirror_source(hass, entry, attributes, entity_registry),
    )


def _matches_query(record: EntityRecord, query: str) -> bool:
    if not query:
        return True
    haystack = " ".join(
        value or ""
        for value in (
            record.entity_id,
            record.name,
            record.device_name,
            record.area_name,
        )
    ).casefold()
    return query.casefold() in haystack


def build_entity_catalog(
    hass: HomeAssistant,
    *,
    query: str = "",
    field: str = "entity",
    area: str | None = None,
    device_id: str | None = None,
    include_hidden: bool = False,
    include_disabled: bool = False,
    capabilities: Iterable[str] = (),
    limit: int = DEFAULT_CATALOG_LIMIT,
    cursor: int = 0,
) -> tuple[list[dict[str, Any]], int | None]:
    """Return a sorted, filtered page of entities and the next offset."""

    rule = ENTITY_RULES.get(field, ENTITY_RULES["entity"])
    limit = max(1, min(limit, MAX_CATALOG_LIMIT))
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    states = {state.entity_id: state for state in hass.states.async_all()}
    registered_entities: Mapping[str, Any] = getattr(entity_registry, "entities", {})
    entity_ids = set(states)
    entity_ids.update(registered_entities)
    required_capabilities = frozenset(capabilities)
    records: Iterable[EntityRecord] = (
        _record_for_entity(
            hass,
            entity_id,
            states.get(entity_id),
            registered_entities.get(entity_id) or entity_registry.async_get(entity_id),
            entity_registry,
            device_registry,
            area_registry,
        )
        for entity_id in entity_ids
    )
    filtered = [
        record
        for record in records
        if entity_matches_rule(record, rule)
        and required_capabilities.issubset(set(record.capabilities))
        and _matches_query(record, query)
        and (area is None or record.area_name == area)
        and (device_id is None or record.device_id == device_id)
        and (include_hidden or not record.hidden)
        and (include_disabled or not record.disabled)
    ]
    filtered.sort(key=lambda item: (item.name.casefold(), item.entity_id))
    start = max(0, cursor)
    page = filtered[start : start + limit]
    next_cursor = start + limit if start + limit < len(filtered) else None
    return [record.as_dict() for record in page], next_cursor
