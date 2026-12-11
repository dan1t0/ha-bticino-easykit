"""The call event: ring, missed call, answered on another device."""

from __future__ import annotations

from typing import ClassVar

from homeassistant.components.event import (
    DoorbellEventType,
    EventDeviceClass,
    EventEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import EVENT_ANSWERED_ELSEWHERE, EVENT_MISSED_CALL
from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase


class BticinoCallEvent(BticinoEntityBase, EventEntity):
    """What happened at the entrance panel."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_translation_key = "call"
    _attr_event_types: ClassVar[list[str]] = [
        # A doorbell must support the standard type "ring": one automation then
        # works for every doorbell, whatever the integration.
        DoorbellEventType.RING,
        EVENT_MISSED_CALL,
        EVENT_ANSWERED_ELSEWHERE,
    ]

    def __init__(self, hub: BticinoHub) -> None:
        """Create the event entity."""
        super().__init__(hub=hub, unique_suffix="call")
        self._last_sequence = hub.event_sequence

    @callback
    def _async_update_state(self) -> None:
        """Fire the entity event when the hub reports a new call event."""
        if (
            self.hub.event_sequence != self._last_sequence
            and self.hub.last_event is not None
        ):
            self._last_sequence = self.hub.event_sequence
            event_type, _moment = self.hub.last_event
            # Home Assistant records the type and the time of the event itself.
            self._trigger_event(event_type)
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the call event of the plant."""
    async_add_entities([BticinoCallEvent(entry.runtime_data)])
