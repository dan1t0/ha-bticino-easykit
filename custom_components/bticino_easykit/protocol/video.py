"""Video: the SIP video call, SRTP media, and H.264 frames as JPEG.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/video/BticinoVideoStreamer.js``
and ``lib/video/BticinoSnapshotExtractor.js``), MIT, Copyright (c) 2025 Simone
Di Maio, and from the video part of the add-on
(``addon-reference/bticino_easykit/app/index.js``), MIT, Copyright (c) 2026
Gapman1980.

What the gateway does, and what is reproduced here:

* A video call is an ``INVITE`` to ``sip:diy@<gateway>.bs.iotleg.com`` whose SDP
  carries ``a=DEVADDR:<camera module id>``. The 200 OK gives the address of a
  media relay and an SRTP key.
* The relay latches on the first UDP packet it receives, so a few "punch"
  packets are sent first; an RTCP PLI asks for a keyframe.
* The gateway ends the call after about 30 seconds, so the call is re-dialled
  while somebody is watching.
* While someone talks on the indoor monitor the panel answers ``486 Busy``.

The original served the decrypted stream over an RTSP loopback server and let
ffmpeg decode it. Here frames are decoded in-process with PyAV and handed out as
JPEG; nothing listens on any port.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import fractions
from importlib.util import find_spec
import logging
import queue
import secrets
import threading
import time
from typing import Any

from .connection import SipConnection
from .const import SIP_PORT, SIP_SERVER
from .exceptions import (
    BticinoError,
    BticinoSipError,
    BticinoTimeoutError,
    BticinoVideoError,
)
from .h264 import MAX_ACCESS_UNIT_BYTES, AccessUnit, H264Depacketizer
from .listener import IncomingCall, SipAccount
from .net import primary_local_ip
from .sip import (
    SdpSession,
    SipMessage,
    build_authorization,
    build_request,
    connection_address,
    parse_digest_challenge,
    parse_sdp,
    random_branch,
    random_call_id,
    random_tag,
)
from .srtp import AUTH_TAG_LENGTH, SrtpDecryptor, rtp_header_length

_LOGGER = logging.getLogger(__name__)

# The gateway identifies itself as this service; the library uses it for the
# in-dialog messages.
DIALOG_USER_AGENT = "VctLinphoneService/1.7.7"
VIDEO_PAYLOAD_TYPE = 96
MAX_DIAL_ATTEMPTS = 6
DIAL_RETRY_DELAY = 1.5
MAX_AUTO_RESTARTS = 20
# The gateway ends every call after about 30 s.
MEDIA_KEEPALIVE_INTERVAL = 2.5
SILENCE_AFTER_MEDIA = 4.0
SILENCE_WITHOUT_MEDIA = 8.0
# Early media (video while ringing) is bounded, as in the add-on.
EARLY_MEDIA_MAX_SECONDS = 45.0
TRANSIENT_SIP_STATUS = {408, 480, 481, 486, 503}

GREEN_FRAME_RATIO = 0.35
UNIFORM_FRAME_DEVIATION = 4.0


def _is_transient(error: Exception) -> bool:
    """Return whether dialling again may succeed (panel busy, bus settling)."""
    if isinstance(error, BticinoSipError):
        if error.status in TRANSIENT_SIP_STATUS:
            return True
        text = str(error)
        return any(str(code) in text for code in TRANSIENT_SIP_STATUS)
    return False


# --- Decoding (PyAV) ---------------------------------------------------------


def frame_is_valid(frame: Any) -> bool:
    """Reject the corrupted frames the add-on 1.1.1 guards against.

    A frame decoded before its keyframe comes out green; a lost frame can come
    out as a flat color. Both are detected on a small sample of pixels. Without
    NumPy the frame is accepted as it is.
    """
    if find_spec("numpy") is None:  # pragma: no cover - ships with "stream"
        return True
    pixels = frame.to_ndarray(format="rgb24")
    height, width = pixels.shape[:2]
    sample = pixels[:: max(1, height // 24), :: max(1, width // 32)].astype("int16")
    red, green, blue = sample[..., 0], sample[..., 1], sample[..., 2]
    if ((green > red + 35) & (green > blue + 35)).mean() > GREEN_FRAME_RATIO:
        return False
    luminance = sample.mean(axis=2)
    return float(luminance.std()) >= UNIFORM_FRAME_DEVIATION


def pyav_available() -> bool:
    """Return whether PyAV is there.

    PyAV is what Home Assistant ships for its "stream" integration; it decodes
    the video of the entrance panel. Without it everything else keeps working.
    """
    return find_spec("av") is not None


def encode_frame(frame: Any) -> bytes | None:
    """Encode a decoded video frame to JPEG (blocking, run outside the loop)."""
    try:
        import av  # noqa: PLC0415

        if frame.format.name != "yuvj420p":
            frame = frame.reformat(format="yuvj420p")
        encoder = av.CodecContext.create("mjpeg", "w")
        encoder.width = frame.width
        encoder.height = frame.height
        encoder.pix_fmt = frame.format.name
        encoder.time_base = frame.time_base or fractions.Fraction(1, 25)
        data = b"".join(bytes(packet) for packet in encoder.encode(frame))
        data += b"".join(bytes(packet) for packet in encoder.encode(None))
    except Exception as err:
        _LOGGER.debug("Cannot encode frame to JPEG: %s", err)
        return None
    return data or None


def decode_keyframe(unit: AccessUnit) -> bytes | None:
    """Decode one IDR access unit into a valid JPEG (blocking).

    A fresh decoder is used each time, so a snapshot never depends on what was
    decoded before it.
    """
    try:
        import av  # noqa: PLC0415

        codec = av.CodecContext.create("h264", "r")
        frames = list(codec.decode(av.Packet(unit.data))) + list(codec.decode(None))
    except Exception as err:
        _LOGGER.debug("Cannot decode keyframe: %s", err)
        return None
    for frame in frames:
        if frame_is_valid(frame):
            return encode_frame(frame)
    return None


class _LiveDecoder:
    """Decode the live stream in a thread; PyAV decoders are not thread safe.

    Only this thread touches the decoder, and it hands finished JPEG frames back
    to the event loop.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_frame: Callable[[bytes], None],
        on_error: Callable[[str], None],
    ) -> None:
        """Prepare the decoder thread."""
        self._loop = loop
        self._on_frame = on_frame
        self._on_error = on_error
        self._queue: queue.Queue[AccessUnit] = queue.Queue(maxsize=30)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="bticino-easykit-video-decoder", daemon=True
        )

    def start(self) -> None:
        """Start decoding."""
        self._thread.start()

    def submit(self, unit: AccessUnit) -> None:
        """Queue an access unit; the newest frames win when the queue is full."""
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait(unit)
        except queue.Full:
            with suppress(queue.Empty):
                self._queue.get_nowait()
            with suppress(queue.Full):
                self._queue.put_nowait(unit)

    def stop(self) -> None:
        """Stop the thread."""
        self._stop.set()
        self._thread.join(timeout=5)

    def _post(self, callback: Callable[[Any], None], value: Any) -> None:
        try:
            self._loop.call_soon_threadsafe(callback, value)
        except RuntimeError:
            # The event loop is closed: Home Assistant is stopping.
            self._stop.set()

    def _run(self) -> None:
        try:
            import av  # noqa: PLC0415
        except ImportError:
            self._post(self._on_error, "PyAV (av) is not installed")
            return

        codec = None
        errors = 0
        while not self._stop.is_set():
            try:
                unit = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if len(unit.data) > MAX_ACCESS_UNIT_BYTES:
                continue
            try:
                if codec is None:
                    codec = av.CodecContext.create("h264", "r")
                # The depacketizer hands out whole access units with start
                # codes, so each one is a packet; no parser is needed in between.
                for frame in codec.decode(av.Packet(unit.data)):
                    if (jpeg := encode_frame(frame)) is not None:
                        self._post(self._on_frame, jpeg)
            except Exception as err:
                # Start over from the next keyframe.
                codec = None
                errors += 1
                if errors == 20:
                    self._post(
                        self._on_error, f"video decoder error: {type(err).__name__}"
                    )


