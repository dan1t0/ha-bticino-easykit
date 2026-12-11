"""Buttons: take a snapshot, manage the history, open the locks.

The lock buttons are disabled by default: opening a door is a physical action
that Home Assistant cannot undo, and the protocol has no way to read the state
of a lock, so a lock cannot be a ``lock`` entity with a real state.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import slugify

from .const import CONF_LOCK_ID, CONF_LOCK_NAME
from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase

# Names of locks that are pedestrian gates or doors rather than a big gate.
_PEDESTRIAN_RE = re.compile(r"cancelletto|pedon|door|porta", re.IGNORECASE)


@dataclass(frozen=True, kw_only=True)
class BticinoButtonDescription(ButtonEntityDescription):
    """A button whose action runs on the hub."""

    press_fn: Callable[[BticinoHub], Awaitable[None]]
    # Ask the user for a confirmation before pressing.
    confirmation: bool | None = None


BUTTONS = (
    BticinoButtonDescription(
        key="take_snapshot",
        translation_key="take_snapshot",
        icon="mdi:camera-retake",
        press_fn=lambda hub: hub.async_take_snapshot(),
    ),
    BticinoButtonDescription(
        key="mark_calls_seen",
        translation_key="mark_calls_seen",
        icon="mdi:eye-check-outline",
        press_fn=lambda hub: hub.async_mark_calls_seen(),
    ),
    BticinoButtonDescription(
        key="clear_history",
        translation_key="clear_history",
        icon="mdi:delete-sweep-outline",
        confirmation=True,
        press_fn=lambda hub: hub.async_clear_history(),
    ),
)


class BticinoButton(BticinoEntityBase, ButtonEntity):
    """One button of the door entry."""

    entity_description: BticinoButtonDescription

    def __init__(
        self,
        hub: BticinoHub,
        description: BticinoButtonDescription,
        *,
        translation_placeholders: dict[str, str] | None = None,
    ) -> None:
        """Create the button."""
        super().__init__(hub=hub, unique_suffix=description.key)
        self.entity_description = description
        self._attr_confirmation = description.confirmation
        if translation_placeholders:
            self._attr_translation_placeholders = translation_placeholders

    async def async_press(self) -> None:
        """Run the action on the hub."""
        await self.entity_description.press_fn(self.hub)


def _lock_button(lock: dict[str, str]) -> BticinoButtonDescription:
    name = lock.get(CONF_LOCK_NAME) or "Lock"
    lock_id = lock[CONF_LOCK_ID]
    icon = "mdi:gate-open" if _PEDESTRIAN_RE.search(name) else "mdi:boom-gate-up"
    return BticinoButtonDescription(
        key=f"open_{slugify(name)}",
        translation_key="open_lock",
        icon=icon,
        # Off until the user enables it on purpose, and with a confirmation.
        entity_registry_enabled_default=False,
        confirmation=True,
        press_fn=lambda hub, lock_id=lock_id: hub.async_open_lock(lock_id),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons of the plant."""
    hub = entry.runtime_data
    async_add_entities(
        [BticinoButton(hub, button) for button in BUTTONS]
        + [
            BticinoButton(
                hub,
                _lock_button(lock),
                translation_placeholders={
                    "lock_name": lock.get(CONF_LOCK_NAME) or "Lock"
                },
            )
            for lock in hub.locks
        ]
    )
