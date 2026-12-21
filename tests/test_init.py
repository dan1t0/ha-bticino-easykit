"""Set-up, unload, removal and maintenance of the integration."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_easykit.const import (
    CONF_CLIENT_CERTIFICATE,
    CONF_PRIVATE_KEY,
    CONF_TOKEN,
    DOMAIN,
)
from custom_components.bticino_easykit.coordinator import (
    MAINTENANCE_INTERVAL,
    CallRecord,
)
from custom_components.bticino_easykit.protocol import Token, build_csr_der
from custom_components.bticino_easykit.protocol.auth import TOKEN_URL
from custom_components.bticino_easykit.protocol.const import API_BASE_URL
from tests.conftest import (
    ACCESS_TOKEN,
    GATEWAY_ID,
    NEW_ACCESS_TOKEN,
    OWNER_EMAIL,
    OWNER_ID,
    PLANT_ID,
    SIP_PASSWORD,
    add_entry,
    eventually,
    make_certificate,
    make_entry_data,
)

# Entity platforms: the entities a user sees for a plant with two locks (the
# two lock buttons and the two expiry sensors are disabled by default).
ENTITIES_PER_PLATFORM = {
    "binary_sensor": 3,
    "button": 3,  # snapshot, seen, clear
    "camera": 3,
    "event": 1,
    "select": 1,
    "sensor": 3,
    "switch": 1,
}


async def registered(server, count: int = 2) -> None:
    """Wait until the listener registered (2 REGISTERs per registration)."""

    async def _wait() -> None:
        while len(server.requests("REGISTER")) < count:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait(), 10)


async def test_load_and_unload(hass: HomeAssistant, started_entry, sip_server) -> None:
    """The entry loads, registers on the SIP service, and unloads cleanly."""
    entry, hub = started_entry
    assert entry.state is ConfigEntryState.LOADED
    assert hub.connected
    assert len(sip_server.requests("REGISTER")) == 2
    assert hub.plant_id == PLANT_ID and hub.gateway_id == GATEWAY_ID
    assert [lock["name"] for lock in hub.locks] == ["Cancello", "Porta"]

    by_platform: dict[str, int] = {}
    for state in hass.states.async_all():
        domain = state.entity_id.split(".")[0]
        by_platform[domain] = by_platform.get(domain, 0) + 1
    assert by_platform == ENTITIES_PER_PLATFORM
    # What is disabled by default, and why it matters for a door.
    registry = er.async_get(hass)
    for name in ("open_cancello", "open_porta"):
        entity_id = f"button.test_home_{name}"
        assert not hass.states.get(entity_id)
        assert (
            registry.async_get(entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
    assert not hass.states.get("sensor.test_home_login_expires")
    assert hass.states.get("binary_sensor.test_home_connected_to_bticino").state == "on"
    assert hass.states.get("binary_sensor.test_home_ringing").state == "off"
    assert hass.states.get("binary_sensor.test_home_call_in_progress").state == "off"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not hub.connected

    async def _gone() -> None:
        while sip_server.writers:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_gone(), 5)
    # Only restored placeholders are left, as for any unloaded integration.
    assert all(state.attributes.get("restored") for state in hass.states.async_all())
    # Loading again works: it registers again.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_server, 4)
    assert entry.state is ConfigEntryState.LOADED


async def test_incomplete_credentials_fail_authentication(
    hass: HomeAssistant, sip_patch
) -> None:
    data = make_entry_data()
    data["sip_account"] = {"sip_uri": "sip:x@y", "sip_password": ""}
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not sip_patch.received


async def test_sip_service_not_reachable_is_retried(
    hass: HomeAssistant, sip_patch, monkeypatch
) -> None:
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_PORT",
        sip_patch.port + 1,  # nothing listens there
    )
    entry = add_entry(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason and "Cannot connect" in entry.reason
    assert not list(hass.states.async_all())
    # Home Assistant retries later; the entry can be unloaded meanwhile.
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_refused_registration_is_retried(hass, sip_patch) -> None:
    """A wrong SIP password is "retry later", never "loaded"."""
    sip_patch.reject = True
    data = make_entry_data()
    data["sip_account"]["sip_password"] = "wrong"
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "403" in (entry.reason or "")
    assert not list(hass.states.async_all())


async def test_a_server_with_an_untrusted_certificate_is_refused(
    hass: HomeAssistant, sip_server, monkeypatch
) -> None:
    """The integration does not talk to a SIP server it cannot verify."""
    # The pinned Legrand root is trusted, the certificate of the fake server
    # (which stands in for an impostor) is not.
    # The fake server shares the event loop: its end of the refused handshake
    # raises inside asyncio, which is expected here.
    hass.loop.set_exception_handler(lambda _loop, _context: None)
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_SERVER", "127.0.0.1"
    )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_PORT", sip_server.port
    )
    entry = add_entry(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "CERTIFICATE_VERIFY_FAILED" in (entry.reason or "")
    assert not sip_server.received  # not even a REGISTER was sent


async def test_removal_deletes_the_history(
    hass: HomeAssistant, started_entry, hass_storage
) -> None:
    entry, hub = started_entry
    hub.calls.insert(0, CallRecord(call_id="c1", time=datetime.now(UTC)))
    await hass.async_block_till_done()
    key = f"{DOMAIN}_history_{entry.entry_id}"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert key in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert not list(hass.states.async_all())


def _expiring_token(seconds: int = 70) -> dict:
    data = make_entry_data()
    data[CONF_TOKEN]["expires_at"] = int(
        (datetime.now(UTC) + timedelta(seconds=seconds)).timestamp()
    )
    return data


async def test_token_is_refreshed_before_it_expires(
    hass: HomeAssistant, aioclient_mock, sip_patch, timers
) -> None:
    """A token that expires in 70 seconds is renewed 10 seconds later."""
    aioclient_mock.post(
        TOKEN_URL, json={"access_token": NEW_ACCESS_TOKEN, "expires_in": 3600}
    )
    entry = MockConfigEntry(domain=DOMAIN, data=_expiring_token(), unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    hub = entry.runtime_data
    assert hub.token.access_token == ACCESS_TOKEN
    # One renewal, planned for 60 seconds before the expiry.
    delays = timers.planned(hub._async_refresh_token_later)
    assert len(delays) == 1 and 8.0 <= delays[0] <= 10.0
    # It is not renewed before the timer fires...
    await hub.async_refresh_token()
    assert not aioclient_mock.mock_calls
    # ... and renewed when it does.
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done()
    assert len(aioclient_mock.mock_calls) == 1
    assert aioclient_mock.mock_calls[0][2]["refresh_token"] == "fake-refresh-token"
    assert entry.data[CONF_TOKEN]["access_token"] == NEW_ACCESS_TOKEN
    assert hub.token.access_token == NEW_ACCESS_TOKEN
    # The next renewal is planned from the new expiry (one hour).
    delays = timers.planned(hub._async_refresh_token_later)
    assert 3538.0 <= delays[-1] <= 3540.0
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done()
    assert len(aioclient_mock.mock_calls) == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_expired_login_asks_to_log_in_again(
    hass: HomeAssistant, aioclient_mock, sip_patch, timers
) -> None:
    """A refresh token that is refused starts a reauthentication and a repair."""
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": "invalid_grant"})
    entry = MockConfigEntry(domain=DOMAIN, data=_expiring_token(), unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    hub = entry.runtime_data
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done()
    assert len(aioclient_mock.mock_calls) == 1
    # Nothing else is planned: the user has to log in again (the one timer in
    # the list is the one that just fired).
    assert len(timers.planned(hub._async_refresh_token_later)) == 1
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["step_id"] for flow in flows] == ["reauth"]
    # Home Assistant created the repair for it.
    assert (
        ir.async_get(hass).async_get_issue(
            "homeassistant", f"config_entry_reauth_{DOMAIN}_{entry.entry_id}"
        )
        is not None
    )
    # The integration keeps working with the SIP account it has.
    assert hub.connected
    await hass.config_entries.async_unload(entry.entry_id)


async def test_network_failure_on_refresh_is_retried(
    hass: HomeAssistant, aioclient_mock, sip_patch, timers
) -> None:
    """No network is not a login problem: no reauthentication is started."""
    aioclient_mock.post(TOKEN_URL, exc=aiohttp.ClientConnectionError("offline"))
    entry = MockConfigEntry(domain=DOMAIN, data=_expiring_token(), unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    hub = entry.runtime_data
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done()
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert entry.data[CONF_TOKEN]["access_token"] == ACCESS_TOKEN
    # A new attempt is planned five minutes later.
    assert timers.planned(hub._async_refresh_token_later)[-1] == pytest.approx(300)
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        TOKEN_URL, json={"access_token": NEW_ACCESS_TOKEN, "expires_in": 3600}
    )
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done()
    assert len(aioclient_mock.mock_calls) == 1
    assert entry.data[CONF_TOKEN]["access_token"] == NEW_ACCESS_TOKEN
    await hass.config_entries.async_unload(entry.entry_id)


def _cert_b64(pem: str) -> str:
    der = x509.load_pem_x509_certificate(pem.encode()).public_bytes(
        serialization.Encoding.DER
    )
    return base64.b64encode(der).decode()


async def test_certificate_is_renewed_a_month_before_it_expires(
    hass: HomeAssistant, aioclient_mock, sip_patch, monkeypatch, timers
) -> None:
    """A certificate that expires in 20 days is renewed right after set-up."""
    old_cert, old_key = make_certificate(days=20)
    new_cert, new_key = make_certificate(days=365)
    # The service answers with the certificate it made for the key we send.
    monkeypatch.setattr(
        "custom_components.bticino_easykit.coordinator.generate_key_and_csr",
        lambda **kwargs: (new_key, build_csr_der(new_key, **kwargs)),
    )
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants/{PLANT_ID}",
        json={
            "plant": {"id": PLANT_ID, "ownerId": OWNER_ID, "ownerEmail": OWNER_EMAIL}
        },
    )
    aioclient_mock.post(
        f"{API_BASE_URL}/certificate/api/v1.0/ca/information/clientCerts",
        json={"receiver": "x", "cert": _cert_b64(new_cert)},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=make_entry_data(
            **{CONF_CLIENT_CERTIFICATE: old_cert, CONF_PRIVATE_KEY: old_key}
        ),
        unique_id=PLANT_ID,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    assert entry.data[CONF_CLIENT_CERTIFICATE] == old_cert
    hub = entry.runtime_data
    # The renewal is due right away: the certificate has less than 30 days left.
    when, action = timers.points[0]
    assert 0 < (when - datetime.now(UTC)).total_seconds() <= 6
    assert action == hub._async_certificate_due
    hub._async_certificate_due(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_CLIENT_CERTIFICATE] == new_cert
    assert entry.data[CONF_PRIVATE_KEY] == new_key
    assert hub.certificate_expires_at > datetime.now(UTC) + timedelta(days=300)
    # A CSR was sent for the SIP client of this Home Assistant.
    body = aioclient_mock.mock_calls[-1][2]
    assert body["template"] == "sipuser-DIY"
    assert body["sender"]["plant"]["ownerId"] == OWNER_ID
    assert body["sender"]["plant"]["id"] == PLANT_ID
    # The listener registered again with the new certificate.
    await registered(sip_patch, 4)
    await eventually(lambda: hub.connected)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_renewal_that_fails_is_retried_a_week_later(
    hass: HomeAssistant, aioclient_mock, sip_patch, timers
) -> None:
    old_cert, old_key = make_certificate(days=20)
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants/{PLANT_ID}", status=503
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=make_entry_data(
            **{CONF_CLIENT_CERTIFICATE: old_cert, CONF_PRIVATE_KEY: old_key}
        ),
        unique_id=PLANT_ID,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    hub = entry.runtime_data
    hub._async_certificate_due(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_CLIENT_CERTIFICATE] == old_cert  # unchanged
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    await eventually(lambda: hub.connected)
    # Tried again in a week.
    when, _action = timers.points[-1]
    assert (when - datetime.now(UTC)).days in (6, 7)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_certificate_for_another_key_is_refused(
    hass: HomeAssistant, aioclient_mock, sip_patch, timers
) -> None:
    """What protects the SIP connection is checked before it is trusted."""
    old_cert, old_key = make_certificate(days=20)
    other_cert, _other_key = make_certificate(days=365)
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants/{PLANT_ID}",
        json={
            "plant": {"id": PLANT_ID, "ownerId": OWNER_ID, "ownerEmail": OWNER_EMAIL}
        },
    )
    aioclient_mock.post(
        f"{API_BASE_URL}/certificate/api/v1.0/ca/information/clientCerts",
        json={"receiver": "x", "cert": _cert_b64(other_cert)},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=make_entry_data(
            **{CONF_CLIENT_CERTIFICATE: old_cert, CONF_PRIVATE_KEY: old_key}
        ),
        unique_id=PLANT_ID,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    entry.runtime_data._async_certificate_due(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_CLIENT_CERTIFICATE] == old_cert
    await eventually(lambda: entry.runtime_data.connected)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_periodic_maintenance_renews_an_expired_token(
    hass: HomeAssistant, aioclient_mock, started_entry, freezer, timers
) -> None:
    entry, _hub = started_entry
    aioclient_mock.post(
        TOKEN_URL, json={"access_token": NEW_ACCESS_TOKEN, "expires_in": 3600}
    )
    old = entry.data[CONF_TOKEN]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TOKEN: {**old, "expires_at": 1}}
    )
    # The expiry timer is captured; only the real coordinator interval can run.
    freezer.tick(MAINTENANCE_INTERVAL + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TOKEN]["access_token"] == NEW_ACCESS_TOKEN


@pytest.mark.parametrize("html", [False, True])
async def test_service_unavailable_refresh_retries_without_reauth(
    hass, aioclient_mock, started_entry, timers, html
) -> None:
    entry, hub = started_entry
    if html:
        aioclient_mock.post(TOKEN_URL, status=503, text="<html>Unavailable</html>")
    else:
        aioclient_mock.post(TOKEN_URL, status=503, json={"error": "server_error"})
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(aioclient_mock.mock_calls) == 1
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert entry.data[CONF_TOKEN]["access_token"] == ACCESS_TOKEN
    assert timers.planned(hub._async_refresh_token_later)[-1] == pytest.approx(300)

    aioclient_mock.clear_requests()
    aioclient_mock.post(
        TOKEN_URL, json={"access_token": NEW_ACCESS_TOKEN, "expires_in": 3600}
    )
    hub._async_refresh_token_later(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TOKEN]["access_token"] == NEW_ACCESS_TOKEN
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_hourly_outage_is_expected_and_schedules_retry(
    hass, aioclient_mock, started_entry, freezer, timers, caplog
) -> None:
    entry, hub = started_entry
    old = entry.data[CONF_TOKEN]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TOKEN: {**old, "expires_at": 1}}
    )
    aioclient_mock.post(TOKEN_URL, status=503, text="<html>Unavailable</html>")
    freezer.tick(MAINTENANCE_INTERVAL + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hub.last_update_success
    assert "Unexpected error fetching" not in caplog.text
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert timers.planned(hub._async_refresh_token_later)[-1] == pytest.approx(300)


@pytest.mark.parametrize("renew", [False, True])
async def test_unload_cancels_inflight_maintenance(
    hass, started_entry, timers, monkeypatch, renew
) -> None:
    """An actual scheduled task must not survive unloading the entry."""
    entry, hub = started_entry
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(*_args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    if renew:
        monkeypatch.setattr(hub, "_async_provision_certificate", blocked)
        hub._async_certificate_due(datetime.now(UTC))
    else:
        monkeypatch.setattr(hub.auth, "refresh", blocked)
        hub._async_refresh_token_later(datetime.now(UTC))
    await asyncio.wait_for(entered.wait(), 5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert cancelled.is_set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hub._maintenance_tasks
    assert not hub.connected
    assert hub._token_refresh_cancel is None
    assert hub._cert_renew_cancel is None
    planned = (len(timers.delays), len(timers.points))
    # Even a timer callback already queued when unload began is harmless.
    hub._async_refresh_token_later(datetime.now(UTC))
    hub._async_certificate_due(datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (len(timers.delays), len(timers.points)) == planned


@pytest.mark.parametrize("renew", [False, True])
async def test_unload_during_unmanaged_maintenance_does_not_resume(
    hass, started_entry, timers, monkeypatch, renew
) -> None:
    """Also guard work awaited directly rather than owned by the timer."""
    entry, hub = started_entry
    entered = asyncio.Event()
    release = asyncio.Event()
    old_data = dict(entry.data)

    async def blocked(*_args):
        entered.set()
        await release.wait()
        if renew:
            return make_certificate()
        return Token.from_dict(
            {**hub.token.to_dict(), "access_token": NEW_ACCESS_TOKEN}
        )

    start = AsyncMock()
    monkeypatch.setattr(hub.listener, "start", start)
    if renew:
        monkeypatch.setattr(hub, "_async_provision_certificate", blocked)
        task = asyncio.create_task(hub.async_renew_certificate())
    else:
        monkeypatch.setattr(hub.auth, "refresh", blocked)
        task = asyncio.create_task(hub.async_refresh_token(due=True))
    await asyncio.wait_for(entered.wait(), 5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    planned = (len(timers.delays), len(timers.points))
    release.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data == old_data
    assert (len(timers.delays), len(timers.points)) == planned
    start.assert_not_awaited()
    assert not hub.connected


@pytest.mark.parametrize("stage", ["video_close", "listener_stop", "listener_start"])
async def test_unload_during_certificate_reconnect(
    hass, started_entry, timers, monkeypatch, stage
) -> None:
    """Closing during any reconnect await must not leave a restarted listener."""
    entry, hub = started_entry
    entered = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        hub, "_async_provision_certificate", AsyncMock(return_value=make_certificate())
    )
    target, method = {
        "video_close": (hub.video, "async_close"),
        "listener_stop": (hub.listener, "stop"),
        "listener_start": (hub.listener, "start"),
    }[stage]
    original = getattr(target, method)

    async def blocked_once():
        await original()
        if not entered.is_set():
            entered.set()
            await release.wait()

    monkeypatch.setattr(target, method, blocked_once)
    task = asyncio.create_task(hub.async_renew_certificate())
    await asyncio.wait_for(entered.wait(), 5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    planned = (len(timers.delays), len(timers.points))
    release.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hub.connected
    assert hub.listener._task is None or hub.listener._task.done()
    assert (len(timers.delays), len(timers.points)) == planned


async def test_long_outage_creates_a_repair_that_goes_away_when_back(
    hass: HomeAssistant, started_entry, sip_server, timers
) -> None:
    entry, hub = started_entry
    issue_id = f"cannot_connect_{entry.entry_id}"
    hub.listener._reconnect_delay = 0.2  # the real one is 10 seconds
    sip_server.registered.clear()
    sip_server.disconnect_clients()
    await eventually(lambda: not hub.connected)
    await hass.async_block_till_done()
    assert (
        hass.states.get("binary_sensor.test_home_connected_to_bticino").state == "off"
    )
    # A repair is planned 10 minutes into the outage.
    assert timers.planned(hub._async_create_connectivity_issue) == [pytest.approx(600)]
    hub._async_create_connectivity_issue(datetime.now(UTC))
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable
    assert issue.domain == DOMAIN
    # The listener reconnects by itself (after its short delay).
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    await eventually(lambda: hub.connected)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get("binary_sensor.test_home_connected_to_bticino").state == "on"
    # A short outage does not create anything.
    assert timers.planned(hub._async_create_connectivity_issue)[-1] == pytest.approx(
        600
    )


async def test_no_secret_is_stored_outside_the_config_entry(
    hass: HomeAssistant, started_entry, hass_storage, sip_server, timers
) -> None:
    """Only the config entry holds credentials; nothing else does."""
    entry, hub = started_entry
    sip_server.push(sip_server.invite("call-1"))
    await eventually(lambda: len(hub.calls) == 1)
    photo = b"\xff\xd8" + bytes(200) + b"\xff\xd9"
    assert hub._async_store_photo(photo, attach_to_call=True)
    # The history is written shortly after a change.
    assert timers.planned(hub._async_save)[-1] == pytest.approx(0.5)
    await hub._async_save(datetime.now(UTC))
    await hass.async_block_till_done()
    key = f"{DOMAIN}_history_{entry.entry_id}"
    assert key in hass_storage
    for storage_key, data in hass_storage.items():
        if storage_key == "core.config_entries":
            continue  # the entry itself, where credentials belong
        text = json.dumps(data, default=str)
        assert SIP_PASSWORD not in text, storage_key
        assert "PRIVATE KEY" not in text, storage_key
        assert ACCESS_TOKEN not in text, storage_key
    history = hass_storage[key]["data"]
    assert history["calls"][0]["photo"].startswith("/9")  # base64 of 0xFF 0xD8


async def test_without_pyav_the_integration_works_and_says_so(
    hass: HomeAssistant, sip_patch, monkeypatch
) -> None:
    """No video and no photo without PyAV, and a repair explains it; the rest
    of the door entry system keeps working."""
    monkeypatch.setattr(
        "custom_components.bticino_easykit.coordinator.pyav_available", lambda: False
    )
    entry = add_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await registered(sip_patch)
    issue_id = f"video_unavailable_{entry.entry_id}"

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "video_unavailable"
    assert issue.is_fixable is False
    assert issue.config_entry_id == entry.entry_id

    # Rings still work.
    sip_patch.push(sip_patch.invite("call-1"))
    await eventually(lambda: len(entry.runtime_data.calls) == 1)
    assert hass.states.get("binary_sensor.test_home_ringing").state == "on"

    # PyAV is back after a restart of Home Assistant: the repair goes away.
    monkeypatch.setattr(
        "custom_components.bticino_easykit.coordinator.pyav_available", lambda: True
    )
    await hass.config_entries.async_reload(entry.entry_id)
    # Two registrations before the reload, two after it.
    await registered(sip_patch, 4)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert entry.runtime_data.connected
    await hass.config_entries.async_unload(entry.entry_id)
