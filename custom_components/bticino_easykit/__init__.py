"""The BTicino EASYKIT integration.

A native integration for BTicino EASY KIT Connected door entry systems (the
*Door Entry EASYKIT* app): rings, calls, live video, snapshots and door opening,
straight from the BTicino cloud. No Supervisor, no add-on, no MQTT, no Node.js.
"""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .coordinator import STORAGE_VERSION, BticinoEntry, BticinoHub

PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
)


async def async_setup_entry(hass: HomeAssistant, entry: BticinoEntry) -> bool:
    """Set up one plant from a config entry."""
    hub = BticinoHub(hass, entry)
    try:
        await hub.async_start()
    except BaseException:
        # Nothing may stay connected for an entry that is not loaded.
        await hub.async_close()
        raise
    entry.runtime_data = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BticinoEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_close()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: BticinoEntry) -> None:
    """Remove what the entry stored: the call history with its photos.

    The credentials go away with the entry itself. The BTicino app does not
    offer a way to revoke a refresh token for a device, so the token simply
    expires unused.
    """
    await Store(
        hass, STORAGE_VERSION, f"{DOMAIN}_history_{entry.entry_id}"
    ).async_remove()