class _RtpProtocol(asyncio.DatagramProtocol):
    """Hands UDP datagrams to the video stream."""

    def __init__(self, owner: VideoStream) -> None:
        """Remember who receives the packets."""
        self._owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Process one datagram."""
        self._owner._on_udp(data, addr)

    def error_received(self, exc: Exception | None) -> None:
        """Log and carry on."""
        _LOGGER.debug("Video UDP socket error: %s", exc)


@dataclass(slots=True, eq=False)  # identity hash: kept in a set
class _Subscription:
    """One viewer of the live stream."""

    queue: asyncio.Queue[bytes | None]
    on_close: Callable[[], None]
    closed: bool = False

    def close(self) -> None:
        """Stop receiving frames."""
        if not self.closed:
            self.closed = True
            self.on_close()

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield JPEG frames until the viewer goes away."""
        while True:
            jpeg = await self.queue.get()
            if jpeg is None or self.closed:
                return
            yield jpeg


class VideoStream:
    """One video session: either an outgoing call or the early media of a ring."""

    def __init__(
        self,
        *,
        account: SipAccount,
        cert_pem: str,
        key_pem: str,
        server: str = SIP_SERVER,
        port: int = SIP_PORT,
        extra_ca_pem: str | None = None,
    ) -> None:
        """Create the stream; nothing talks to the network before ``start``."""
        self._account = account
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._server = server
        self._port = port
        self._extra_ca_pem = extra_ca_pem
        self._client_inline_key = base64.b64encode(
            secrets.token_bytes(16) + secrets.token_bytes(14)
        ).decode("ascii")

        # SIP dialog state
        self._call_id = random_call_id()
        self._from_tag = random_tag()
        self._to_tag: str | None = None
        self._cseq = 20
        self._session_version = 3658
        self._route_set: list[str] = []
        self._remote_target_uri: str | None = None
        self._last_auth_header: str | None = None
        self._last_branch = ""
        self._connection: SipConnection | None = None

        # Media state
        self._transport: asyncio.DatagramTransport | None = None
        self._local_video_port = 0
        self._remote_ip: str | None = None
        self._remote_video_port = 0
        self._payload_type = VIDEO_PAYLOAD_TYPE
        self._decryptor: SrtpDecryptor | None = None
        self._depacketizer = H264Depacketizer()
        self._awaiting_idr = False
        self._last_idr: AccessUnit | None = None
        self._idr_sequence = 0
        self._idr_event = asyncio.Event()
        self._received = 0
        self._decrypted = 0
        self._last_packet_at: float | None = None
        self._stream_started_at = 0.0

        # Session state
        self._active = False
        self._early_media = False
        self._restarting = False
        self._allow_restart = True
        self._restarts = 0
        self._camera_id: str | None = None
        self._camera_index = 1
        self._local_ip = "127.0.0.1"
        self._punch_handles: list[asyncio.TimerHandle] = []
        self._keepalive_task: asyncio.Task[None] | None = None
        self._duration_task: asyncio.Task[None] | None = None
        self._restart_task: asyncio.Task[None] | None = None
        # Tasks nothing else waits for: kept here so the loop never drops them.
        self._background: set[asyncio.Task[Any]] = set()

        # Viewers
        self._subscriptions: set[_Subscription] = set()
        self._live_decoder: _LiveDecoder | None = None
        self._last_frame: bytes | None = None
        self._last_frame_at: float | None = None
        self._frame_event = asyncio.Event()
        self.last_error: str | None = None

        self.on_ended: Callable[[str], Awaitable[None]] | None = None
        self.on_subscribers_changed: Callable[[], None] | None = None

    # --- State ----------------------------------------------------------------

    @property
    def active(self) -> bool:
        """Return whether media can arrive."""
        return self._active

    @property
    def is_early_media(self) -> bool:
        """Return whether this is the video preview of an incoming call."""
        return self._early_media

    @property
    def viewer_count(self) -> int:
        """Return how many viewers receive the live stream."""
        return len(self._subscriptions)

    @property
    def local_video_port(self) -> int:
        """Return the UDP port the relay sends media to."""
        return self._local_video_port

    @property
    def local_ip(self) -> str:
        """Return the local IP address announced in SDP."""
        return self._local_ip

    @property
    def last_frame(self) -> bytes | None:
        """Return the most recent JPEG frame of the live decode, if any."""
        return self._last_frame

    @property
    def last_frame_age(self) -> float:
        """Return how many seconds ago the last live frame arrived."""
        if self._last_frame_at is None:
            return float("inf")
        return time.monotonic() - self._last_frame_at

    @property
    def remote_endpoint(self) -> tuple[str | None, int]:
        """Return the (IP, port) of the media relay."""
        return self._remote_ip, self._remote_video_port

    def stats(self) -> dict[str, int]:
        """Return counters useful for diagnostics."""
        decryptor = self._decryptor
        return {
            "packets_received": self._received,
            "packets_decrypted": self._decrypted,
            "packets_auth_failed": decryptor.packets_auth_failed if decryptor else 0,
            "call_restarts": self._restarts,
        }

    # --- Viewers --------------------------------------------------------------

    def subscribe(self) -> _Subscription:
        """Register a viewer and make sure the live decoder runs."""
        subscription = _Subscription(
            queue=asyncio.Queue(maxsize=2),
            on_close=lambda: self._unsubscribe(subscription),
        )
        self._subscriptions.add(subscription)
        if self._live_decoder is None:
            self._live_decoder = _LiveDecoder(
                asyncio.get_running_loop(), self._on_live_frame, self._set_decoder_error
            )
            self._live_decoder.start()
        if self._last_frame is not None:
            self._offer(subscription.queue, self._last_frame)
        if self.on_subscribers_changed is not None:
            self.on_subscribers_changed()
        return subscription

    def _unsubscribe(self, subscription: _Subscription) -> None:
        self._subscriptions.discard(subscription)
        if not self._subscriptions:
            self._stop_live_decoder()
        if self.on_subscribers_changed is not None:
            self.on_subscribers_changed()

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield JPEG frames while this viewer is connected."""
        subscription = self.subscribe()
        try:
            async for jpeg in subscription.frames():
                yield jpeg
        finally:
            subscription.close()

    async def capture_keyframe(self, timeout: float = 20.0) -> bytes:
        """Return a snapshot taken from the next valid keyframe of this stream.

        Must be called once media can arrive. Raises ``BticinoVideoError`` when
        no valid keyframe shows up in time.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        seen = self._idr_sequence
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise BticinoVideoError("No valid image was received from the camera")
            if not self._active:
                raise BticinoVideoError("The video call ended before an image arrived")
            if self._idr_sequence == seen:
                self._idr_event.clear()
                try:
                    await asyncio.wait_for(self._idr_event.wait(), timeout=remaining)
                except TimeoutError as err:
                    raise BticinoVideoError(
                        "No valid image was received from the camera"
                    ) from err
            unit = self._last_idr
            seen = self._idr_sequence
            if unit is None:
                continue
            jpeg = await loop.run_in_executor(None, decode_keyframe, unit)
            if jpeg is not None:
                return jpeg
            # Corrupted keyframe: wait for the next one.

    async def next_live_frame(self, timeout: float = 10.0) -> bytes:
        """Return the next frame of the live decode (used when someone watches)."""
        if not self._subscriptions:
            raise BticinoVideoError("Nobody is watching the live stream")
        self._frame_event.clear()
        try:
            await asyncio.wait_for(self._frame_event.wait(), timeout=timeout)
        except TimeoutError as err:
            raise BticinoVideoError("The live stream produced no image") from err
        frame = self._last_frame
        if frame is None:
            raise BticinoVideoError("The live stream produced no image")
        return frame

    def _on_live_frame(self, jpeg: bytes) -> None:
        self._last_frame = jpeg
        self._last_frame_at = time.monotonic()
        self._frame_event.set()
        for subscription in tuple(self._subscriptions):
            self._offer(subscription.queue, jpeg)

    @staticmethod
    def _offer(queue_: asyncio.Queue[bytes | None], item: bytes | None) -> None:
        """Put an item for a viewer, dropping the oldest one when the queue is full."""
        while True:
            try:
                queue_.put_nowait(item)
                return
            except asyncio.QueueFull:
                try:
                    queue_.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - cannot happen
                    return

    def _set_decoder_error(self, message: str) -> None:
        self.last_error = message
        _LOGGER.warning("Cannot decode the video stream: %s", message)

    def _stop_live_decoder(self) -> None:
        decoder, self._live_decoder = self._live_decoder, None
        if decoder is not None:
            decoder.stop()

    # --- Outgoing video call --------------------------------------------------

    async def start_call(
        self,
        *,
        camera_id: str | None,
        camera_index: int = 1,
        max_attempts: int = MAX_DIAL_ATTEMPTS,
        retry_delay: float = DIAL_RETRY_DELAY,
        allow_restart: bool = True,
    ) -> None:
        """Dial the entrance panel and start receiving its video."""
        self._camera_id = camera_id
        self._camera_index = camera_index
        self._allow_restart = allow_restart
        self._restarts = 0
        self._early_media = False
        self._local_ip = await asyncio.to_thread(primary_local_ip)
        await self._bind_udp()
        await self._dial(max_attempts, retry_delay)
        self._set_active()
        if self._camera_index > 1:
            # Secondary camera: let the 2-wire bus latch, then switch.
            await asyncio.sleep(1.0)
            await self._re_invite(str(camera_id), "2")

    async def _dial(self, max_attempts: int, retry_delay: float) -> None:
        last_error: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                if attempt > 1:
                    self._reset_dialog()
                await self._connect()
                await self._negotiate(self._camera_id)
                return
            except Exception as err:
                last_error = err
                self._drop_connection()
                if attempt < max_attempts and _is_transient(err):
                    _LOGGER.debug(
                        "Entrance panel busy (%s), retrying in %s s (%s/%s)",
                        err,
                        retry_delay,
                        attempt + 1,
                        max_attempts,
                    )
                    await asyncio.sleep(retry_delay)
                    continue
                raise
        if last_error is not None:
            raise last_error

    async def _restart_call(self, reason: str) -> None:
        """Dial again, keeping the UDP port, so viewers do not notice the 30 s limit."""
        if not self._active or self._restarting:
            return
        self._restarting = True
        self._restarts += 1
        _LOGGER.debug(
            "Renewing the video call (%s), restart %s", reason, self._restarts
        )
        self._cancel_media_tasks()
        self._drop_connection()
        last_error: Exception | None = None
        for attempt in range(1, 4):
            if not self._active:
                break
            try:
                await asyncio.sleep(0.15 if attempt == 1 else 1.0)
                if not self._active:
                    break
                self._reset_dialog()
                await self._connect()
                await self._negotiate(self._camera_id)
                if not self._active:
                    break
                if self._camera_index > 1:
                    await asyncio.sleep(0.3)
                    await self._re_invite(str(self._camera_id), "2")
                self._restarting = False
                self._start_media_keepalive()
                return
            except Exception as err:
                last_error = err
                self._drop_connection()
        self._restarting = False
        _LOGGER.debug("Could not renew the video call: %s", last_error)
        self.end("renew-failed")

    def _reset_dialog(self) -> None:
        self._call_id = random_call_id()
        self._from_tag = random_tag()
        self._to_tag = None
        self._cseq = 20
        self._route_set = []
        self._remote_target_uri = None
        self._last_auth_header = None
        self._nonce_count = 0

    async def _connect(self) -> None:
        connection = SipConnection(
            cert_pem=self._cert_pem,
            key_pem=self._key_pem,
            server=self._server,
            port=self._port,
            extra_ca_pem=self._extra_ca_pem,
            user_agent=DIALOG_USER_AGENT,
            on_request=self._on_dialog_request,
        )
        await connection.connect()
        self._connection = connection

    async def _negotiate(self, camera_id: str | None) -> None:
        request_uri = f"sip:diy@{self._account.domain}"
        self._session_version = 3658
        self._cseq = 20
        offer = self._build_offer(camera_id)

        response = await self._send_invite(offer, None, request_uri)
        if response.status in (401, 407):
            self._last_auth_header = (
                response.header("proxy-authenticate")
                or response.header("www-authenticate")
                or ""
            )
            self._nonce_count = 0
            # ACK for the non-2xx response: same branch, To of the response.
            self._send_ack(
                self._cseq,
                branch=self._last_branch,
                to_header=response.header("to"),
                target_uri=request_uri,
            )
            self._cseq += 1
            response = await self._send_invite(
                offer, self._authorization("INVITE", request_uri), request_uri
            )

        if response.status != 200:
            # A final answer that is not 2xx is acknowledged too (RFC 3261).
            self._send_ack(
                self._cseq,
                branch=self._last_branch,
                to_header=response.header("to"),
                target_uri=request_uri,
            )
            raise BticinoSipError(
                f"The video call was refused ({response.status} "
                f"{response.reason or ''})",
                status=response.status,
            )
        self._handle_answer(response)
        self._send_ack(self._cseq, target_uri=self._remote_target_uri or request_uri)

    async def _re_invite(self, camera_id: str, camera_sliding: str) -> None:
        """In-dialog re-INVITE (camera switch); failures are not fatal."""
        connection = self._connection
        if connection is None or connection.closed or self._to_tag is None:
            return
        self._cseq += 1
        self._session_version += 1
        request_uri = self._remote_target_uri or f"sip:diy@{self._account.domain}"
        offer = self._build_offer(camera_id, camera_sliding=camera_sliding)
        try:
            response = await self._send_invite(
                offer,
                self._authorization("INVITE", request_uri),
                request_uri,
                timeout=5.0,
            )
            if response.status in (401, 407):
                self._last_auth_header = (
                    response.header("proxy-authenticate")
                    or response.header("www-authenticate")
                    or self._last_auth_header
                )
                self._nonce_count = 0
                self._send_ack(
                    self._cseq,
                    branch=self._last_branch,
                    to_header=response.header("to"),
                    target_uri=request_uri,
                )
                self._cseq += 1
                response = await self._send_invite(
                    offer,
                    self._authorization("INVITE", request_uri),
                    request_uri,
                    timeout=5.0,
                )
            if response.status == 200:
                self._handle_answer(response)
                self._send_ack(self._cseq, target_uri=request_uri)
        except (BticinoSipError, BticinoTimeoutError) as err:
            _LOGGER.debug("Camera switch not confirmed: %s", err)

    async def _send_invite(
        self,
        offer: str,
        proxy_auth: str | None,
        target_uri: str,
        *,
        timeout: float = 15.0,
    ) -> SipMessage:
        connection = self._connection
        if connection is None:
            raise BticinoVideoError("The video connection is closed")
        self._last_branch = random_branch()
        domain = self._account.domain
        body = offer.encode("utf-8")
        headers: list[tuple[str, str]] = [
            (
                "Via",
                f"SIP/2.0/TLS {connection.local_ip}:{connection.local_port};"
                f"branch={self._last_branch};rport",
            ),
            ("From", f"<sip:{self._account.username}@{domain}>;tag={self._from_tag}"),
            (
                "To",
                f"<sip:diy@{domain}>"
                + (f";tag={self._to_tag}" if self._to_tag else ""),
            ),
            ("Call-ID", self._call_id),
            ("CSeq", f"{self._cseq} INVITE"),
            (
                "Contact",
                f"<sip:{self._account.username}@{connection.local_ip}:"
                f"{connection.local_port};transport=tls>",
            ),
            ("Max-Forwards", "70"),
            ("User-Agent", DIALOG_USER_AGENT),
            ("Supported", "replaces, outbound, gruu, path"),
        ]
        if self._route_set:
            headers.append(("Route", ", ".join(self._route_set)))
        else:
            headers.append(("Route", f"<sip:{self._server};transport=tls;lr>"))
        if proxy_auth:
            headers.append(("Proxy-Authorization", proxy_auth))
        headers += [("Content-Type", "application/sdp")]

        raw = build_request("INVITE", target_uri, headers, body)
        try:
            return await connection.request(raw, call_id=self._call_id, timeout=timeout)
        except BticinoTimeoutError:
            raise
        except BticinoError as err:
            raise BticinoSipError(f"The video call failed: {err}") from err

    def _send_ack(
        self,
        cseq: int,
        *,
        branch: str | None = None,
        to_header: str | None = None,
        target_uri: str | None = None,
    ) -> None:
        connection = self._connection
        if connection is None or connection.closed:
            return
        domain = self._account.domain
        if target_uri is None:
            target_uri = self._remote_target_uri or f"sip:diy@{domain}"
        if to_header is None:
            to_header = f"<sip:diy@{domain}>" + (
                f";tag={self._to_tag}" if self._to_tag else ""
            )
        headers: list[tuple[str, str]] = [
            (
                "Via",
                f"SIP/2.0/TLS {connection.local_ip}:{connection.local_port};"
                f"branch={branch or random_branch()};rport",
            ),
            ("From", f"<sip:{self._account.username}@{domain}>;tag={self._from_tag}"),
            ("To", to_header),
            ("Call-ID", self._call_id),
            ("CSeq", f"{cseq} ACK"),
            ("Max-Forwards", "70"),
            ("User-Agent", DIALOG_USER_AGENT),
        ]
        if self._route_set:
            headers.append(("Route", ", ".join(self._route_set)))
        else:
            headers.append(("Route", f"<sip:{self._server};transport=tls;lr>"))
        connection.send(build_request("ACK", target_uri, headers))

    def _authorization(self, method: str, uri: str) -> str:
        self._nonce_count += 1
        _, value = build_authorization(
            "Proxy-Authorization",
            parse_digest_challenge(self._last_auth_header or ""),
            username=self._account.username,
            password=self._account.sip_password,
            method=method,
            uri=uri,
            nonce_count=self._nonce_count,
        )
        return value

    def _handle_answer(self, response: SipMessage) -> None:
        if (to_tag := response.to_tag()) is not None:
            self._to_tag = to_tag
        if (contact := response.contact_uri()) is not None:
            self._remote_target_uri = contact
        if not self._route_set and response.headers_all("record-route"):
            self._route_set = list(reversed(response.headers_all("record-route")))

        sdp = parse_sdp(response.body) if response.body else SdpSession()
        media = sdp.video
        if media is None:
            raise BticinoVideoError("The entrance panel did not offer video")
        self._remote_ip = connection_address(media.connection) or connection_address(
            sdp.connection
        )
        self._remote_video_port = media.port
        if media.formats and media.formats[0].isdigit():
            self._payload_type = int(media.formats[0])
        for crypto in media.crypto():
            if crypto["suite"] in AUTH_TAG_LENGTH:
                self._decryptor = SrtpDecryptor(crypto["key"], suite=crypto["suite"])
                break
        if self._decryptor is None:
            raise BticinoVideoError("The video answer has no usable SRTP key")
        self._depacketizer.reset()
        self._awaiting_idr = True

    def _build_offer(
        self, camera_id: str | None, *, camera_sliding: str | None = None
    ) -> str:
        video_port = self._local_video_port or 9078
        audio_port = video_port - 2 if video_port > 2 else 7076
        key = self._client_inline_key
        lines = [
            "v=0",
            f"o={self._account.username} 558 {self._session_version} "
            f"IN IP4 {self._local_ip}",
            "s=Talk",
            f"c=IN IP4 {self._local_ip}",
            "t=0 0",
        ]
        if camera_id:
            lines.append(f"a=DEVADDR:{camera_id}")
        if camera_sliding:
            lines.append(f"a=CAMERASLIDING:{camera_sliding}")
        lines += [
            f"m=audio {audio_port} RTP/SAVP 98 100",
            "a=rtpmap:98 speex/8000",
            "a=fmtp:98 vbr=on",
            "a=rtpmap:100 telephone-event/8000",
            f"a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:{key}",
            f"a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:{key}",
            f"m=video {video_port} RTP/SAVP 96",
            "a=rtpmap:96 H264/90000",
            "a=fmtp:96 profile-level-id=42801F",
            "a=recvonly",
            f"a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:{key}",
            f"a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:{key}",
            "a=rtcp-fb:* trr-int 5000",
            "a=rtcp-fb:* ccm tmmbr",
            "a=rtcp-fb:96 nack pli",
            "a=rtcp-fb:96 ccm fir",
        ]
        return "\r\n".join(lines) + "\r\n"

    async def _on_dialog_request(self, message: SipMessage) -> None:
        if message.method == "BYE":
            self._handle_call_ended("remote-bye")

    def _handle_call_ended(self, reason: str) -> None:
        if not self._active or self._restarting:
            return
        if (
            self._allow_restart
            and self._subscriptions
            and self._restarts < MAX_AUTO_RESTARTS
        ):
            if self._restart_task is None or self._restart_task.done():
                self._restart_task = asyncio.create_task(self._restart_call(reason))
        else:
            self.end(reason)

    # --- Early media (video while ringing) ------------------------------------

    async def start_early_media(self, offer: SdpSession) -> str:
        """Receive the video the relay sends during a ring; return the SDP answer."""
        media = offer.video
        if media is None:
            raise BticinoVideoError("The incoming call has no video")
        remote_ip = connection_address(media.connection) or connection_address(
            offer.connection
        )
        crypto = next(
            (c for c in media.crypto() if c["suite"] in AUTH_TAG_LENGTH), None
        )
        if not remote_ip or not media.port or crypto is None:
            raise BticinoVideoError("The incoming call has no usable video offer")

        self._early_media = True
        self._allow_restart = False
        self._camera_id = None
        self._local_ip = await asyncio.to_thread(primary_local_ip)
        await self._bind_udp()
        self._remote_ip = remote_ip
        self._remote_video_port = media.port
        self._decryptor = SrtpDecryptor(crypto["key"], suite=crypto["suite"])
        self._depacketizer.reset()
        self._awaiting_idr = True
        self._set_active()

        video_port = self._local_video_port
        audio_port = video_port - 2 if video_port > 2 else 7076
        key = self._client_inline_key
        lines = [
            "v=0",
            f"o={self._account.username} 558 1 IN IP4 {self._local_ip}",
            "s=Talk",
            f"c=IN IP4 {self._local_ip}",
            "t=0 0",
            f"m=audio {audio_port} RTP/SAVP 96",
            "a=rtpmap:96 speex/8000",
            "a=inactive",
            f"a=crypto:{crypto['tag']} {crypto['suite']} inline:{key}",
            f"m=video {video_port} RTP/SAVP 96",
            "a=rtpmap:96 H264/90000",
            "a=fmtp:96 profile-level-id=42801F",
            "a=recvonly",
            f"a=crypto:{crypto['tag']} {crypto['suite']} inline:{key}",
            "a=rtcp-fb:96 nack pli",
            "a=rtcp-fb:96 ccm fir",
        ]
        return "\r\n".join(lines) + "\r\n"

    # --- Media ----------------------------------------------------------------

    async def _bind_udp(self) -> None:
        loop = asyncio.get_running_loop()
        # Every interface: the cloud relay chooses where it sends the media.
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _RtpProtocol(self),
            local_addr=("0.0.0.0", 0),  # noqa: S104
        )
        self._local_video_port = self._transport.get_extra_info("sockname")[1]

    def _set_active(self) -> None:
        self._active = True
        self._last_packet_at = None
        self._stream_started_at = time.monotonic()
        self._start_media_keepalive()
        if self._early_media:
            self._duration_task = asyncio.create_task(self._early_media_duration())

    async def _early_media_duration(self) -> None:
        await asyncio.sleep(EARLY_MEDIA_MAX_SECONDS)
        self.end("preview-timeout")

    def _start_media_keepalive(self) -> None:
        self._cancel_media_tasks(keep_duration=True)
        self._punch()
        loop = asyncio.get_running_loop()
        self._punch_handles = [
            loop.call_later(0.3, self._punch),
            loop.call_later(0.8, self._punch),
        ]
        self._keepalive_task = asyncio.create_task(self._media_keepalive_loop())

    def _cancel_media_tasks(self, *, keep_duration: bool = False) -> None:
        for handle in self._punch_handles:
            handle.cancel()
        self._punch_handles = []
        task, self._keepalive_task = self._keepalive_task, None
        if task is not None:
            task.cancel()
        if not keep_duration:
            task, self._duration_task = self._duration_task, None
            if task is not None:
                task.cancel()

    async def _media_keepalive_loop(self) -> None:
        while self._active:
            await asyncio.sleep(MEDIA_KEEPALIVE_INTERVAL)
            if not self._active:
                return
            self._punch()
            if self._restarting:
                continue
            silence = time.monotonic() - (
                self._last_packet_at or self._stream_started_at or time.monotonic()
            )
            limit = SILENCE_AFTER_MEDIA if self._received else SILENCE_WITHOUT_MEDIA
            if silence > limit:
                self._handle_call_ended("rtp-silence")

    def _punch(self) -> None:
        """NAT latching packet and a keyframe request (RTCP PLI), as the app does."""
        transport = self._transport
        if transport is None or self._remote_ip is None or not self._remote_video_port:
            return
        try:
            transport.sendto(
                bytes([0x80, 0x60, 0x00, 0x01, 0, 0, 0, 0, 0x12, 0x34, 0x56, 0x78]),
                (self._remote_ip, self._remote_video_port),
            )
            pli = bytes([0x81, 0xCE, 0x00, 0x02, 0x12, 0x34, 0x56, 0x78, 0, 0, 0, 0])
            transport.sendto(pli, (self._remote_ip, self._remote_video_port))
            transport.sendto(pli, (self._remote_ip, self._remote_video_port + 1))
        except OSError:
            pass

    def _on_udp(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._active or len(data) < 13:
            return
        # Only media from the relay named in the SDP is accepted.
        if self._remote_ip is not None and addr[0] != self._remote_ip:
            return
        self._last_packet_at = time.monotonic()
        payload_type = data[1] & 0x7F
        if 200 <= payload_type <= 207:  # RTCP
            return
        if payload_type != self._payload_type or self._decryptor is None:
            return
        self._received += 1
        packet = self._decryptor.decrypt(data)
        if packet is None:
            return
        self._decrypted += 1
        if rtp_header_length(packet) is None:
            return
        for unit in self._depacketizer.push(packet):
            self._on_access_unit(unit)

    def _on_access_unit(self, unit: AccessUnit) -> None:
        if unit.is_idr:
            self._last_idr = unit
            self._awaiting_idr = False
            self._idr_sequence += 1
            self._idr_event.set()
        elif self._awaiting_idr:
            # Never decode before the first keyframe of a call: those frames are
            # the green ones.
            return
        if self._live_decoder is not None:
            self._live_decoder.submit(unit)

    # --- End ------------------------------------------------------------------

    def end(self, reason: str) -> None:
        """End the session without contacting the gateway (it hung up or timed out)."""
        if not self._active:
            return
        self._active = False
        self._cancel_media_tasks()
        self._close_resources()
        if self.on_ended is not None:
            self._keep(asyncio.get_running_loop().create_task(self.on_ended(reason)))

    def _keep(self, task: asyncio.Task[Any]) -> None:
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def stop(self) -> None:
        """Hang up: tell the gateway with BYE, then release everything."""
        was_active = self._active
        self._active = False
        self._cancel_media_tasks()
        task, self._restart_task = self._restart_task, None
        if task is not None:
            task.cancel()
        if was_active and self._connection is not None and self._to_tag is not None:
            self._send_bye()
        self._close_resources()

    def _send_bye(self) -> None:
        connection = self._connection
        if connection is None or connection.closed:
            return
        domain = self._account.domain
        self._cseq += 1
        headers: list[tuple[str, str]] = [
            (
                "Via",
                f"SIP/2.0/TLS {connection.local_ip}:{connection.local_port};"
                f"branch={random_branch()};rport",
            ),
            ("From", f"<sip:{self._account.username}@{domain}>;tag={self._from_tag}"),
            (
                "To",
                f"<sip:diy@{domain}>"
                + (f";tag={self._to_tag}" if self._to_tag else ""),
            ),
            ("Call-ID", self._call_id),
            ("CSeq", f"{self._cseq} BYE"),
            ("Max-Forwards", "70"),
            ("User-Agent", DIALOG_USER_AGENT),
        ]
        if self._route_set:
            headers.append(("Route", ", ".join(self._route_set)))
        # Best effort: the call is over for us anyway.
        with suppress(Exception):
            connection.send(
                build_request(
                    "BYE", self._remote_target_uri or f"sip:diy@{domain}", headers
                )
            )

    def _drop_connection(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            self._keep(asyncio.get_running_loop().create_task(connection.close()))

    def _close_resources(self) -> None:
        self._drop_connection()
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()
        self._stop_live_decoder()
        for subscription in tuple(self._subscriptions):
            self._offer(subscription.queue, None)
            subscription.close()


class VideoController:
    """One video session at a time for the entrance panel.

    The panel has a single video channel: while a conversation is going on it
    answers ``486 Busy``. This controller owns the one active ``VideoStream``
    (a call that viewers watch, or the preview of a ring) and starts and stops
    it as viewers come and go.
    """

    # While the panel is busy, a viewer waits this long for the video.
    BUSY_RETRY_SECONDS = 5.0
    BUSY_RETRY_ATTEMPTS = 12

    def __init__(
        self,
        *,
        account: SipAccount,
        cert_pem: str,
        key_pem: str,
        server: str = SIP_SERVER,
        port: int = SIP_PORT,
        extra_ca_pem: str | None = None,
        idle_timeout: float = 1.0,
    ) -> None:
        """Create the controller; it starts no network activity."""
        self._account = account
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._server = server
        self._port = port
        self._extra_ca_pem = extra_ca_pem
        self._idle_timeout = idle_timeout

        self.camera_id: str | None = None
        self.camera_index = 1
        # Set by the owner while someone talks on the indoor monitor: the panel
        # then answers "busy", so dial only once and wait instead.
        self.call_in_progress = False
        self.last_error: str | None = None

        self._stream: VideoStream | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._background: set[asyncio.Task[None]] = set()
        # Serializes dialling: only one call to the panel is set up at a time.
        self._dial_lock = asyncio.Lock()
        self.on_preview_ended: Callable[[str], Awaitable[None]] | None = None
        self.on_stopped: Callable[[], None] | None = None

    @property
    def stream(self) -> VideoStream | None:
        """Return the active video stream, if any."""
        return self._stream

    def update_certificates(self, cert_pem: str, key_pem: str) -> None:
        """Use a new client certificate from the next video call on."""
        self._cert_pem = cert_pem
        self._key_pem = key_pem

    @property
    def preview_active(self) -> bool:
        """Return whether the video preview of a ring is running."""
        stream = self._stream
        return stream is not None and stream.active and stream.is_early_media

    def is_watching(self) -> bool:
        """Return whether somebody is watching the live video."""
        stream = self._stream
        return (
            stream is not None
            and stream.active
            and not stream.is_early_media
            and stream.viewer_count > 0
        )

    def _new_stream(self) -> VideoStream:
        stream = VideoStream(
            account=self._account,
            cert_pem=self._cert_pem,
            key_pem=self._key_pem,
            server=self._server,
            port=self._port,
            extra_ca_pem=self._extra_ca_pem,
        )
        stream.on_ended = self._stream_ended
        stream.on_subscribers_changed = self._viewers_changed
        return stream

    async def _stream_ended(self, reason: str) -> None:
        stream = self._stream
        if stream is None or stream.active:
            return
        self._stream = None
        if stream.is_early_media:
            if self.on_preview_ended is not None:
                await self.on_preview_ended(reason)
        elif self.on_stopped is not None:
            self.on_stopped()

    def _viewers_changed(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        stream = self._stream
        if (
            stream is not None
            and stream.active
            and not stream.is_early_media
            and stream.viewer_count == 0
        ):
            loop = asyncio.get_running_loop()
            self._idle_handle = loop.call_later(
                self._idle_timeout, self._stop_idle_stream
            )

    def _stop_idle_stream(self) -> None:
        self._idle_handle = None
        task = asyncio.create_task(self.async_stop_live())
        self._background.add(task)
        task.add_done_callback(self._idle_stop_done)

    def _idle_stop_done(self, task: asyncio.Task[None]) -> None:
        self._background.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.warning("Could not stop the idle video stream: %s", error)

    # --- Live video -----------------------------------------------------------

    async def _dial(self) -> VideoStream | None:
        """Start the call that viewers watch. One caller at a time."""
        async with self._dial_lock:
            stream = self._stream
            if stream is not None and stream.active:
                return stream
            self._stream = stream = self._new_stream()
            self.last_error = None
            # One dial attempt while a conversation is going on, as the add-on does.
            attempts = 1 if self.call_in_progress else MAX_DIAL_ATTEMPTS
            try:
                await stream.start_call(
                    camera_id=self.camera_id,
                    camera_index=self.camera_index,
                    max_attempts=attempts,
                )
            except Exception as err:
                self.last_error = f"{type(err).__name__}: {err}"[:200]
                await stream.stop()
                if self._stream is stream:
                    self._stream = None
                _LOGGER.debug("Could not start the live video: %s", err)
                return None
            return stream

    def _start_in_background(self) -> asyncio.Task[None]:
        """Run ``_dial`` once for all the viewers that are waiting."""
        if self._start_task is None or self._start_task.done():
            self._start_task = asyncio.create_task(self._dial())
        return self._start_task

    async def running_stream(self) -> VideoStream:
        """Return the stream to watch, dialling first if needed.

        While the entrance panel is busy (a conversation on the indoor monitor)
        dialling is retried every few seconds, as the add-on does.
        """
        for attempt in range(1, self.BUSY_RETRY_ATTEMPTS + 1):
            stream = self._stream
            if stream is not None and stream.active:
                return stream
            # Shielded: a viewer that goes away must not cancel the dial that
            # other viewers are waiting for.
            await asyncio.shield(self._start_in_background())
            stream = self._stream
            if stream is not None and stream.active:
                return stream
            if attempt == self.BUSY_RETRY_ATTEMPTS:
                break
            await asyncio.sleep(self.BUSY_RETRY_SECONDS)
        raise BticinoVideoError(
            self.last_error or "The entrance panel is busy or unreachable"
        )

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield the live JPEG frames; the call starts with the first viewer."""
        stream = await self.running_stream()
        async for jpeg in stream.frames():
            yield jpeg

    async def async_stop_live(self) -> None:
        """Hang up the live call if nobody is watching anymore."""
        async with self._dial_lock:
            stream = self._stream
            if (
                stream is None
                or stream.is_early_media
                or not stream.active
                or stream.viewer_count
            ):
                return
            self._stream = None
        await stream.stop()
        if self.on_stopped is not None:
            self.on_stopped()

    # --- Ring preview ---------------------------------------------------------

    async def start_preview(
        self, call: IncomingCall, *, username: str, user_agent: str
    ) -> bool:
        """Answer a ringing call with early video (183 Session Progress).

        Like the add-on: the call is not accepted, the indoor monitor keeps
        ringing, and the panel already sends video. Returns whether it started.
        """
        if call.offer is None or call.offer.video is None:
            return False
        async with self._dial_lock:
            stream = self._stream
            if stream is not None and stream.active:
                # Somebody is already watching the panel's video.
                return False
            self._stream = stream = self._new_stream()
        try:
            answer = await stream.start_early_media(call.offer)
            await call.respond(
                183,
                "Session Progress",
                body=answer.encode("utf-8"),
                extra_headers=[
                    ("Contact", f"<sip:{username}@{stream.local_ip};transport=tls>"),
                    ("Content-Type", "application/sdp"),
                    ("User-Agent", user_agent),
                ],
            )
        except Exception as err:
            _LOGGER.debug("Video preview not started: %s", err)
            await stream.stop()
            if self._stream is stream:
                self._stream = None
            return False
        return True

    async def stop_preview(self) -> None:
        """Stop the ring preview when the call is over."""
        async with self._dial_lock:
            stream = self._stream
            if stream is None or not stream.is_early_media:
                return
            self._stream = None
        await stream.stop()

    # --- Snapshots ------------------------------------------------------------

    async def async_snapshot(
        self, *, timeout: float = 20.0, prefer_live: bool = False
    ) -> bytes:
        """Take a snapshot of the entrance panel.

        While a stream is active for the panel the picture comes from it.
        Otherwise a short dedicated call is made and hung up again, so the panel
        is released right away (the library's ``captureCameraSnapshot``).
        """
        async with self._dial_lock:
            stream = self._stream
            if stream is None or not stream.active:
                stream = None
                ephemeral = self._new_stream()
        # A slow frame must not prevent a ring preview from being stopped.
        if stream is not None:
            if prefer_live and stream.viewer_count:
                return await stream.next_live_frame(timeout)
            return await stream.capture_keyframe(timeout)
        try:
            await ephemeral.start_call(
                camera_id=self.camera_id,
                camera_index=self.camera_index,
                max_attempts=MAX_DIAL_ATTEMPTS,
                allow_restart=False,
            )
            return await ephemeral.capture_keyframe(timeout)
        finally:
            await ephemeral.stop()

    async def async_close(self) -> None:
        """Stop everything; called when the integration is unloaded."""
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        task, self._start_task = self._start_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # An idle stop may already own a detached stream. Let it finish cleanup.
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
        stream, self._stream = self._stream, None
        if stream is not None:
            await stream.stop()
