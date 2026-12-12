"""Video: the SIP call, the SRTP media and the decoded frames.

The SIP side is the fake server; the media is an H.264 stream encoded during the
test, packetized, encrypted with SRTP by a reference encryptor and sent by a fake
relay over UDP on the loopback interface.
"""

from __future__ import annotations

import asyncio
import io

from PIL import Image
import pytest

from custom_components.bticino_easykit.protocol import (
    SipAccount,
    VideoController,
    VideoStream,
    video as video_module,
)
from custom_components.bticino_easykit.protocol.exceptions import (
    BticinoConnectionError,
    BticinoSipError,
    BticinoVideoError,
)
from custom_components.bticino_easykit.protocol.h264 import AccessUnit
from custom_components.bticino_easykit.protocol.sip import build_response, parse_sdp
from custom_components.bticino_easykit.protocol.video import (
    decode_keyframe,
    frame_is_valid,
)
from tests.conftest import (
    CAMERA_ID,
    SIP_DOMAIN,
    SIP_PASSWORD,
    SIP_URI,
    SrtpReferenceEncryptor,
    eventually,
    make_certificate,
    make_inline_key,
    packetize,
    split_access_units,
    track,
)
from tests.fake_relay import FakeRelay

CHALLENGE = (
    f'Digest realm="{SIP_DOMAIN}", nonce="nonce-0001", algorithm=MD5, qop="auth"'
)
ROUTE = f"<sip:proxy.{SIP_DOMAIN};transport=tls;lr>"


def sdp_answer(port: int, inline_key: str) -> str:
    """The SDP the gateway relay gives: where it sends the video, and its key."""
    return (
        "v=0\r\no=- 558 1 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        "m=audio 40000 RTP/SAVP 98\r\na=rtpmap:98 speex/8000\r\n"
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{inline_key}\r\n"
        f"m=video {port} RTP/SAVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{inline_key}\r\na=sendonly\r\n"
    )


def sdp_offer(port: int, inline_key: str) -> str:
    """The SDP of the INVITE of a ring, when the panel offers its video."""
    return (
        "v=0\r\no=- 558 1 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        f"m=video {port} RTP/SAVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{inline_key}\r\na=sendonly\r\n"
    )


