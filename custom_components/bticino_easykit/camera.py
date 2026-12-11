"""Cameras: the last snapshot, a photo from the history, and the live video."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from aiohttp import web
from homeassistant.components.camera import Camera, CameraEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BticinoEntry, BticinoHub
from .entity import BticinoEntityBase
from .protocol import BticinoError

# How recent the last frame of the live stream must be to be used as a still.
LIVE_STILL_MAX_AGE = 60.0
# How often the live stream checks whether the viewer is still there.
KEEPALIVE_SECONDS = 10.0
BOUNDARY = "bticino-easykit-frame"


@dataclass(frozen=True, kw_only=True)
class BticinoCameraDescription(CameraEntityDescription):
    """A camera whose still image comes from the hub."""

    image_fn: Callable[[BticinoHub], bytes | None]


def _live_still(hub: BticinoHub) -> bytes | None:
    """Last frame of the live stream when fresh, otherwise the last photo."""
    stream = hub.video.stream
    if (
        stream is not None
        and (frame := stream.last_frame) is not None
        and stream.last_frame_age < LIVE_STILL_MAX_AGE
    ):
        return frame
    return hub.last_photo


CAMERAS = (
    BticinoCameraDescription(
        key="snapshot",
        translation_key="snapshot",
        icon="mdi:doorbell-video",
        image_fn=lambda hub: hub.last_photo,
    ),
    BticinoCameraDescription(
        key="history_photo",
        translation_key="history_photo",
        icon="mdi:history",
        image_fn=lambda hub: hub.selected_call.photo if hub.selected_call else None,
    ),
    BticinoCameraDescription(
        key="live",
        translation_key="live",
        icon="mdi:cctv",
        image_fn=_live_still,
    ),
)


class BticinoCamera(BticinoEntityBase, Camera):
    """A camera whose image is a photo kept by the hub.

    Showing it, also where a dashboard asks for a "stream" (Home Assistant then
    repeats the still image), never calls the entrance panel.
    """

    entity_description: BticinoCameraDescription

    def __init__(self, hub: BticinoHub, description: BticinoCameraDescription) -> None:
        """Create the camera."""
        super().__init__(hub=hub, unique_suffix=description.key)
        self.entity_description = description

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the still image. Fetching it never starts a video call."""
        return self.entity_description.image_fn(self.hub)


class BticinoLiveCamera(BticinoCamera):
    """The live video, served as Motion JPEG while somebody watches."""

    @property
    def is_streaming(self) -> bool:
        """Return whether the live video is being sent right now."""
        return self.hub.video.is_watching()

    async def _async_pump(self, queue: asyncio.Queue[bytes | None]) -> None:
        """Move the frames of the live stream into a queue for one viewer."""
        try:
            async for jpeg in self.hub.video.frames():
                _offer(queue, jpeg)
        except (BticinoError, asyncio.CancelledError):
            pass
        finally:
            _offer(queue, None)

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse:
        """Serve the live video as Motion JPEG, the format every browser plays.

        The video call starts with the first viewer and ends shortly after the
        last one goes away. The last photo is sent first, so the viewer never
        stares at a black frame while the call is set up.
        """
        response = web.StreamResponse(
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                "Cache-Control": "no-store, no-cache",
                "Pragma": "no-cache",
            }
        )
        await response.prepare(request)
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=2)
        pump = asyncio.create_task(self._async_pump(queue))
        streaming = False
        try:
            if (first := self.hub.last_photo) is not None:
                await response.write(_part(first))
            while (jpeg := await queue.get()) is not None:
                await response.write(_part(jpeg))
                if not streaming:
                    # The video runs: the state of the camera becomes "streaming".
                    streaming = True
                    self.async_write_ha_state()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            pump.cancel()
        return response


def _offer(queue: asyncio.Queue[bytes | None], item: bytes | None) -> None:
    """Keep only the newest frames for a viewer that reads slowly."""
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()


def _part(jpeg: bytes) -> bytes:
    headers = (
        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
        f"Content-Length: {len(jpeg)}\r\n\r\n"
    )
    return headers.encode() + jpeg + b"\r\n"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BticinoEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the cameras of the plant."""
    hub = entry.runtime_data
    # Without a camera module on the plant there is no video and no photo.
    async_add_entities(
        BticinoLiveCamera(hub, camera)
        if camera.key == "live"
        else BticinoCamera(hub, camera)
        for camera in CAMERAS
        if hub.camera_id is not None
    )
