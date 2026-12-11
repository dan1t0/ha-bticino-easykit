"""Cameras: who gets the photos, and the live video.

The photos are served by Home Assistant only to signed-in users. The live
video is decoded from a real SRTP stream: the fake SIP server answers the call
and a fake relay sends an H.264 stream encoded during the test.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime
import io
import json
import os
import re

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from PIL import Image
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_setup_component,
)

from custom_components.bticino_easykit.const import (
    CONF_CAMERA_ID,
    EVENT_ANSWERED_ELSEWHERE,
    EVENT_CALL,
    EVENT_RING,
)
from custom_components.bticino_easykit.protocol.sip import build_response
from custom_components.bticino_easykit.protocol.video import VideoController
from tests.conftest import PLANT_ID, eventually, make_entry_data
from tests.protocol.test_video import (
    answering_server,
    is_jpeg,
    sdp_offer,
    start_relay,
)
from tests.test_entities import (
    LAST_SNAPSHOT,
    TAKE_SNAPSHOT,
    entity_of,
    event_type_of,
    press,
    state_of,
)

SNAPSHOT = "camera.test_home_snapshot"
HISTORY_PHOTO = "camera.test_home_call_history_photo"
LIVE = "camera.test_home_live_video"
SNAPSHOT_URL = f"/api/camera_proxy/{SNAPSHOT}"
HISTORY_PHOTO_URL = f"/api/camera_proxy/{HISTORY_PHOTO}"
LIVE_URL = f"/api/camera_proxy_stream/{LIVE}"
SNAPSHOT_STREAM_URL = f"/api/camera_proxy_stream/{SNAPSHOT}"
JPEG = b"\xff\xd8" + bytes(range(256)) * 2 + b"\xff\xd9"  # moved, never decoded
OTHER_JPEG = b"\xff\xd8" + bytes(600) + b"\xff\xd9"
LIVE_BOUNDARY = "bticino-easykit-frame"
VIDEO_SIZE = (320, 240)
ELSEWHERE = 'SIP;cause=200;text="Call completed elsewhere"'


@pytest.fixture
async def client(hass: HomeAssistant, hass_client) -> AsyncIterator:
    """A browser signed in to Home Assistant."""
    assert await async_setup_component(hass, "http", {})
    yield await hass_client()


def boundary_of(response) -> bytes:
    """The marker that separates the frames of a multipart stream."""
    for parameter in response.headers["Content-Type"].split(";")[1:]:
        name, _, value = parameter.strip().partition("=")
        if name == "boundary":
            # Home Assistant declares the marker of its still streams with the
            # two leading dashes already in it.
            marker = value.strip('"').encode()
            return marker if marker.startswith(b"--") else b"--" + marker
    raise AssertionError(response.headers["Content-Type"])


def frames_in(buffer: bytes, boundary: bytes) -> list[bytes]:
    """The whole frames at the start of what was received so far."""
    frames: list[bytes] = []
    for part in buffer.split(boundary)[1:]:
        head, separator, body = part.partition(b"\r\n\r\n")
        if not separator:
            break
        match = re.search(rb"content-length:\s*(\d+)", head, re.IGNORECASE)
        assert match, head
        length = int(match[1])
        if len(body) < length + 2:
            break  # not completely received yet
        frames.append(body[:length])
    return frames


async def read_frames(response, count: int, timeout: float = 20.0) -> list[bytes]:
    """Read the first ``count`` frames of a multipart stream ([] if it ended)."""
    boundary = boundary_of(response)
    buffer = b""

    async def _read() -> None:
        nonlocal buffer
        while len(frames_in(buffer, boundary)) < count:
            chunk = await response.content.read(65536)
            if not chunk:
                return  # the stream ended
            buffer += chunk

    await asyncio.wait_for(_read(), timeout)
    return frames_in(buffer, boundary)[:count]


def image_size(jpeg: bytes) -> tuple[int, int]:
    """Size of a JPEG image, which must be readable."""
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        return image.size


def files_under(folder: str) -> list[str]:
    """Every file below a folder."""
    return [
        os.path.join(root, name)
        for root, _dirs, names in os.walk(folder)
        for name in names
    ]


def files_containing(files: list[str], needle: bytes) -> list[str]:
    """The files that contain these bytes."""
    found = []
    for path in files:
        with open(path, "rb") as stored:
            if needle in stored.read():
                found.append(path)
    return found


async def be_event(hass: HomeAssistant, event_type: str) -> None:
    """Wait until the call event reports ``event_type``."""
    await eventually(lambda: event_type_of(hass) == event_type)


# --- The photos -----------------------------------------------------------------


async def test_photos_are_served_only_to_signed_in_users(
    started_entry, client, hass_client_no_auth
) -> None:
    started_entry[1]._async_store_photo(JPEG, attach_to_call=False)

    # Without credentials Home Assistant answers 403 (not 401, so that it does
    # not count as a failed login); with wrong credentials 401.
    visitor = await hass_client_no_auth()
    for url in (SNAPSHOT_URL, LIVE_URL, SNAPSHOT_STREAM_URL):
        response = await visitor.get(url)
        assert response.status == 403
        response.close()
        response = await visitor.get(url, headers={"Authorization": "Bearer wrong"})
        assert response.status == 401
        response.close()

    response = await client.get(SNAPSHOT_URL)
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("image/jpeg")
    assert await response.read() == JPEG


async def test_photos_are_kept_in_the_storage_and_nowhere_else(
    hass: HomeAssistant, started_entry, hass_storage, sip_server
) -> None:
    """The add-on wrote its photos to "www", where Home Assistant serves every
    file to anybody without a login. Here the only copy is in the storage."""
    hub = started_entry[1]
    sip_server.push(sip_server.invite("call-1"))
    await eventually(lambda: len(hub.calls) == 1)
    hub._async_store_photo(JPEG, attach_to_call=True)
    # The history is written half a second after a change.
    await asyncio.sleep(0.7)
    await hass.async_block_till_done()

    history = f"bticino_easykit_history_{hub.entry.entry_id}"
    encoded = base64.b64encode(JPEG)
    assert encoded in json.dumps(hass_storage[history]).encode()
    for key, data in hass_storage.items():
        if key != history:
            assert encoded not in json.dumps(data).encode(), key
    files = await hass.async_add_executor_job(files_under, hass.config.path())
    assert not await hass.async_add_executor_job(files_containing, files, JPEG)
    assert not await hass.async_add_executor_job(files_containing, files, encoded)
    assert not any(f"{os.sep}www{os.sep}" in path for path in files)


async def test_the_snapshot_camera_shows_the_last_photo(
    hass: HomeAssistant, started_entry, client
) -> None:
    hub = started_entry[1]
    # No photo yet: there is nothing to show.
    response = await client.get(SNAPSHOT_URL)
    assert response.status == 500

    hub._async_store_photo(JPEG, attach_to_call=False)
    response = await client.get(SNAPSHOT_URL)
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("image/jpeg")
    assert await response.read() == JPEG
    assert state_of(hass, LAST_SNAPSHOT) != "unknown"

    # A newer photo replaces it.
    hub._async_store_photo(OTHER_JPEG, attach_to_call=False)
    response = await client.get(SNAPSHOT_URL)
    assert await response.read() == OTHER_JPEG


async def test_the_history_camera_shows_the_photo_of_the_chosen_call(
    hass: HomeAssistant, started_entry, client, sip_server
) -> None:
    hub = started_entry[1]
    sip_server.push(sip_server.invite("call-a"))
    await eventually(lambda: len(hub.calls) == 1)
    first = hub.calls[0].call_id
    hub._async_store_photo(JPEG, attach_to_call=True)

    sip_server.push(sip_server.invite("call-b"))
    await eventually(lambda: len(hub.calls) == 2)
    second = hub.calls[0].call_id
    hub._async_store_photo(OTHER_JPEG, attach_to_call=True)

    sip_server.push(sip_server.invite("call-c"))  # nobody photographed this one
    await eventually(lambda: len(hub.calls) == 3)

    # The newest call is shown first, and it has no photo.
    response = await client.get(HISTORY_PHOTO_URL)
    assert response.status == 500
    for call_id, photo in ((second, OTHER_JPEG), (first, JPEG), (second, OTHER_JPEG)):
        await hub.async_select_call(call_id)
        response = await client.get(HISTORY_PHOTO_URL)
        assert response.status == 200
        assert await response.read() == photo
    # Asking for a photo never starts a video call.
    assert not sip_server.requests("INVITE")


async def test_the_photo_cameras_can_be_shown_where_a_stream_is_expected(
    started_entry, client, sip_server
) -> None:
    started_entry[1]._async_store_photo(JPEG, attach_to_call=False)
    response = await client.get(SNAPSHOT_STREAM_URL)
    try:
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        assert await read_frames(response, 2) == [JPEG, JPEG]
    finally:
        response.close()
    assert not sip_server.requests("INVITE")


# --- The live video ----------------------------------------------------------------


async def test_live_video_starts_with_the_first_viewer_and_ends_with_the_last(
    hass: HomeAssistant, started_entry, sip_server, h264_stream, client
) -> None:
    hub = started_entry[1]
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    hub._async_store_photo(JPEG, attach_to_call=False)
    live = entity_of(hass, LIVE)
    assert live.is_streaming is False
    assert not sip_server.requests("INVITE")

    async with client.get(LIVE_URL) as response:
        assert response.status == 200
        assert response.headers["Content-Type"] == (
            f"multipart/x-mixed-replace; boundary={LIVE_BOUNDARY}"
        )
        assert response.headers["Cache-Control"] == "no-store, no-cache"
        # The last photo comes first, so the viewer does not wait for the call.
        frames = await read_frames(response, 4)
        assert frames[0] == JPEG
        assert all(is_jpeg(frame) for frame in frames[1:])
        assert image_size(frames[1]) == VIDEO_SIZE
        # While somebody watches, one call is running.
        assert live.is_streaming is True
        assert hub.video.is_watching()
        assert state_of(hass, LIVE) == "streaming"
        stream = hub.video.stream
        assert stream is not None and stream.viewer_count == 1
        assert set(calls) == {calls[0]}  # one dialog: a challenge and its answer
        # The still image of the live camera is the last frame of the video.
        frame = await live.async_camera_image()
        assert frame == stream.last_frame and is_jpeg(frame)
    # The viewer is gone: the call is hung up.
    await eventually(lambda: hub.video.stream is None, timeout=8)
    await eventually(lambda: state_of(hass, LIVE) == "idle")
    assert live.is_streaming is False
    # Without a live frame, the still is the last photo again.
    assert await live.async_camera_image() == JPEG
    await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    assert sip_server.requests("BYE")[0].call_id == calls[0]
    await relay.stop()


async def test_two_viewers_share_one_call(
    started_entry, sip_server, h264_stream, client
) -> None:
    hub = started_entry[1]
    relay = await start_relay(h264_stream)
    answering_server(sip_server, relay, relay.inline_key, [])
    first = await client.get(LIVE_URL)
    try:
        await read_frames(first, 2)
        second = await client.get(LIVE_URL)
        try:
            await read_frames(second, 2)
            stream = hub.video.stream
            assert stream is not None and stream.viewer_count == 2
            # One challenge and one answer: a single call for both.
            assert len(sip_server.requests("INVITE")) == 2
        finally:
            second.close()
        await eventually(
            lambda: hub.video.stream is not None and hub.video.stream.viewer_count == 1
        )
        assert not sip_server.requests("BYE")
        assert await read_frames(first, 1)  # the first viewer keeps the video
    finally:
        first.close()
    await eventually(lambda: hub.video.stream is None, timeout=8)
    await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    await relay.stop()


async def test_a_snapshot_taken_while_somebody_watches_needs_no_second_call(
    hass: HomeAssistant, started_entry, sip_server, h264_stream, client
) -> None:
    hub = started_entry[1]
    relay = await start_relay(h264_stream)
    answering_server(sip_server, relay, relay.inline_key, [])
    async with client.get(LIVE_URL) as response:
        await read_frames(response, 3)
        await press(hass, TAKE_SNAPSHOT)
        await eventually(lambda: hub.last_photo is not None)
        assert is_jpeg(hub.last_photo)
        assert image_size(hub.last_photo) == VIDEO_SIZE
        assert state_of(hass, LAST_SNAPSHOT) != "unknown"
        assert len(sip_server.requests("INVITE")) == 2  # the call of the viewer
    await eventually(lambda: hub.video.stream is None, timeout=8)
    await relay.stop()


async def test_when_the_panel_is_busy_the_viewer_waits_then_gives_up(
    started_entry, sip_server, client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While somebody talks on the indoor monitor the panel answers "busy"."""
    hub = started_entry[1]
    monkeypatch.setattr(VideoController, "BUSY_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(VideoController, "BUSY_RETRY_ATTEMPTS", 3)
    dialled = 0

    def busy(message, writer) -> None:
        nonlocal dialled
        dialled += 1
        writer.write(build_response(486, "Busy Here", message, to_tag="busy"))

    sip_server.on_request = busy
    hub.video.call_in_progress = True
    async with client.get(LIVE_URL) as response:
        assert response.status == 200
        assert boundary_of(response) == f"--{LIVE_BOUNDARY}".encode()
        # The stream ends without a frame once the controller stops trying.
        assert await read_frames(response, 1, timeout=15) == []
    assert dialled == 3  # one dial per attempt, as during a conversation
    assert hub.video.stream is None
    assert "486" in (hub.video.last_error or "")
    assert not sip_server.requests("BYE")  # there was never a call to hang up


# --- The video of a ring ------------------------------------------------------------


async def test_the_video_of_a_ring_gives_the_photo_of_the_visitor(
    hass: HomeAssistant, started_entry, sip_server, h264_stream, client, timers
) -> None:
    """Like the app: the video comes while it rings, and the call is not taken."""
    hub = started_entry[1]
    relay = await start_relay(h264_stream)
    events = async_capture_events(hass, EVENT_CALL)
    sip_server.push(
        sip_server.invite("call-p", sdp=sdp_offer(relay.port, relay.inline_key))
    )
    await eventually(lambda: hub.video.preview_active)
    await be_event(hass, EVENT_RING)
    # The panel is told that we ring and already receive its video...
    assert len(sip_server.responses(180)) == 1
    assert len(sip_server.responses(183)) == 1
    assert b"m=video" in sip_server.responses(183)[0].body
    # ... and we did not call it ourselves.
    assert not sip_server.requests("INVITE")
    # A preview is not "somebody watches the live video".
    live = entity_of(hass, LIVE)
    assert live.is_streaming is False
    assert state_of(hass, LIVE) == "idle"
    assert timers.planned(hub._async_preview_photo_later) == [2.5]

    # 2.5 seconds into the ring, a frame of the preview becomes the photo.
    hub._async_preview_photo_later(datetime.now(UTC))
    await eventually(lambda: hub.last_photo is not None, timeout=15)
    assert is_jpeg(hub.last_photo) and image_size(hub.last_photo) == VIDEO_SIZE
    assert hub.calls[0].photo == hub.last_photo
    response = await client.get(HISTORY_PHOTO_URL)
    assert response.status == 200
    assert await response.read() == hub.last_photo
    assert state_of(hass, LAST_SNAPSHOT) != "unknown"
    assert not hub._photo_pending  # no photo will be forced after the call

    # Somebody answers on the indoor monitor. The invitation had no final
    # answer yet, so it is terminated (200 for the CANCEL, 487 for the INVITE)
    # and the video is released, as the add-on does: no call has to be hung up.
    sip_server.push(sip_server.cancel("call-p", reason=ELSEWHERE))
    await eventually(lambda: not hub.video.preview_active)
    await eventually(lambda: hub.video.stream is None)
    assert len(sip_server.responses(200)) == 1
    assert [message.call_id for message in sip_server.responses(487)] == ["call-p"]
    assert not sip_server.requests("BYE")
    await be_event(hass, EVENT_ANSWERED_ELSEWHERE)
    assert [event.data["event_type"] for event in events] == [
        EVENT_RING,
        EVENT_ANSWERED_ELSEWHERE,
    ]
    assert not sip_server.requests("INVITE")
    await relay.stop()


async def test_a_ring_without_video_starts_nothing(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    hub = started_entry[1]
    sip_server.push(sip_server.invite("call-1"))  # no video in the invitation
    await be_event(hass, EVENT_RING)
    await asyncio.sleep(0.1)
    assert hub.video.stream is None
    assert not sip_server.responses(183)
    assert entity_of(hass, LIVE).is_streaming is False


# --- A door entry system without a camera -------------------------------------------


async def test_without_a_camera_there_is_no_photo_and_no_video(
    hass: HomeAssistant, sip_patch
) -> None:
    data = make_entry_data(**{CONF_CAMERA_ID: None})
    entry = MockConfigEntry(domain="bticino_easykit", data=data, unique_id=PLANT_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.wait_for(sip_patch.registered.wait(), 10)
    hub = entry.runtime_data
    assert hub.camera_id is None
    assert not [state for state in hass.states.async_all() if state.domain == "camera"]

    with pytest.raises(HomeAssistantError) as info:
        await hub.async_take_snapshot()
    assert info.value.translation_domain == "bticino_easykit"
    assert info.value.translation_key == "no_camera"

    # A ring is reported, but no video is ever asked.
    sip_patch.push(sip_patch.invite("call-1"))
    await be_event(hass, EVENT_RING)
    await asyncio.sleep(0.1)
    assert hub.last_photo is None
    assert not sip_patch.requests("INVITE")
    assert await hass.config_entries.async_unload(entry.entry_id)
