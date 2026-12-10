"""Diagnostics: what is useful to debug an issue, and nothing secret.

Never included: tokens, the SIP password, the private key, the certificate,
photos and the ids of calls. Plant, gateway and SIP client ids are partly
redacted, which is enough to tell two systems apart in a bug report.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.redact import partial_redact
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CAMERA_INDEX,
    CONF_RING_PREVIEW,
    CONF_SIP_CA_CERTIFICATE,
    CONF_SNAPSHOT_ON_RING,
    VERSION,
)
from .coordinator import BticinoEntry, BticinoHub


def _diagnostics(hub: BticinoHub, entry: ConfigEntry) -> dict[str, Any]:
    stream = hub.video.stream
    return {
        "version": VERSION,
        "entry": {
            "title": entry.title,
            "options": {
                CONF_CAMERA_INDEX: hub.camera_index,
                CONF_SNAPSHOT_ON_RING: hub.snapshot_on_ring,
                CONF_RING_PREVIEW: hub.ring_preview,
                CONF_SIP_CA_CERTIFICATE: entry.options.get(CONF_SIP_CA_CERTIFICATE)
                is not None,
            },
        },
        "plant": {
            "id": partial_redact(hub.plant_id),
            "gateway_id": partial_redact(hub.gateway_id),
            "sip_client_id": partial_redact(hub.sip_client_id),
            "has_camera": hub.camera_id is not None,
            "locks": len(hub.locks),
        },
        "login": {
            "token_expires": hub.token_expires_at.isoformat(),
            "has_refresh_token": bool(hub.token.refresh_token),
        },
        "certificate": {
            "expires": hub.certificate_expires_at.isoformat(),
            "days_left": (hub.certificate_expires_at - dt_util.utcnow()).days,
        },
        "connection": {
            "registered": hub.connected,
            "reconnect_attempts": hub.listener.reconnect_attempts,
            "last_error": hub.listener.last_error,
        },
        "video": {
            "active": stream is not None and stream.active,
            "early_media": hub.video.preview_active,
            "viewers": stream.viewer_count if stream else 0,
            "stats": stream.stats() if stream else None,
            "last_error": hub.video.last_error,
        },
        "state": {
            "ringing": hub.ringing,
            "call_in_progress": hub.call_in_progress,
            "last_call": hub.last_call_at.isoformat() if hub.last_call_at else None,
            "last_snapshot": hub.last_snapshot_at.isoformat()
            if hub.last_snapshot_at
            else None,
        },
        "history": [
            {
                "time": call.time.isoformat(),
                "outcome": call.outcome,
                "unseen": call.unseen,
                "has_photo": call.photo is not None,
            }
            for call in hub.calls
        ],
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BticinoEntry
) -> dict[str, Any]:
    """Return diagnostics of the config entry."""
    return _diagnostics(entry.runtime_data, entry)


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: BticinoEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics of the device (the same information)."""
    return _diagnostics(entry.runtime_data, entry)
