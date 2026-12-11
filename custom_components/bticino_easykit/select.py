"""The select that chooses which call of the history is shown."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import BticinoEntry, BticinoHub, CallRecord
from .entity import BticinoEntityBase


class BticinoHistorySelect(BticinoEntityBase, SelectEntity):
    """Pick a call; the "Call history photo" camera shows its photo."""

    _attr_translation_key = "history_entry"
    _attr_icon = "mdi:history"

    def __init__(self, hub: BticinoHub) -> None:
        """Create the select."""
        super().__init__(hub=hub, unique_suffix="history_entry")
        self._time_zone = dt_util.get_time_zone(hub.hass.config.time_zone)

    def _label(self, call: CallRecord) -> str:
        """Say when the call happened, and how it ended."""
        return (
            f"{call.time.astimezone(self._time_zone):%Y-%m-%d %H:%M:%S}"
            f" ({call.outcome})"
        )

    def _options(self) -> list[tuple[str, str]]:
        """Return (call id, option) for each call, newest first.

        Two calls in the same second would have the same text, and a select
        must not repeat an option: the second one gets a number.
        """
        options: list[tuple[str, str]] = []
        times_seen: dict[str, int] = {}
        for call in self.hub.calls:
            label = self._label(call)
            times_seen[label] = times_seen.get(label, 0) + 1
            if times_seen[label] > 1:
                label = f"{label} #{times_seen[label]}"
            options.append((call.call_id, label))
        return options

    @property
    def options(self) -> list[str]:
        """Return one option per call in the history, newest first."""
        return [label for _call_id, label in self._options()]

    @property
    def current_option(self) -> str | None:
        """Return the option of the selected call."""
        selected = self.hub.selected_call
        if selected is None:
            return None
        for call_id, label in self._options():
            if call_id == selected.call_id:
                return label
        return None

    async def async_select_option(self, option: str) -> None:
        """Select the call shown by the history camera."""
        for call_id, label in self._options():
            if label == option:
                await self.hub.async_select_call(call_id)
                return


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the history select of the plant."""
    async_add_entities([BticinoHistorySelect(entry.runtime_data)])
