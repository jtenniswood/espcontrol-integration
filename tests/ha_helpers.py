"""Expose the same test helpers in both Home Assistant environments."""

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
        mock_component,
    )
except ModuleNotFoundError as error:
    if error.name != "pytest_homeassistant":
        raise
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        mock_component,
    )

__all__ = ["MockConfigEntry", "async_fire_time_changed", "mock_component"]