def mean_color(jpeg: bytes) -> tuple[int, int, int]:
    """Average color of a JPEG image, on a small sample."""
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        small = image.convert("RGB").resize((16, 12))
        pixels = list(small.getdata())
    return tuple(sum(channel) // len(pixels) for channel in zip(*pixels, strict=True))


def is_jpeg(data: bytes) -> bool:
    return data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")


def reference_keyframe(h264_stream: bytes) -> bytes:
    """The first picture decoded directly from the test stream."""
    import av

    units = split_access_units(h264_stream)
    codec = av.CodecContext.create("h264", "r")
    frames = codec.decode(av.Packet(units[0])) + codec.decode(None)
    assert len(frames) == 1
    return video_module.encode_frame(frames[0])


def make_account() -> SipAccount:
    return SipAccount(sip_uri=SIP_URI, sip_password=SIP_PASSWORD)


def answering_server(
    sip_server, relay: FakeRelay, inline_key: str, calls: list[str]
) -> None:
    """Make the server answer INVITEs like the gateway and its relay do."""

    async def handle_invite(message, writer) -> None:
        calls.append(message.call_id or "")
        if message.header("proxy-authorization") is None:
            writer.write(
                build_response(
                    407,
                    "Proxy Authentication Required",
                    message,
                    extra_headers=[("Proxy-Authenticate", CHALLENGE)],
                )
            )
            return
        assert sip_server.verify_digest(message, "INVITE", f"sip:diy@{SIP_DOMAIN}")
        writer.write(
            build_response(
                200,
                "OK",
                message,
                extra_headers=[
                    ("Contact", f"<sip:relay@{SIP_DOMAIN}>"),
                    ("Record-Route", ROUTE),
                    ("Content-Type", "application/sdp"),
                ],
                body=sdp_answer(relay.port, inline_key).encode(),
                to_tag="servertag",
            )
        )

    sip_server.on_request = handle_invite


def make_stream(sip_server, relay: FakeRelay, **kwargs: float) -> VideoStream:
    cert_pem, key_pem = make_certificate()
    return track(
        VideoStream(
            account=make_account(),
            cert_pem=cert_pem,
            key_pem=key_pem,
            server="127.0.0.1",
            port=sip_server.port,
            extra_ca_pem=sip_server.ca_pem,
            **kwargs,
        )
    )


def make_controller(sip_server, **kwargs: float) -> VideoController:
    cert_pem, key_pem = make_certificate()
    controller = track(
        VideoController(
            account=make_account(),
            cert_pem=cert_pem,
            key_pem=key_pem,
            server="127.0.0.1",
            port=sip_server.port,
            extra_ca_pem=sip_server.ca_pem,
            **kwargs,
        )
    )
    controller.camera_id = CAMERA_ID
    return controller


async def start_relay(h264_stream: bytes) -> FakeRelay:
    relay = await FakeRelay(make_inline_key()).start()
    relay.packets = packetize(split_access_units(h264_stream))
    return relay


# --- Outgoing video call --------------------------------------------------------


async def test_video_call_and_keyframe_snapshot(sip_server, h264_stream) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    await stream.start_call(camera_id=CAMERA_ID, camera_index=1)
    try:
        assert stream.active and not stream.is_early_media
        # The relay latches on the first packet and sends the media back.
        await eventually(lambda: relay.client is not None)
        assert relay.client == ("127.0.0.1", stream.local_video_port)
        assert stream.remote_endpoint == ("127.0.0.1", relay.port)

        # The dialog: INVITE, ACK for the challenge, INVITE with digest, ACK.
        invites = sip_server.requests("INVITE")
        assert len(invites) == 2
        assert invites[0].header("proxy-authorization") is None
        assert invites[1].header("proxy-authorization")
        assert invites[0].call_id == invites[1].call_id
        assert invites[0].cseq == "20 INVITE" and invites[1].cseq == "21 INVITE"
        assert invites[0].uri == f"sip:diy@{SIP_DOMAIN}"
        assert invites[0].header("route") == "<sip:127.0.0.1;transport=tls;lr>"
        assert invites[1].header("contact").startswith("<sip:")
        assert invites[1].header("content-type") == "application/sdp"
        assert SIP_PASSWORD not in str(invites[1].headers)
        await eventually(lambda: len(sip_server.requests("ACK")) == 2)
        acks = sip_server.requests("ACK")
        assert [ack.cseq for ack in acks] == ["20 ACK", "21 ACK"]
        # The ACK of the challenge carries the To of the response, the ACK of
        # the 200 OK the tag of the dialog and the route set of the proxy.
        assert "tag=" not in (acks[0].header("to") or "")
        assert "tag=servertag" in (acks[1].header("to") or "")
        assert acks[1].header("route") == ROUTE

        offer = parse_sdp(invites[0].body)
        assert offer.attribute("DEVADDR") == CAMERA_ID
        video = offer.video
        assert video is not None
        assert video.port == stream.local_video_port
        assert video.formats == ["96"] and video.proto == "RTP/SAVP"
        assert video.has_attribute("recvonly")
        assert video.attribute("fmtp") == "96 profile-level-id=42801F"
        audio = offer.media[0]
        assert audio.port == stream.local_video_port - 2
        assert audio.formats == ["98", "100"]
        assert {c["suite"] for c in video.crypto()} == {
            "AES_CM_128_HMAC_SHA1_32",
            "AES_CM_128_HMAC_SHA1_80",
        }
        assert len({c["key"] for c in video.crypto() + audio.crypto()}) == 1

        jpeg = await stream.capture_keyframe(timeout=15)
        assert is_jpeg(jpeg)
        assert mean_color(jpeg) == mean_color(reference_keyframe(h264_stream))
        stats = stream.stats()
        assert stats["packets_decrypted"] > 0 and stats["packets_auth_failed"] == 0
    finally:
        await stream.stop()
        await relay.stop()
    assert not stream.active
    await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    byes = sip_server.requests("BYE")
    assert len(byes) == 1 and byes[0].call_id == invites[1].call_id
    assert "tag=servertag" in (byes[0].header("to") or "")
    assert byes[0].cseq == "22 BYE"
    assert byes[0].uri == f"sip:relay@{SIP_DOMAIN}"  # the Contact of the answer
    assert byes[0].header("route") == ROUTE
    assert stream.viewer_count == 0
    await eventually(lambda: sip_server.writers == [])


async def test_live_frames_until_the_viewer_leaves(sip_server, h264_stream) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    await stream.start_call(camera_id=CAMERA_ID)
    try:
        frames = stream.frames()
        got = [await asyncio.wait_for(frames.__anext__(), 15) for _ in range(8)]
        assert stream.viewer_count == 1
        await frames.aclose()
        assert stream.viewer_count == 0
        assert all(is_jpeg(jpeg) for jpeg in got)
        # 8 pictures in the stream: the frames differ, it is a real video.
        assert len({mean_color(jpeg) for jpeg in got}) > 1
        assert stream.last_frame is not None and stream.last_frame_age < 5
        # With another viewer the last frame arrives immediately, then live ones.
        frames = stream.frames()
        first = await asyncio.wait_for(frames.__anext__(), 15)
        assert first == stream.last_frame
        assert is_jpeg(await asyncio.wait_for(frames.__anext__(), 15))
        await frames.aclose()
        assert stream.viewer_count == 0
    finally:
        await stream.stop()
        await relay.stop()
    assert stream.last_frame is None or stream.viewer_count == 0


async def test_remote_bye_renews_the_call_while_somebody_watches(
    sip_server, h264_stream
) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    await stream.start_call(camera_id=CAMERA_ID)
    first_call = sip_server.last("INVITE").call_id
    subscription = stream.subscribe()
    try:
        # The gateway ends every call after about 30 seconds.
        sip_server.push(sip_server.bye(first_call or ""))
        await eventually(lambda: len(sip_server.requests("INVITE")) == 4)
        assert stream.active
        assert stream.stats()["call_restarts"] == 1
        assert len(sip_server.responses(200)) == 1  # the BYE was acknowledged
        assert sip_server.last("INVITE").call_id not in (None, first_call)
        assert sip_server.last("INVITE").header("proxy-authorization")
        assert calls[-1] != calls[0]
        # The media port did not change: the relay keeps sending to it.
        assert relay.client == ("127.0.0.1", stream.local_video_port)
        await eventually(lambda: stream.last_frame_age < 5 and stream.last_frame)
        assert stream.last_frame_age < 5  # the video goes on
    finally:
        subscription.close()
        await stream.stop()
        await relay.stop()


async def test_remote_bye_without_viewers_ends_the_call(
    sip_server, h264_stream
) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    ended: list[str] = []

    async def on_ended(reason: str) -> None:
        ended.append(reason)

    stream.on_ended = on_ended
    await stream.start_call(camera_id=CAMERA_ID)
    try:
        sip_server.push(sip_server.bye(sip_server.last("INVITE").call_id or ""))
        await eventually(lambda: ended == ["remote-bye"])
        assert not stream.active
        # No second call: nobody is watching.
        assert len(sip_server.requests("INVITE")) == 2
    finally:
        await stream.stop()
        await relay.stop()


async def test_busy_panel_is_retried_and_then_reported(sip_server, h264_stream) -> None:
    stream = make_stream(sip_server, None)

    async def busy(message, writer) -> None:
        if message.header("proxy-authorization") is None:
            writer.write(
                build_response(
                    407,
                    "Proxy Authentication Required",
                    message,
                    extra_headers=[("Proxy-Authenticate", CHALLENGE)],
                )
            )
        else:
            # 486 Busy here: somebody is talking on the indoor monitor.
            writer.write(build_response(486, "Busy Here", message, to_tag="relay"))

    sip_server.on_request = busy
    try:
        with pytest.raises(BticinoSipError) as info:
            await stream.start_call(
                camera_id=CAMERA_ID, max_attempts=3, retry_delay=0.05
            )
        assert info.value.status == 486
        # 3 attempts, each an INVITE answered by a challenge and resent.
        assert len(sip_server.requests("INVITE")) == 6
        await eventually(lambda: len(sip_server.requests("ACK")) == 6)
        assert not stream.active
    finally:
        await stream.stop()
    await eventually(lambda: sip_server.writers == [])


async def test_definitive_refusal_is_not_retried(sip_server, h264_stream) -> None:
    stream = make_stream(sip_server, None)

    async def refused(message, writer) -> None:
        writer.write(build_response(403, "Forbidden", message, to_tag="relay"))

    sip_server.on_request = refused
    try:
        with pytest.raises(BticinoSipError) as info:
            await stream.start_call(
                camera_id=CAMERA_ID, max_attempts=3, retry_delay=0.05
            )
        assert info.value.status == 403
        assert len(sip_server.requests("INVITE")) == 1
        # The refusal is acknowledged before the connection is closed.
        await eventually(lambda: len(sip_server.requests("ACK")) == 1)
    finally:
        await stream.stop()


async def test_untrusted_server_is_refused(sip_server, h264_stream) -> None:
    cert_pem, key_pem = make_certificate()
    stream = track(
        VideoStream(
            account=make_account(),
            cert_pem=cert_pem,
            key_pem=key_pem,
            server="127.0.0.1",
            port=sip_server.port,
        )
    )
    with pytest.raises(BticinoConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
        await stream.start_call(camera_id=CAMERA_ID)
    assert not sip_server.requests("INVITE")


async def test_silence_ends_the_call(sip_server, h264_stream, monkeypatch) -> None:
    """No media at all: the call is given up instead of hanging forever."""
    monkeypatch.setattr(video_module, "MEDIA_KEEPALIVE_INTERVAL", 0.5)
    monkeypatch.setattr(video_module, "SILENCE_WITHOUT_MEDIA", 1.5)
    relay = await FakeRelay(make_inline_key()).start()  # never sends anything
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    ended: list[str] = []

    async def on_ended(reason: str) -> None:
        ended.append(reason)

    stream.on_ended = on_ended
    await stream.start_call(camera_id=CAMERA_ID)
    try:
        await eventually(lambda: ended == ["rtp-silence"], timeout=15)
        assert not stream.active
    finally:
        await stream.stop()
        await relay.stop()


# --- Early media (video while it rings) -----------------------------------------


async def test_early_media_of_a_ringing_call(
    sip_server, h264_stream, monkeypatch
) -> None:
    inline_key = make_inline_key()
    relay = await FakeRelay(inline_key).start()
    relay.packets = packetize(split_access_units(h264_stream))
    monkeypatch.setattr(video_module, "EARLY_MEDIA_MAX_SECONDS", 0.5)
    stream = make_stream(sip_server, relay)
    ended: list[str] = []

    async def on_ended(reason: str) -> None:
        ended.append(reason)

    stream.on_ended = on_ended
    answer = await stream.start_early_media(
        parse_sdp(sdp_offer(relay.port, inline_key))
    )
    try:
        assert stream.active and stream.is_early_media
        parsed = parse_sdp(answer)
        video = parsed.video
        assert video is not None and video.port == stream.local_video_port
        assert video.has_attribute("recvonly")
        assert video.crypto() == [
            {
                "tag": "1",
                "suite": "AES_CM_128_HMAC_SHA1_80",
                "key": video.crypto()[0]["key"],
            }
        ]
        assert parsed.media[0].port == stream.local_video_port - 2
        assert parsed.media[0].has_attribute("inactive")  # no audio is sent back
        assert not sip_server.requests("INVITE")  # the call is not accepted
        jpeg = await stream.capture_keyframe(timeout=15)
        assert mean_color(jpeg) == mean_color(reference_keyframe(h264_stream))
        # Like in the add-on, the preview stops by itself after a while.
        await eventually(lambda: ended == ["preview-timeout"], timeout=10)
        assert not stream.active
    finally:
        await stream.stop()
        await relay.stop()


# --- Hardening --------------------------------------------------------------------


async def test_media_from_another_sender_is_ignored(
    sip_server, h264_stream, monkeypatch
) -> None:
    """Only the relay named in the SDP answer may feed the decoder."""
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    await stream.start_call(camera_id=CAMERA_ID)
    try:
        await eventually(lambda: stream.stats()["packets_decrypted"] > 0)
        # The relay's address is not the one the SDP answer named any more.
        monkeypatch.setattr(stream, "_remote_ip", "127.0.0.99")
        before = stream.stats()["packets_received"]
        await asyncio.sleep(0.2)
        assert stream.stats()["packets_received"] == before
    finally:
        await stream.stop()
        await relay.stop()


async def test_media_with_a_wrong_key_is_dropped(sip_server, h264_stream) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    # The relay announces one key and encrypts with another.
    relay.encryptor = SrtpReferenceEncryptor(make_inline_key())
    await stream.start_call(camera_id=CAMERA_ID)
    try:
        with pytest.raises(BticinoVideoError):
            await stream.capture_keyframe(timeout=4)
        stats = stream.stats()
        assert stats["packets_received"] > 12
        assert stats["packets_auth_failed"] == 12  # then verification was given up
        assert stream.last_frame is None
    finally:
        await stream.stop()
        await relay.stop()


async def test_snapshot_of_a_stream_that_ends_early_is_an_error(
    sip_server, h264_stream
) -> None:
    relay = await FakeRelay(make_inline_key()).start()
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    stream = make_stream(sip_server, relay)
    await stream.start_call(camera_id=CAMERA_ID)
    task = asyncio.create_task(stream.capture_keyframe(timeout=10))
    await asyncio.sleep(0.1)
    await stream.stop()
    with pytest.raises(BticinoVideoError):
        await task
    await relay.stop()


async def test_no_video_in_the_answer_is_an_error(sip_server, h264_stream) -> None:
    stream = make_stream(sip_server, None)

    async def no_video(message, writer) -> None:
        writer.write(build_response(200, "OK", message, to_tag="relay"))

    sip_server.on_request = no_video
    with pytest.raises(BticinoVideoError, match="did not offer video"):
        await stream.start_call(camera_id=CAMERA_ID)
    assert not stream.active


async def test_early_media_needs_a_usable_offer(sip_server, h264_stream) -> None:
    stream = make_stream(sip_server, None)
    with pytest.raises(BticinoVideoError, match="no video"):
        await stream.start_early_media(parse_sdp("v=0\r\nm=audio 4 RTP/SAVP 0\r\n"))
    with pytest.raises(BticinoVideoError, match="no usable"):
        await stream.start_early_media(parse_sdp("v=0\r\nm=video 4 RTP/SAVP 96\r\n"))
    with pytest.raises(BticinoVideoError, match="no usable"):
        await stream.start_early_media(parse_sdp(sdp_offer(0, make_inline_key())))
    assert not stream.active


# --- Controller ---------------------------------------------------------------------


async def test_stop_preview_preserves_a_live_call(sip_server, h264_stream) -> None:
    relay = await start_relay(h264_stream)
    answering_server(sip_server, relay, relay.inline_key, [])
    controller = make_controller(sip_server)
    stream = await controller.running_stream()
    try:
        await controller.stop_preview()
        assert controller.stream is stream and stream.active
        assert not sip_server.requests("BYE")
    finally:
        await controller.async_close()
        await relay.stop()


@pytest.mark.parametrize("prefer_live", [False, True])
async def test_waiting_snapshot_does_not_block_preview_stop(
    sip_server, monkeypatch, prefer_live
) -> None:
    relay = await FakeRelay(make_inline_key()).start()
    # Valid RTP header but no H.264 payload: neither capture path gets a frame.
    relay.packets = [b"\x80\x60" + b"\x00" * 10]
    controller = make_controller(sip_server)
    stream = controller._new_stream()
    controller._stream = stream
    await stream.start_early_media(parse_sdp(sdp_offer(relay.port, relay.inline_key)))
    subscription = stream.subscribe() if prefer_live else None
    waiting = asyncio.Event()
    method = "next_live_frame" if prefer_live else "capture_keyframe"
    capture = getattr(stream, method)

    async def wait_for_frame(timeout):
        waiting.set()
        return await capture(timeout)

    monkeypatch.setattr(stream, method, wait_for_frame)
    snapshot = asyncio.create_task(controller.async_snapshot(prefer_live=prefer_live))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        await asyncio.wait_for(controller.stop_preview(), 1)
        assert controller.stream is None and not stream.active
        assert not snapshot.done()
        assert not sip_server.requests("INVITE")
    finally:
        snapshot.cancel()
        await asyncio.gather(snapshot, return_exceptions=True)
        if subscription is not None:
            subscription.close()
        await controller.async_close()
        await relay.stop()


@pytest.mark.parametrize("cancel", [False, True])
async def test_ephemeral_snapshot_failure_releases_its_call(sip_server, cancel) -> None:
    relay = await FakeRelay(make_inline_key()).start()
    relay.packets = [b"\x80\x60" + b"\x00" * 10]
    answering_server(sip_server, relay, relay.inline_key, [])
    controller = make_controller(sip_server)
    snapshot = asyncio.create_task(controller.async_snapshot(timeout=0.2))
    try:
        await eventually(lambda: len(sip_server.requests("ACK")) == 2)
        if cancel:
            snapshot.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else BticinoVideoError):
            await snapshot
        assert controller.stream is None
        await eventually(lambda: len(sip_server.requests("BYE")) == 1)
        assert len(sip_server.requests("INVITE")) == 2
    finally:
        await controller.async_close()
        await relay.stop()


async def test_close_waits_for_an_inflight_idle_stop(
    sip_server, h264_stream, monkeypatch
) -> None:
    relay = await start_relay(h264_stream)
    answering_server(sip_server, relay, relay.inline_key, [])
    controller = make_controller(sip_server, idle_timeout=0)
    stream = await controller.running_stream()
    stopping = asyncio.Event()
    release = asyncio.Event()
    stop = stream.stop

    async def delayed_stop():
        stopping.set()
        await release.wait()
        await stop()

    monkeypatch.setattr(stream, "stop", delayed_stop)
    subscription = stream.subscribe()
    subscription.close()
    await asyncio.wait_for(stopping.wait(), 1)
    assert controller.stream is None
    assert len(controller._background) == 1
    closing = asyncio.create_task(controller.async_close())
    try:
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await asyncio.wait_for(closing, 1)
        assert not controller._background and not stream.active
        await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    finally:
        release.set()
        await closing
        await relay.stop()


async def test_idle_stop_handles_callback_failure(
    sip_server, h264_stream, caplog
) -> None:
    relay = await start_relay(h264_stream)
    answering_server(sip_server, relay, relay.inline_key, [])
    controller = make_controller(sip_server, idle_timeout=0)
    stream = await controller.running_stream()

    def failed_callback():
        raise RuntimeError("idle callback failed")

    controller.on_stopped = failed_callback
    try:
        subscription = stream.subscribe()
        subscription.close()
        await eventually(lambda: "idle callback failed" in caplog.text)
        assert not controller._background and not stream.active
        assert controller.stream is None
    finally:
        await controller.async_close()
        await relay.stop()


async def test_controller_takes_an_ephemeral_snapshot(sip_server, h264_stream) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    controller = make_controller(sip_server, idle_timeout=0.2)
    jpeg = await controller.async_snapshot()
    assert mean_color(jpeg) == mean_color(reference_keyframe(h264_stream))
    assert controller.stream is None  # the panel is released right away
    await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    # A snapshot is never taken from the network when a stream is already up.
    assert len(sip_server.requests("INVITE")) == 2
    await controller.async_close()
    await relay.stop()


async def test_controller_live_view_starts_and_stops_the_call(
    sip_server, h264_stream
) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    controller = make_controller(sip_server, idle_timeout=0.2)
    stopped: list[bool] = []
    controller.on_stopped = lambda: stopped.append(True)
    assert not controller.is_watching() and not controller.preview_active
    frames = controller.frames()
    first = await asyncio.wait_for(frames.__anext__(), 15)
    assert is_jpeg(first)
    assert is_jpeg(await asyncio.wait_for(frames.__anext__(), 15))
    assert controller.is_watching()
    assert controller.stream is not None and controller.stream.viewer_count == 1
    await frames.aclose()
    await eventually(lambda: stopped == [True])
    assert not controller.is_watching()
    assert controller.stream is None
    # One call was made for the viewers, and hung up when they left.
    assert len(sip_server.requests("INVITE")) == 2
    await eventually(lambda: len(sip_server.requests("BYE")) == 1)
    await controller.async_close()
    await relay.stop()


async def test_controller_snapshot_uses_the_stream_of_the_viewers(
    sip_server, h264_stream
) -> None:
    relay = await start_relay(h264_stream)
    calls: list[str] = []
    answering_server(sip_server, relay, relay.inline_key, calls)
    controller = make_controller(sip_server)
    frames = controller.frames()
    await asyncio.wait_for(frames.__anext__(), 15)
    try:
        jpeg = await controller.async_snapshot(prefer_live=True)
        assert is_jpeg(jpeg)
        jpeg = await controller.async_snapshot()
        assert mean_color(jpeg) == mean_color(reference_keyframe(h264_stream))
        # Still a single call: the snapshot came from the live stream.
        assert len(sip_server.requests("INVITE")) == 2
    finally:
        await frames.aclose()
        await controller.async_close()
        await relay.stop()


async def test_controller_waits_for_a_busy_panel(
    sip_server, h264_stream, monkeypatch
) -> None:
    monkeypatch.setattr(VideoController, "BUSY_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(VideoController, "BUSY_RETRY_ATTEMPTS", 3)

    async def busy(message, writer) -> None:
        if message.header("proxy-authorization") is None:
            writer.write(
                build_response(
                    407,
                    "Proxy Authentication Required",
                    message,
                    extra_headers=[("Proxy-Authenticate", CHALLENGE)],
                )
            )
        else:
            writer.write(build_response(486, "Busy Here", message, to_tag="relay"))

    sip_server.on_request = busy
    controller = make_controller(sip_server)
    controller.call_in_progress = True
    try:
        with pytest.raises(BticinoVideoError, match="486"):
            await controller.running_stream()
        # One dial attempt per try, three tries.
        assert len(sip_server.requests("INVITE")) == 6
    finally:
        await controller.async_close()


# --- Decoding helpers, without any network --------------------------------------------


def test_decode_keyframe_of_the_test_stream(h264_stream: bytes) -> None:
    units = split_access_units(h264_stream)
    jpeg = decode_keyframe(_unit(units[0]))
    assert jpeg is not None and is_jpeg(jpeg)
    assert mean_color(jpeg) == mean_color(reference_keyframe(h264_stream))
    # A P-frame alone cannot be decoded: nothing is returned, not a green frame.
    assert decode_keyframe(_unit(units[1])) is None


def test_corrupted_frames_are_rejected(h264_stream: bytes) -> None:
    import av
    import numpy as np

    units = split_access_units(h264_stream)
    codec = av.CodecContext.create("h264", "r")
    frames = codec.decode(av.Packet(units[0])) + codec.decode(None)
    assert len(frames) == 1
    assert frame_is_valid(frames[0])
    # What the decoder returns before its keyframe: a flat green image.
    green = np.zeros((240, 320, 3), dtype=np.uint8)
    green[..., 1] = 200
    assert not frame_is_valid(av.VideoFrame.from_ndarray(green, format="rgb24"))
    # Mostly green pixels, even with noise, are refused too.
    noisy = green.copy()
    noisy[..., 0] = np.arange(240 * 320).reshape(240, 320) % 60
    noisy[..., 2] = 255 - noisy[..., 0]
    assert not frame_is_valid(av.VideoFrame.from_ndarray(noisy, format="rgb24"))
    # A lost picture that comes out as one flat color.
    flat = np.zeros((240, 320, 3), dtype=np.uint8)
    flat[...] = 128
    assert not frame_is_valid(av.VideoFrame.from_ndarray(flat, format="rgb24"))


def test_encode_frame_of_small_frames() -> None:
    import av
    import numpy as np

    frame = av.VideoFrame.from_ndarray(
        np.zeros((36, 48, 3), dtype=np.uint8) + 30, format="rgb24"
    )
    jpeg = video_module.encode_frame(frame)
    assert jpeg is not None and is_jpeg(jpeg)
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.size == (48, 36)


def test_frame_without_numpy_is_accepted(monkeypatch) -> None:
    import av
    import numpy as np

    monkeypatch.setattr(video_module, "find_spec", lambda _name: None)
    green = np.zeros((24, 32, 3), dtype=np.uint8)
    green[..., 1] = 200
    assert frame_is_valid(av.VideoFrame.from_ndarray(green, format="rgb24"))


def _unit(data: bytes) -> AccessUnit:
    return AccessUnit(data, True, b"\x00" * 4)
