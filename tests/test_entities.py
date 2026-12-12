"""Entities: what the user sees for a ring, a call, a photo and a lock."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import async_capture_events, async_fire_time_changed

from custom_components.bticino_easykit.const import (
    ATTR_CALLS,
    ATTR_UNSEEN_CALLS,
    CONF_RING_PREVIEW,
    DOMAIN,
    EVENT_ANSWERED_ELSEWHERE,
    EVENT_CALL,
    EVENT_LOCK_OPENED,
    EVENT_MISSED_CALL,
    EVENT_RING,
)
from custom_components.bticino_easykit.protocol.sip import build_response
from tests.conftest import LOCK_GATE_ID, eventually
from tests.protocol.test_video import answering_server, is_jpeg, start_relay

RINGING = "binary_sensor.test_home_ringing"
CALL_PROGRESS = "binary_sensor.test_home_call_in_progress"
CONNECTED = "binary_sensor.test_home_connected_to_bticino"
EVENT = "event.test_home_call"
HISTORY = "sensor.test_home_call_history"
LAST_CALL = "sensor.test_home_last_call"
LAST_SNAPSHOT = "sensor.test_home_last_snapshot"
TAKE_SNAPSHOT = "button.test_home_take_snapshot"
CLEAR_HISTORY = "button.test_home_clear_call_history"
MARK_SEEN = "button.test_home_mark_all_calls_as_seen"
OPEN_GATE = "button.test_home_open_cancello"
OPEN_DOOR = "button.test_home_open_porta"
HISTORY_ENTRY = "select.test_home_call_history_entry"
PREVIEW = "switch.test_home_video_preview_while_ringing"
LOGIN_EXPIRES = "sensor.test_home_login_expires"
CERTIFICATE_EXPIRES = "sensor.test_home_certificate_expires"

ELSEWHERE = 'SIP;cause=200;text="Call completed elsewhere"'
TIMEOUT = 'SIP;cause=480;text="Request Timeout"'
DISABLED_BY_DEFAULT = er.RegistryEntryDisabler.INTEGRATION


def state_of(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return None if state is None else state.state


def event_type_of(hass: HomeAssistant) -> str | None:
    """The type of the last call event (its state is when it happened)."""
    state = hass.states.get(EVENT)
    return None if state is None else state.attributes.get("event_type")


async def be(hass: HomeAssistant, entity_id: str, value: str) -> None:
    """Wait until an entity has a state that is not a restored placeholder."""
    await eventually(lambda: state_of(hass, entity_id) == value)
    assert hass.states.get(entity_id).attributes.get("restored") is not True


async def be_event(hass: HomeAssistant, event_type: str) -> None:
    """Wait until the call event reports ``event_type``."""
    await eventually(lambda: event_type_of(hass) == event_type)


def entity_of(hass: HomeAssistant, entity_id: str):
    """The entity object behind an entity id, or None until it is added."""
    for platform in async_get_platforms(hass, DOMAIN):
        for entity in platform.entities.values():
            if entity.entity_id == entity_id:
                return entity
    return None


async def wait_entity(hass: HomeAssistant, entity_id: str):
    """Wait until the entity behind an entity id is added."""

    async def _wait():
        while (entity := entity_of(hass, entity_id)) is None:
            await asyncio.sleep(0.01)
        return entity

    return await asyncio.wait_for(_wait(), 10)


async def press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )


# --- Calls --------------------------------------------------------------------------


async def test_ring_then_missed_call(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """Ring, nobody answers: the entities and the event tell the story."""
    hub = started_entry[1]
    events = async_capture_events(hass, EVENT_CALL)
    assert state_of(hass, RINGING) == "off"
    assert state_of(hass, HISTORY) == "0"
    assert state_of(hass, LAST_CALL) == "unknown"

    sip_server.push(sip_server.invite("call-1"))
    await be(hass, RINGING, "on")
    await be_event(hass, EVENT_RING)
    await be(hass, HISTORY, "1")
    assert state_of(hass, CALL_PROGRESS) == "off"
    history = hass.states.get(HISTORY).attributes
    assert history[ATTR_UNSEEN_CALLS] == 1
    # The times of the event, the sensor and the history agree (the sensor
    # shows whole seconds).
    event_time = datetime.fromisoformat(state_of(hass, EVENT))
    assert abs(
        datetime.fromisoformat(state_of(hass, LAST_CALL)) - event_time
    ) < timedelta(seconds=1)
    assert abs(
        datetime.fromisoformat(history[ATTR_CALLS][0]["time"]) - event_time
    ) < timedelta(seconds=1)
    assert abs(event_time - dt_util.utcnow()) < timedelta(seconds=5)
    assert history[ATTR_CALLS] == [
        {
            "time": history[ATTR_CALLS][0]["time"],
            "outcome": "ringing",
            "unseen": True,
            "has_photo": False,
        }
    ]

    # Nobody answers. The real timeout comes after about 30 seconds.
    hub._ring_started_at = dt_util.utcnow() - timedelta(seconds=40)
    sip_server.push(sip_server.cancel("call-1", reason=TIMEOUT))
    await be_event(hass, EVENT_MISSED_CALL)
    await eventually(lambda: not hub.ringing)
    await be(hass, RINGING, "off")
    assert state_of(hass, CALL_PROGRESS) == "off"
    history = hass.states.get(HISTORY).attributes
    assert history[ATTR_CALLS][0]["outcome"] == "missed"
    assert history[ATTR_UNSEEN_CALLS] == 1
    assert [event.data["event_type"] for event in events] == [
        EVENT_RING,
        EVENT_MISSED_CALL,
    ]


async def test_answered_on_another_device(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    events = async_capture_events(hass, EVENT_CALL)
    sip_server.push(sip_server.invite("call-2"))
    await be(hass, RINGING, "on")
    sip_server.push(sip_server.cancel("call-2", reason=ELSEWHERE))
    await be_event(hass, EVENT_ANSWERED_ELSEWHERE)
    await be(hass, CALL_PROGRESS, "on")
    await be(hass, RINGING, "off")
    assert hass.states.get(HISTORY).attributes[ATTR_CALLS][0]["outcome"] == "answered"
    assert [event.data["event_type"] for event in events] == [
        EVENT_RING,
        EVENT_ANSWERED_ELSEWHERE,
    ]
    assert hub.video.call_in_progress is True
    # "Call in progress" clears by itself after 3 minutes (safety limit).
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=181))
    await eventually(lambda: state_of(hass, CALL_PROGRESS) == "off")
    assert hub.video.call_in_progress is False


async def test_short_ring_cancelled_without_reason_was_answered_on_the_monitor(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """BTicino says "missed" for that too; a short ring means somebody answered."""
    events = async_capture_events(hass, EVENT_CALL)
    sip_server.push(sip_server.invite("call-3"))
    await be(hass, RINGING, "on")
    sip_server.push(sip_server.cancel("call-3"))
    await be_event(hass, EVENT_ANSWERED_ELSEWHERE)
    await be(hass, CALL_PROGRESS, "on")
    assert hass.states.get(HISTORY).attributes[ATTR_CALLS][0]["outcome"] == "answered"
    assert [event.data["event_type"] for event in events] == [
        EVENT_RING,
        EVENT_ANSWERED_ELSEWHERE,
    ]


async def test_bye_ends_the_ring(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    sip_server.push(sip_server.invite("call-4"))
    await be(hass, RINGING, "on")
    sip_server.push(sip_server.bye("call-4"))
    await eventually(lambda: state_of(hass, RINGING) == "off")
    # No outcome is invented: the server did not say how the call ended.
    assert hass.states.get(HISTORY).attributes[ATTR_CALLS][0]["outcome"] == "ringing"
    assert event_type_of(hass) == EVENT_RING


async def test_a_ring_clears_by_itself_after_a_minute(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    sip_server.push(sip_server.invite("call-5"))
    await be(hass, RINGING, "on")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await eventually(lambda: state_of(hass, RINGING) == "off")
    assert event_type_of(hass) == EVENT_RING  # no outcome was invented


async def test_the_server_repeating_an_invite_is_one_call(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    events = async_capture_events(hass, EVENT_CALL)
    sip_server.push(sip_server.invite("call-6"))
    sip_server.push(sip_server.invite("call-6"))
    await be(hass, RINGING, "on")
    await asyncio.sleep(0.1)
    assert state_of(hass, HISTORY) == "1"
    assert [event.data["event_type"] for event in events] == [EVENT_RING]


async def test_two_calls_one_after_the_other(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    sip_server.push(sip_server.invite("call-7a"))
    await be(hass, RINGING, "on")
    hub._ring_started_at = dt_util.utcnow() - timedelta(seconds=40)
    sip_server.push(sip_server.cancel("call-7a", reason=TIMEOUT))
    await be_event(hass, EVENT_MISSED_CALL)
    sip_server.push(sip_server.invite("call-7b"))
    await be(hass, RINGING, "on")
    assert event_type_of(hass) == EVENT_RING
    sip_server.push(sip_server.cancel("call-7b", reason=ELSEWHERE))
    await be_event(hass, EVENT_ANSWERED_ELSEWHERE)
    await be(hass, HISTORY, "2")
    history = hass.states.get(HISTORY).attributes
    assert [call["outcome"] for call in history[ATTR_CALLS]] == ["answered", "missed"]
    assert history[ATTR_UNSEEN_CALLS] == 2


async def test_the_ring_is_the_standard_doorbell_event(
    hass: HomeAssistant, started_entry
) -> None:
    """Home Assistant requires the standard type from every doorbell entity."""
    from homeassistant.components.event import DoorbellEventType

    assert EVENT_RING == DoorbellEventType.RING
    types = entity_of(hass, EVENT).event_types
    assert types[0] == DoorbellEventType.RING
    assert set(types) == {EVENT_RING, EVENT_MISSED_CALL, EVENT_ANSWERED_ELSEWHERE}
    # The attribute names of the event are the ones Home Assistant documents.
    assert hass.states.get(EVENT).attributes["event_types"] == list(types)


async def test_connectivity_sensor_follows_the_listener(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    connected = hass.states.get(CONNECTED)
    assert connected.state == "on"
    assert connected.attributes["device_class"] == "connectivity"
    hub.listener._reconnect_delay = 0.2
    sip_server.registered.clear()
    sip_server.disconnect_clients()
    await be(hass, CONNECTED, "off")
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    await be(hass, CONNECTED, "on")


# --- History ------------------------------------------------------------------------


async def test_push_updates_are_immediate_and_listener_cleanup_stops_maintenance(
    hass: HomeAssistant, started_entry
) -> None:
    entry, hub = started_entry
    assert hub._listeners
    assert hub._unsub_refresh is not None
    hub.ringing = True
    hub._async_notify()
    assert state_of(hass, RINGING) == "on"
    hub.ringing = False
    hub._async_notify()
    assert state_of(hass, RINGING) == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hub._listeners
    assert hub._unsub_refresh is None
    hub.ringing = True
    hub._async_notify()
    assert hass.states.get(RINGING).attributes.get("restored") is True


async def test_history_buttons_and_select(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    for index in range(12):
        sip_server.push(sip_server.invite(f"call-h{index}"))
        await be(hass, HISTORY, str(min(index + 1, 10)))
    # Only the last ten are kept.
    assert len(hub.calls) == 10
    assert event_type_of(hass) == EVENT_RING
    assert len(hass.states.get(HISTORY).attributes[ATTR_CALLS]) == 10
    assert hass.states.get(HISTORY).attributes[ATTR_UNSEEN_CALLS] == 10

    await press(hass, MARK_SEEN)
    assert hass.states.get(HISTORY).attributes[ATTR_UNSEEN_CALLS] == 0

    select = hass.states.get(HISTORY_ENTRY)
    options = select.attributes["options"]
    assert len(options) == 10
    # Every option is different, even for calls that came in the same second.
    assert len(set(options)) == 10
    assert "(ringing)" in options[0] and " " in options[0]  # time, outcome
    assert select.state == options[0]  # the newest is shown by default
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": HISTORY_ENTRY, "option": options[3]},
        blocking=True,
    )
    await eventually(lambda: state_of(hass, HISTORY_ENTRY) == options[3])
    assert hub.selected_call_id == hub.calls[3].call_id

    await press(hass, CLEAR_HISTORY)
    await be(hass, HISTORY, "0")
    assert hub.calls == []
    assert state_of(hass, HISTORY_ENTRY) == "unknown"
    assert hass.states.get(HISTORY_ENTRY).attributes["options"] == []
    assert state_of(hass, LAST_CALL) != "unknown"  # says when the last call was


# --- Locks --------------------------------------------------------------------------


async def test_lock_buttons_are_disabled_until_enabled(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """Opening a door is never a side effect of installing the integration."""
    entry, hub = started_entry
    registry = er.async_get(hass)
    for entity_id, suffix in ((OPEN_GATE, "open_cancello"), (OPEN_DOOR, "open_porta")):
        registered = registry.async_get(entity_id)
        assert registered.disabled_by is DISABLED_BY_DEFAULT
        assert state_of(hass, entity_id) is None
        assert registered.unique_id == f"{hub.plant_id}_{suffix}"
    assert not sip_server.requests("MESSAGE")

    # The user enables the pedestrian gate only, and the entry is reloaded.
    registry.async_update_entity(OPEN_GATE, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await eventually(lambda: entry.runtime_data.connected)
    hub = entry.runtime_data
    assert hass.states.get(OPEN_GATE) is not None
    assert state_of(hass, OPEN_DOOR) is None

    opened = async_capture_events(hass, EVENT_LOCK_OPENED)

    def answer(message, writer) -> None:
        writer.write(build_response(200, "OK", message, to_tag="relay"))

    sip_server.on_request = answer
    assert hass.states.get(OPEN_GATE).name == "Test home Open Cancello"
    assert hass.states.get(OPEN_GATE).attributes["icon"] == "mdi:boom-gate-up"
    await press(hass, OPEN_GATE)
    await eventually(lambda: len(sip_server.requests("MESSAGE")) == 1)
    body = json.loads(sip_server.last("MESSAGE").body)
    assert body["method"] == "lock.setStatus"
    assert body["params"][0]["receiver"]["plant"]["coal"]["id"] == LOCK_GATE_ID
    assert body["params"][0]["status"] == "open"
    await eventually(lambda: len(opened) == 1)
    # An automation can say which door was opened, and by which button.
    assert opened[0].data == {
        "lock_id": LOCK_GATE_ID,
        "lock_name": "Cancello",
        "entity_id": OPEN_GATE,
    }
    # A second tap right away does not send the command to the bus again.
    await press(hass, OPEN_GATE)
    await asyncio.sleep(0.1)
    assert len(sip_server.requests("MESSAGE")) == 1
    assert len(opened) == 1


async def test_concurrent_presses_send_one_open_command(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """Two presses at the same instant are one command on the bus."""
    hub = started_entry[1]

    def answer(message, writer) -> None:
        writer.write(build_response(200, "OK", message, to_tag="relay"))

    sip_server.on_request = answer
    opened = async_capture_events(hass, EVENT_LOCK_OPENED)
    await asyncio.gather(
        hub.async_open_lock(LOCK_GATE_ID), hub.async_open_lock(LOCK_GATE_ID)
    )
    await asyncio.sleep(0.1)
    assert len(sip_server.requests("MESSAGE")) == 1
    assert len(opened) == 1


async def test_a_failed_open_command_frees_the_lock_for_a_retry(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    answers = iter([(403, "Forbidden"), (200, "OK")])

    def answer(message, writer) -> None:
        code, reason = next(answers)
        writer.write(build_response(code, reason, message, to_tag="relay"))

    sip_server.on_request = answer
    with pytest.raises(HomeAssistantError):
        await hub.async_open_lock(LOCK_GATE_ID)
    await hub.async_open_lock(LOCK_GATE_ID)
    assert len(sip_server.requests("MESSAGE")) == 2


async def test_only_the_locks_of_this_plant_can_be_opened(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """Nothing inside Home Assistant can send an open command to another id."""
    hub = started_entry[1]
    with pytest.raises(HomeAssistantError) as info:
        await hub.async_open_lock("00000000-0000-0000-0000-000000000000")
    assert info.value.translation_domain == DOMAIN
    assert info.value.translation_key == "unknown_lock"
    assert not sip_server.requests("MESSAGE")


async def test_a_refused_open_command_is_reported(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    entry = started_entry[0]
    er.async_get(hass).async_update_entity(OPEN_DOOR, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await eventually(lambda: entry.runtime_data.connected)

    def refuse(message, writer) -> None:
        writer.write(build_response(403, "Forbidden", message, to_tag="relay"))

    sip_server.on_request = refuse
    opened = async_capture_events(hass, EVENT_LOCK_OPENED)
    with pytest.raises(HomeAssistantError) as info:
        await press(hass, OPEN_DOOR)
    assert info.value.translation_domain == DOMAIN
    assert info.value.translation_key == "open_failed"
    assert not opened


# --- Settings -----------------------------------------------------------------------


async def test_preview_switch(hass: HomeAssistant, started_entry) -> None:
    entry, hub = started_entry
    assert state_of(hass, PREVIEW) == "on"
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": PREVIEW}, blocking=True
    )
    assert state_of(hass, PREVIEW) == "off"
    assert entry.options == {CONF_RING_PREVIEW: False}
    assert hub.ring_preview is False
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": PREVIEW}, blocking=True
    )
    assert entry.options == {CONF_RING_PREVIEW: True}
    assert entry.state is ConfigEntryState.LOADED  # no reload needed


async def test_expiry_sensors_are_diagnostic_and_disabled(
    hass: HomeAssistant, started_entry
) -> None:
    entry = started_entry[0]
    registry = er.async_get(hass)
    for entity_id in (LOGIN_EXPIRES, CERTIFICATE_EXPIRES):
        assert registry.async_get(entity_id).disabled_by is DISABLED_BY_DEFAULT
        assert (
            registry.async_get(entity_id).entity_category
            is er.EntityCategory.DIAGNOSTIC
        )
        registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await eventually(lambda: entry.runtime_data.connected)
    login = hass.states.get(LOGIN_EXPIRES)
    certificate = hass.states.get(CERTIFICATE_EXPIRES)
    assert login.attributes["device_class"] == "timestamp"
    assert datetime.fromisoformat(login.state) == entry.runtime_data.token_expires_at
    assert (
        datetime.fromisoformat(certificate.state)
        == entry.runtime_data.certificate_expires_at
    )
    assert datetime.fromisoformat(certificate.state) > datetime.fromisoformat(
        login.state
    )


# --- Photos -------------------------------------------------------------------------


async def test_snapshot_button(
    hass: HomeAssistant, started_entry, sip_server, h264_stream
) -> None:
    hub = started_entry[1]
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    try:
        assert state_of(hass, LAST_SNAPSHOT) == "unknown"
        await press(hass, TAKE_SNAPSHOT)
        await eventually(lambda: hub.last_photo is not None)
        assert is_jpeg(hub.last_photo)
        await eventually(lambda: state_of(hass, LAST_SNAPSHOT) != "unknown")
        # A manual snapshot is not a call: nothing is added to the history.
        assert state_of(hass, HISTORY) == "0"
        # The panel was called once and released right away.
        await eventually(lambda: len(sip_server.requests("BYE")) == 1)
        assert hub.video.stream is None
    finally:
        await relay.stop()


async def test_snapshot_fails_cleanly_when_the_panel_is_busy(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]

    async def busy(message, writer) -> None:
        writer.write(build_response(486, "Busy Here", message, to_tag="relay"))

    sip_server.on_request = busy
    with pytest.raises(HomeAssistantError) as info:
        await press(hass, TAKE_SNAPSHOT)
    assert info.value.translation_domain == DOMAIN
    assert info.value.translation_key == "snapshot_failed"
    assert hub.last_photo is None
    assert hub.video.stream is None
