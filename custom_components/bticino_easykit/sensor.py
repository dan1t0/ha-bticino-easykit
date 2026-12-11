"""Sensors: last call, last snapshot, call history, login expiry."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import ATTR_CALLS, ATTR_UNSEEN_CALLS
from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase


@dataclass(frozen=True, kw_only=True)
class BticinoSensorDescription(SensorEntityDescription):
    """A sensor whose value and attributes come from the hub."""

    value_fn: Callable[[BticinoHub], Any]
    attributes_fn: Callable[[BticinoHub], dict[str, Any]] | None = None


def _history_attributes(hub: BticinoHub) -> dict[str, Any]:
    """Return the call history without the photos (they are in the cameras)."""
    return {
        ATTR_CALLS: [
            {
                "time": call.time.isoformat(),
                "outcome": call.outcome,
                "unseen": call.unseen,
                "has_photo": call.photo is not None,
            }
            for call in hub.calls
        ],
        ATTR_UNSEEN_CALLS: hub.unseen_calls,
    }


SENSORS = (
    BticinoSensorDescription(
        key="last_call",
        translation_key="last_call",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:bell-badge",
        value_fn=lambda hub: hub.last_call_at,
    ),
    BticinoSensorDescription(
        key="last_snapshot",
        translation_key="last_snapshot",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:camera-timer",
        value_fn=lambda hub: hub.last_snapshot_at,
    ),
    BticinoSensorDescription(
        key="call_history",
        translation_key="call_history",
        icon="mdi:history",
        value_fn=lambda hub: len(hub.calls),
        attributes_fn=_history_attributes,
    ),
    BticinoSensorDescription(
        key="token_expires",
        translation_key="token_expires",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        icon="mdi:account-clock",
        value_fn=lambda hub: hub.token_expires_at,
    ),
    BticinoSensorDescription(
        key="certificate_expires",
        translation_key="certificate_expires",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        icon="mdi:certificate-outline",
        value_fn=lambda hub: hub.certificate_expires_at,
    ),
)


class BticinoSensor(BticinoEntityBase, SensorEntity):
    """One sensor of the door entry."""

    entity_description: BticinoSensorDescription

    def __init__(self, hub: BticinoHub, description: BticinoSensorDescription) -> None:
        """Create the sensor."""
        super().__init__(hub=hub, unique_suffix=description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value from the hub."""
        return self.entity_description.value_fn(self.hub)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the attributes from the hub."""
        attributes_fn = self.entity_description.attributes_fn
        return attributes_fn(self.hub) if attributes_fn is not None else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of the plant."""
    async_add_entities(BticinoSensor(entry.runtime_data, sensor) for sensor in SENSORS)
