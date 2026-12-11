"""Shared plumbing of the entities of the integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import callback

from .coordinator import BticinoHub


class BticinoEntityBase:
    """Device, unique id and notifications of the hub for one entity.

    Used as a mixin in front of the Home Assistant entity class, so that
    ``super()`` reaches the entity class afterwards.
    """

    _attr_has_entity_name = True

    hub: BticinoHub

    def __init__(
        self, *args: Any, hub: BticinoHub, unique_suffix: str, **kwargs: Any
    ) -> None:
        """Initialize the entity class, then attach it to the plant's device."""
        # The entity class first: it sets up its own state before anything
        # reads an entity property.
        super().__init__(*args, **kwargs)
        self.hub = hub
        self._attr_device_info = hub.device_info
        self._attr_unique_id = f"{hub.plant_id}_{unique_suffix}"

    @callback
    def _async_update_state(self) -> None:
        """Write the state again from the hub."""
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Follow the hub from now on."""
        await super().async_added_to_hass()
        self.async_on_remove(self.hub.async_add_listener(self._async_update_state))
        self._async_update_state()
