"""The switch of the video preview while ringing."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase


class BticinoRingPreviewSwitch(BticinoEntityBase, SwitchEntity):
    """Experimental: ask for the video of the panel while it is still ringing."""

    _attr_translation_key = "ring_preview"
    _attr_icon = "mdi:eye-arrow-right"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: BticinoHub) -> None:
        """Create the switch."""
        super().__init__(hub=hub, unique_suffix="ring_preview")

    @property
    def is_on(self) -> bool:
        """Return whether the preview is enabled."""
        return self.hub.ring_preview

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the preview."""
        await self.hub.async_set_ring_preview(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the preview."""
        await self.hub.async_set_ring_preview(False)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the preview switch of the plant."""
    hub = entry.runtime_data
    if hub.camera_id:
        async_add_entities([BticinoRingPreviewSwitch(hub)])
