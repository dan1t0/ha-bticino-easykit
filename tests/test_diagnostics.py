"""Diagnostics: what a bug report needs, and nothing secret.

The file Home Assistant downloads is asked over its own HTTP API, as the
frontend does: only an administrator gets it.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime
import json

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_setup_component

from custom_components.bticino_easykit.const import (
    CONF_CLIENT_CERTIFICATE,
    CONF_PRIVATE_KEY,
    CONF_SIP_CA_CERTIFICATE,
    DOMAIN,
    VERSION,
)
from tests.conftest import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CAMERA_ID,
    GATEWAY_ID,
    OWNER_EMAIL,
    OWNER_ID,
    PLANT_ID,
    REFRESH_TOKEN,
    SIP_CLIENT_ID,
    SIP_PASSWORD,
    SIP_URI,
    eventually,
    make_certificate,
)

PHOTO = b"\xff\xd8" + bytes(range(256)) * 2 + b"\xff\xd9"
LAST_ERROR = "BticinoConnectionError: Cannot connect to 127.0.0.1:1: [Errno 61] Connection refused"


@pytest.fixture
async def client(hass: HomeAssistant, hass_client) -> AsyncIterator:
    """An administrator, with the diagnostics of Home Assistant in place."""
    assert await async_setup_component(hass, "diagnostics", {})
    yield await hass_client()


async def download(client, entry, device: dr.DeviceEntry | None = None) -> dict:
    """Download the diagnostics file of the entry, or of its device."""
    url = f"/api/diagnostics/config_entry/{entry.entry_id}"
    if device is not None:
        url += f"/device/{device.id}"
    response = await client.get(url)
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["Content-Disposition"].startswith("attachment; filename=")
    return await response.json()


def secrets_of(entry) -> list[str]:
    """Everything only the config entry may know."""
    key_pem = entry.data[CONF_PRIVATE_KEY].strip()
    cert_pem = entry.data[CONF_CLIENT_CERTIFICATE].strip()
    return [
        ACCESS_TOKEN,
        ACCESS_TOKEN.split(".")[1],  # the code in the middle of the token
        REFRESH_TOKEN,
        AUTH_CODE,
        SIP_PASSWORD,
        SIP_URI,
        OWNER_ID,
        OWNER_EMAIL,
        PLANT_ID,
        GATEWAY_ID,
        CAMERA_ID,
        SIP_CLIENT_ID,
        key_pem,
        key_pem.splitlines()[1],  # the key itself
        cert_pem,
        cert_pem.splitlines()[1],
        PHOTO.decode("latin-1"),
        base64.b64encode(PHOTO).decode(),
    ]


def assert_no_secret(payload: dict, entry, *more: str) -> None:
    """Nothing that only the config entry knows is in the file."""
    text = json.dumps(payload)
    for secret in (*secrets_of(entry), *more):
        assert secret not in text, f"{secret[:12]}... found in the diagnostics"
    assert "PRIVATE KEY" not in text
    assert "BEGIN CERTIFICATE" not in text


# --- The file -------------------------------------------------------------------------


async def test_config_entry_diagnostics(
    hass: HomeAssistant, started_entry, sip_server, client
) -> None:
    entry, hub = started_entry
    sip_server.push(sip_server.invite("call-secret-1"))
    await eventually(lambda: len(hub.calls) == 1)
    hub._async_store_photo(PHOTO, attach_to_call=True)
    hub.listener.last_error = LAST_ERROR

    payload = await download(client, entry)
    data = payload["data"]

    assert data["version"] == VERSION
    assert data["entry"] == {
        "title": entry.title,
        "options": {
            "camera_index": 1,
            "snapshot_on_ring": True,
            "ring_preview": True,
            "sip_ca_certificate": False,  # whether one is set, never the text
        },
    }
    # Enough to tell two systems apart in a bug report, not enough to use them.
    assert data["plant"] == {
        "id": "1111***5555",
        "gateway_id": "aaaa***eeee",
        "sip_client_id": "1234***9012",
        "has_camera": True,
        "locks": 2,
    }
    assert data["login"] == {
        "token_expires": hub.token_expires_at.isoformat(),
        "has_refresh_token": True,
    }
    assert data["certificate"] == {
        "expires": hub.certificate_expires_at.isoformat(),
        "days_left": (hub.certificate_expires_at - datetime.now(UTC)).days,
    }
    assert data["connection"] == {
        "registered": True,
        "reconnect_attempts": 0,
        "last_error": LAST_ERROR,
    }
    assert data["video"] == {
        "active": False,
        "early_media": False,
        "viewers": 0,
        "stats": None,
        "last_error": None,
    }
    assert data["state"] == {
        "ringing": True,
        "call_in_progress": False,
        "last_call": hub.calls[0].time.isoformat(),
        "last_snapshot": hub.last_snapshot_at.isoformat(),
    }
    assert data["history"] == [
        {
            "time": hub.calls[0].time.isoformat(),
            "outcome": "ringing",
            "unseen": True,
            "has_photo": True,
        }
    ]
    # It is the file Home Assistant attaches to a bug report.
    assert payload["integration_manifest"]["domain"] == DOMAIN
    assert payload["custom_components"][DOMAIN]["version"] == VERSION
    assert_no_secret(payload, entry, hub.calls[0].call_id)


async def test_device_diagnostics_are_the_same_file(
    hass: HomeAssistant, started_entry, client
) -> None:
    entry, hub = started_entry
    hub._async_store_photo(PHOTO, attach_to_call=False)
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.name == "Test home"

    payload = await download(client, entry, device)
    assert payload["data"] == (await download(client, entry))["data"]
    assert_no_secret(payload, entry)

    # A device of another integration is not ours to describe.
    other_entry = MockConfigEntry(domain="other_integration")
    other_entry.add_to_hass(hass)
    other = dr.async_get(hass).async_get_or_create(
        config_entry_id=other_entry.entry_id,
        identifiers={("other_integration", "x")},
    )
    response = await client.get(
        f"/api/diagnostics/config_entry/{entry.entry_id}/device/{other.id}"
    )
    assert response.status == 404


async def test_the_repair_of_a_long_outage_is_in_the_file(
    hass: HomeAssistant, started_entry, sip_server, client
) -> None:
    """Since 2025.8 Home Assistant adds the repairs of the integration to the
    file. The repair of this integration is created while it runs, so it is
    listed with its name only; still, the whole file is checked."""
    entry, hub = started_entry
    hub.listener._reconnect_delay = 0.2  # the real one is 10 seconds
    sip_server.registered.clear()
    sip_server.disconnect_clients()
    await eventually(lambda: not hub.connected)
    hub.listener.last_error = LAST_ERROR
    hub._async_create_connectivity_issue(datetime.now(UTC))
    await hass.async_block_till_done()

    payload = await download(client, entry)
    [issue] = payload["issues"]
    assert issue["domain"] == DOMAIN
    assert issue["config_entry_id"] == entry.entry_id
    assert issue["issue_id"] == f"cannot_connect_{entry.entry_id}"
    assert issue["is_persistent"] is False  # recreated while it runs, not stored
    assert set(issue) == {
        "config_entry_id",
        "config_subentry_id",
        "created",
        "dismissed_version",
        "domain",
        "is_persistent",
        "issue_id",
    }
    # The repair itself carries the reason, for the user.
    repair = ir.async_get(hass).async_get_issue(DOMAIN, issue["issue_id"])
    assert repair is not None
    assert repair.translation_placeholders == {"error": LAST_ERROR}
    assert_no_secret(payload, entry)


async def test_an_extra_ca_is_reported_as_set_not_shown(
    hass: HomeAssistant, started_entry, client
) -> None:
    """A certificate pasted in the options is not a secret, but it has no place
    in a bug report either."""
    entry, _hub = started_entry
    extra_ca, _key = make_certificate()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_SIP_CA_CERTIFICATE: extra_ca}
    )
    await hass.async_block_till_done()

    payload = await download(client, entry)
    assert payload["data"]["entry"]["options"]["sip_ca_certificate"] is True
    assert extra_ca not in json.dumps(payload)


async def test_diagnostics_need_an_administrator(
    started_entry, client, hass_client_no_auth
) -> None:
    """Whoever is not signed in gets nothing, not even the existence of the entry."""
    entry = started_entry[0]
    visitor = await hass_client_no_auth()
    response = await visitor.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 401
