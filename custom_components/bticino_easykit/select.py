"""The select that chooses which call of the history is shown."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase


class BticinoHistorySelect(BticinoEntityBase, SelectEntity):
    """Pick a call; the "Call history photo" camera shows its photo."""

    _attr_translation_key = "history_entry"
    _attr_icon = "mdi:history"

    def __init__(self, hub: BticinoHub) -> None:
        """Create the select."""
        super().__init__(hub=hub, unique_suffix="history_entry")
        self._time_zone = dt_util.get_time_zone(hub.hass.config.time_zone)

    def _option(self, call_time: datetime) -> str:
        return call_time.astimezone(self._time_zone).isoformat(
            sep=" ", timespec="seconds"
        )

    @property
    def options(self) -> list[str]:
        """Return one option per call in the history, newest first."""
        return [self._option(call.time) for call in self.hub.calls]

    @property
    def current_option(self) -> str | None:
        """Return the option of the selected call."""
        selected = self.hub.selected_call
        if selected is None:
            return None
        return self._option(selected.time)

    async def async_select_option(self, option: str) -> None:
        """Select the call shown by the history camera."""
        for call in self.hub.calls:
            if self._option(call.time) == option:
                await self.hub.async_select_call(call.call_id)
                return


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the history select of the plant."""
    async_add_entities([BticinoHistorySelect(entry.runtime_data)])
