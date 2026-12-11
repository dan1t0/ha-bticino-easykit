"""Binary sensors: ringing, call in progress, connection to the service."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase


@dataclass(frozen=True, kw_only=True)
class BticinoBinarySensorDescription(BinarySensorEntityDescription):
    """A binary sensor whose value comes from the hub."""

    value_fn: Callable[[BticinoHub], bool]


SENSORS = (
    BticinoBinarySensorDescription(
        key="ringing",
        translation_key="ringing",
        icon="mdi:bell-ring",
        value_fn=lambda hub: hub.ringing,
    ),
    BticinoBinarySensorDescription(
        key="call_in_progress",
        translation_key="call_in_progress",
        icon="mdi:account-voice",
        value_fn=lambda hub: hub.call_in_progress,
    ),
    BticinoBinarySensorDescription(
        key="connected",
        translation_key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda hub: hub.connected,
    ),
)


class BticinoBinarySensor(BticinoEntityBase, BinarySensorEntity):
    """One binary sensor of the door entry."""

    entity_description: BticinoBinarySensorDescription

    def __init__(
        self, hub: BticinoHub, description: BticinoBinarySensorDescription
    ) -> None:
        """Create the sensor."""
        super().__init__(hub=hub, unique_suffix=description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        """Return the value from the hub."""
        return self.entity_description.value_fn(self.hub)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors of the plant."""
    async_add_entities(
        BticinoBinarySensor(entry.runtime_data, sensor) for sensor in SENSORS
    )
