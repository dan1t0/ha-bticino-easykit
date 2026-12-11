"""Shared fixtures of the test suite.

Everything here is fake and generated on the fly: credentials, certificates,
keys, accounts and plants. No test talks to BTicino. The SIP servers the tests
connect to are TLS servers started on the loopback interface, and the media is
an H.264 stream encoded during the test with the same PyAV Home Assistant has.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import ipaddress
import json
import logging
from pathlib import Path
import re
import secrets
import ssl
import tempfile
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.x509.oid import NameOID
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.bticino_easykit.const import (
    CONF_CAMERA_ID,
    CONF_CLIENT_CERTIFICATE,
    CONF_GATEWAY_ID,
    CONF_LOCKS,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    CONF_PRIVATE_KEY,
    CONF_SIP_ACCOUNT,
    CONF_SIP_CLIENT_ID,
    CONF_SIP_PASSWORD,
    CONF_SIP_URI,
    CONF_TOKEN,
    DOMAIN,
)
from custom_components.bticino_easykit.coordinator import BticinoHub
from custom_components.bticino_easykit.protocol import (
    SipMessage,
    build_request,
    build_response,
    generate_private_key_pem,
    parse_sip_message,
)
from custom_components.bticino_easykit.protocol.sip import (
    compute_digest_response,
    parse_digest_challenge,
    random_branch,
    random_tag,
)
from custom_components.bticino_easykit.protocol.srtp import derive_session_keys

logging.getLogger("custom_components.bticino_easykit").setLevel(logging.DEBUG)

# --- Fake account ---------------------------------------------------------------

PLANT_ID = "11111111-2222-4333-8444-555555555555"
PLANT_NAME = "Test home"
GATEWAY_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CAMERA_ID = "99999999-8888-4777-8666-555555555555"
LOCK_GATE_ID = "77777777-6666-4555-8444-333333333333"
LOCK_DOOR_ID = "66666666-5555-4444-8333-222222222222"
OWNER_ID = "oid-00000000-1111-4222-8333-444444444444"
OWNER_EMAIL = "owner@example.test"
SIP_CLIENT_ID = "1234567890123456789012"
SIP_PASSWORD = "not-a-real-password"
SIP_USERNAME = f"{OWNER_ID}_{SIP_CLIENT_ID}"
SIP_DOMAIN = f"{GATEWAY_ID}.bs.iotleg.com"
SIP_URI = f"{SIP_USERNAME}@{SIP_DOMAIN}"
REALM = SIP_DOMAIN

CLIENT_ID = "032e1c93-4c8f-4618-9a9c-0355059678cf"
LOGIN_STATE = "000102030405060708090a0b0c0d0e0f"
AUTH_CODE = "eyJjb2RlIjoiZmFrZSJ9.fake-signature"
ACCESS_TOKEN = (
    "eyJhbGciOiJSUzI1NiJ9."
    + base64.urlsafe_b64encode(json.dumps({"oid": OWNER_ID}).encode())
    .decode()
    .rstrip("=")
    + ".fake-signature"
)
REFRESH_TOKEN = "fake-refresh-token"
NEW_ACCESS_TOKEN = ACCESS_TOKEN.replace("fake-signature", "renewed-signature")
REDIRECT_URL = (
    f"com.legrandgroup.diy://oauth2redirect?code={AUTH_CODE}&state={LOGIN_STATE}"
)


def _self_signed(
    *, common_name: str, days: int, hostname: str | None = None
) -> tuple[str, str]:
    """Return (certificate PEM, private key PEM), self-signed, for tests only."""
    key_pem = generate_private_key_pem()
    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    )
    if hostname is not None:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(hostname),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
    cert = builder.sign(key, hashes.SHA256())
    return cert.public_bytes(serialization.Encoding.PEM).decode(), key_pem


def make_certificate(*, days: int = 365) -> tuple[str, str]:
    """Return the client certificate and key of a fake config entry."""
    return _self_signed(common_name="bticino-easykit-test", days=days)


def make_entry_data(**overrides: Any) -> dict[str, Any]:
    """Return the data of a complete config entry."""
    cert_pem, key_pem = make_certificate()
    data: dict[str, Any] = {
        CONF_PLANT_ID: PLANT_ID,
        CONF_PLANT_NAME: PLANT_NAME,
        CONF_GATEWAY_ID: GATEWAY_ID,
        CONF_CAMERA_ID: CAMERA_ID,
        CONF_LOCKS: [
            {"id": LOCK_GATE_ID, "name": "Cancello"},
            {"id": LOCK_DOOR_ID, "name": "Porta"},
        ],
        CONF_SIP_CLIENT_ID: SIP_CLIENT_ID,
        CONF_TOKEN: {
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "expires_at": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "token_type": "Bearer",
        },
        CONF_SIP_ACCOUNT: {CONF_SIP_URI: SIP_URI, CONF_SIP_PASSWORD: SIP_PASSWORD},
        CONF_CLIENT_CERTIFICATE: cert_pem,
        CONF_PRIVATE_KEY: key_pem,
    }
    data.update(overrides)
    return data


def plant_modules() -> list[dict[str, Any]]:
    """Return the modules of the fake plant, as the API lists them."""
    return [
        {"id": PLANT_ID, "plantId": PLANT_ID, "device": "plant", "name": PLANT_NAME},
        {"id": GATEWAY_ID, "plantId": PLANT_ID, "device": "gateway", "name": "Bridge"},
        {
            "id": CAMERA_ID,
            "plantId": PLANT_ID,
            "device": "audioVideoTerminal",
            "deviceType": "EU",
            "name": "Ingresso",
        },
        {
            "id": "88888888-7777-4666-8555-444444444444",
            "plantId": PLANT_ID,
            "device": "audioVideoTerminal",
            "deviceType": "IU",
            "name": "Monitor",
        },
        {"id": LOCK_GATE_ID, "plantId": PLANT_ID, "device": "lock", "name": "Cancello"},
        {"id": LOCK_DOOR_ID, "plantId": PLANT_ID, "device": "lock", "name": "Porta"},
    ]


@pytest.fixture(name="config_entry_data")
def mock_config_entry_data() -> dict[str, Any]:
    """Return fresh entry data."""
    return make_entry_data()


# --- Timers of the hub -----------------------------------------------------------


@dataclass
class Timers:
    """The timers the hub planned, captured instead of waited for.

    Home Assistant's time travel fires every timer of the event loop, which
    also hits the SIP connection itself; the hub's own timers are checked here.
    """

    delays: list[tuple[float, object]] = field(default_factory=list)
    points: list[tuple[datetime, object]] = field(default_factory=list)

    def planned(self, action: object) -> list[float]:
        """The delays planned for an action of the hub."""
        return [planned for planned, act in self.delays if act == action]


@pytest.fixture
def timers(monkeypatch) -> Timers:
    """Capture the timers of the hub."""
    captured = Timers()

    def fake_call_later(hass, delay, action):
        captured.delays.append((delay, action))
        return lambda: None

    def fake_track_point(hass, action, when):
        captured.points.append((when, action))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.bticino_easykit.coordinator.async_call_later",
        fake_call_later,
    )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.coordinator.async_track_point_in_utc_time",
        fake_track_point,
    )
    return captured


# --- Fake SIP over TLS server ---------------------------------------------------


class FakeSipServer:
    """A SIP server on the loopback interface that speaks just enough protocol.

    It answers REGISTER with a digest challenge, then checks the digest of the
    authenticated REGISTER. Tests read what the server received and make it send
    requests on the registered connection.
    """

    def __init__(self, *, password: str = SIP_PASSWORD, reject: bool = False) -> None:
        self.password = password
        self.reject = reject
        self.nonce = secrets.token_hex(16)
        self.opaque = "5ccc069c403ebaf9f0171e9517f40e41"
        self.received: list[SipMessage] = []
        self.registered = asyncio.Event()
        self.writers: list[asyncio.StreamWriter] = []
        # Requests other than REGISTER and ACK are passed to this hook.
        self.on_request: Any = None
        self.ca_pem, key_pem = _self_signed(
            common_name="localhost", days=30, hostname="localhost"
        )
        self.port = 0
        self._key_pem = key_pem
        self._server: asyncio.AbstractServer | None = None
        self._tmp: tempfile.TemporaryDirectory[str] | None = None

    async def start(self) -> FakeSipServer:
        """Listen on a free port of the loopback interface."""
        self._tmp = tempfile.TemporaryDirectory()
        cert_file = Path(self._tmp.name) / "server.pem"
        key_file = Path(self._tmp.name) / "server.key"
        cert_file.write_text(self.ca_pem)
        key_file.write_text(self._key_pem)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, ssl=context
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        """Close every connection."""
        if self._server is not None:
            self._server.close()
        for writer in list(self.writers):
            writer.close()
        if self._server is not None:
            # A client that does not let go must not hang the test.
            with suppress(TimeoutError):
                await asyncio.wait_for(self._server.wait_closed(), 5)
            self._server = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def disconnect_clients(self) -> None:
        """Close the client connections, as a network failure would."""
        for writer in list(self.writers):
            writer.close()
        self.registered.clear()

    # -- checks

    def verify_digest(self, message: SipMessage, method: str, uri: str) -> bool:
        """Check the Proxy-Authorization header of a request."""
        header = message.header("proxy-authorization") or ""
        challenge = parse_digest_challenge(header)
        expected = compute_digest_response(
            username=challenge.get("username", ""),
            realm=challenge.get("realm", ""),
            password=self.password,
            method=method,
            uri=challenge.get("uri", uri),
            nonce=challenge.get("nonce", ""),
            nonce_count=re.search(r"nc=([0-9a-f]{8})", header)[1]
            if re.search(r"nc=([0-9a-f]{8})", header)
            else "",
            cnonce=challenge.get("cnonce", ""),
            qop=challenge.get("qop"),
            algorithm=challenge.get("algorithm", "MD5"),
        )
        return challenge.get("response") == expected

    def count(self, method: str) -> int:
        """Return how many requests with that method were received."""
        return sum(1 for message in self.received if message.method == method)

    def last(self, method: str) -> SipMessage:
        """Return the last request with that method."""
        return [m for m in self.received if m.method == method][-1]

    def requests(self, method: str) -> list[SipMessage]:
        """Return every request with that method."""
        return [m for m in self.received if m.method == method]

    def responses(self, status: int) -> list[SipMessage]:
        """Return every response with that status the client sent."""
        return [m for m in self.received if m.status == status]

    # -- serving

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.writers.append(writer)
        buffer = b""
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                buffer += data
                while (end := buffer.find(b"\r\n\r\n")) >= 0:
                    match = re.search(rb"(?im)^content-length:\s*(\d+)", buffer[:end])
                    length = int(match[1]) if match else 0
                    if len(buffer) < end + 4 + length:
                        break
                    raw = buffer[: end + 4 + length]
                    buffer = buffer[end + 4 + length :]
                    if (message := parse_sip_message(raw)) is not None:
                        await self._dispatch(message, writer)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if writer in self.writers:
                self.writers.remove(writer)

    async def _dispatch(
        self, message: SipMessage, writer: asyncio.StreamWriter
    ) -> None:
        self.received.append(message)
        if message.is_response:
            return
        if message.method == "REGISTER":
            await self._register(message, writer)
        elif message.method == "ACK":
            pass
        elif message.method in ("INVITE", "MESSAGE"):
            # Short requests: the test decides what happens, or nothing does.
            if self.on_request is not None:
                result = self.on_request(message, writer)
                if asyncio.iscoroutine(result):
                    await result
        else:
            # BYE, CANCEL, OPTIONS...: acknowledge.
            writer.write(build_response(200, "OK", message, to_tag=random_tag()))
            await writer.drain()

    async def _register(
        self, message: SipMessage, writer: asyncio.StreamWriter
    ) -> None:
        if message.header("proxy-authorization") is None:
            writer.write(
                build_response(
                    407,
                    "Proxy Authentication Required",
                    message,
                    extra_headers=[
                        (
                            "Proxy-Authenticate",
                            f'Digest realm="{REALM}", nonce="{self.nonce}", '
                            f'opaque="{self.opaque}", algorithm=MD5, qop="auth"',
                        )
                    ],
                )
            )
            await writer.drain()
            return
        if self.reject or not self.verify_digest(
            message, "REGISTER", f"sip:{SIP_DOMAIN}"
        ):
            writer.write(build_response(403, "Forbidden", message, to_tag=random_tag()))
            await writer.drain()
            return
        writer.write(
            build_response(
                200,
                "OK",
                message,
                extra_headers=[("Contact", f"<sip:{SIP_DOMAIN}>;expires=600")],
                to_tag=random_tag(),
            )
        )
        await writer.drain()
        self.registered.set()

    # -- requests to the client

    def reply(self, writer: asyncio.StreamWriter, message: bytes) -> None:
        """Send a response (used by the ``on_request`` hook)."""
        writer.write(message)

    def push(self, message: bytes) -> None:
        """Send a request on the registered connection."""
        assert self.writers, "no connection"
        self.writers[0].write(message)

    def _request(
        self,
        method: str,
        call_id: str,
        cseq: str,
        extra: list[Any] = (),
        body: bytes = b"",
    ) -> bytes:
        headers: list[tuple[str, str]] = [
            ("Via", f"SIP/2.0/TLS {SIP_DOMAIN};branch={random_branch()};rport"),
            ("From", f"<sip:panel@{SIP_DOMAIN}>;tag={random_tag()}"),
            ("To", f"<sip:{SIP_USERNAME}@{SIP_DOMAIN}>"),
            ("Call-ID", call_id),
            ("CSeq", cseq),
            ("Contact", f"<sip:panel@{SIP_DOMAIN}>"),
            ("Max-Forwards", "70"),
            *extra,
        ]
        return build_request(method, f"sip:{SIP_USERNAME}@{SIP_DOMAIN}", headers, body)

    def invite(self, call_id: str, *, sdp: str | None = None) -> bytes:
        """Build an INVITE (somebody pressed the button)."""
        extra = [("Content-Type", "application/sdp")] if sdp else []
        return self._request(
            "INVITE", call_id, "1 INVITE", extra, sdp.encode() if sdp else b""
        )

    def cancel(self, call_id: str, *, reason: str | None = None) -> bytes:
        """Build the CANCEL that ends a ring."""
        return self._request(
            "CANCEL", call_id, "1 CANCEL", [("Reason", reason)] if reason else []
        )

    def bye(self, call_id: str) -> bytes:
        """Build a BYE for a call."""
        return self._request("BYE", call_id, "1 BYE")

    def options(self) -> bytes:
        """Build an OPTIONS ping."""
        return self._request("OPTIONS", random_tag(), "1 OPTIONS")


# --- Cleanup ---------------------------------------------------------------------

# Everything a test starts that talks to the network is registered here and
# stopped after the test, even when an assertion fails halfway.
_CREATED: list[Any] = []


async def eventually(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until ``condition()`` is true (the other side reads asynchronously)."""

    async def _wait() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait(), timeout)


def track(obj: Any) -> Any:
    """Remember a client (listener, stream, relay...) for the teardown."""
    _CREATED.append(obj)
    return obj


@pytest.fixture(autouse=True)
async def _stop_created_clients() -> AsyncIterator[None]:
    """Stop what the test started, so nothing lingers after a failed test."""
    _CREATED.clear()
    yield
    for obj in reversed(_CREATED):
        with suppress(Exception):
            if hasattr(obj, "async_close"):
                await obj.async_close()
            else:
                await obj.stop()
    _CREATED.clear()


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Use a temporary configuration folder: nothing is written in the repository."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def _no_reverse_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that fails to sign in makes Home Assistant look up the name of
    the address that sent it. The machine that runs the tests may have no name
    server: the lookup would block a worker until it gives up."""
    monkeypatch.setattr(
        "homeassistant.components.http.ban.gethostbyaddr",
        lambda address: (address, [], [address]),
    )


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test sandbox has no default route: announce the loopback address."""
    for module in ("video", "net"):
        monkeypatch.setattr(
            f"custom_components.bticino_easykit.protocol.{module}.primary_local_ip",
            lambda: "127.0.0.1",
        )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.login.primary_local_ip",
        lambda: "127.0.0.1",
        # Unless a test points them at its fake server, the SIP endpoints are a
        # closed port of the loopback interface: nothing can reach BTicino.
    )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_SERVER", "127.0.0.1"
    )
    monkeypatch.setattr("custom_components.bticino_easykit.protocol.const.SIP_PORT", 1)


@pytest.fixture(name="sip_server")
async def sip_server_fixture(socket_enabled: None) -> AsyncIterator[FakeSipServer]:
    """Run a fake SIP server for the test (sockets are allowed on loopback)."""
    server = await FakeSipServer().start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def sip_patch(
    sip_server: FakeSipServer, monkeypatch: pytest.MonkeyPatch
) -> FakeSipServer:
    """Point the integration at the fake SIP server.

    The protocol verifies the SIP server against the private Legrand root. For
    the tests that root is replaced by the certificate of the fake server, so
    verification stays on: a server with any other certificate is still refused.
    """
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.tls.LEGRAND_ROOT_CA",
        sip_server.ca_pem,
    )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_SERVER", "127.0.0.1"
    )
    monkeypatch.setattr(
        "custom_components.bticino_easykit.protocol.const.SIP_PORT", sip_server.port
    )
    return sip_server


def add_entry(hass: HomeAssistant, **overrides: Any) -> MockConfigEntry:
    """Add a config entry with complete fake data."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=make_entry_data(**overrides), unique_id=PLANT_ID
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def started_entry(
    hass: HomeAssistant, sip_patch: FakeSipServer
) -> AsyncIterator[tuple[MockConfigEntry, BticinoHub]]:
    """A loaded config entry, connected to the fake SIP server."""
    entry = add_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.wait_for(sip_patch.registered.wait(), 10)
    yield entry, entry.runtime_data
    if entry.state is not ConfigEntryState.NOT_LOADED:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


# --- SRTP reference encryptor (RFC 3711) ----------------------------------------


class SrtpReferenceEncryptor:
    """Encrypts RTP packets the way RFC 3711 says, independently of the code."""

    def __init__(
        self, inline_key: str, *, suite: str = "AES_CM_128_HMAC_SHA1_80"
    ) -> None:
        raw = base64.b64decode(inline_key)
        self.enc_key, self.auth_key, self.salt = derive_session_keys(
            raw[:16], raw[16:30]
        )
        self.tag_length = 10 if suite.endswith("80") else 4

    def encrypt(self, packet: bytes, roc: int = 0) -> bytes:
        seq = int.from_bytes(packet[2:4], "big")
        ssrc = int.from_bytes(packet[8:12], "big")
        iv = bytearray(self.salt + b"\x00\x00")
        for index, value in enumerate(
            [(ssrc >> 24) & 255, (ssrc >> 16) & 255, (ssrc >> 8) & 255, ssrc & 255]
        ):
            iv[4 + index] ^= value
        for index, value in enumerate(
            [(roc >> 24) & 255, (roc >> 16) & 255, (roc >> 8) & 255, roc & 255]
        ):
            iv[8 + index] ^= value
        iv[12] ^= (seq >> 8) & 255
        iv[13] ^= seq & 255
        encryptor = Cipher(
            algorithms.AES(self.enc_key), modes.CTR(bytes(iv))
        ).encryptor()
        body = packet[:12] + encryptor.update(packet[12:]) + encryptor.finalize()
        tag = hmac.new(
            self.auth_key, body + roc.to_bytes(4, "big"), hashlib.sha1
        ).digest()
        return body + tag[: self.tag_length]


def make_inline_key() -> str:
    """Return an SDP ``inline`` key: 16 bytes of key and 14 of salt."""
    return base64.b64encode(secrets.token_bytes(30)).decode()


# --- H.264 test stream ----------------------------------------------------------

START_CODE = b"\x00\x00\x00\x01"


@pytest.fixture(scope="session")
def h264_stream() -> bytes:
    """A short H.264 Annex-B video, encoded with the same PyAV HA installs."""
    import fractions

    import av
    import numpy as np

    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height, encoder.pix_fmt = 320, 240, "yuv420p"
    encoder.time_base = fractions.Fraction(1, 25)
    # One slice per picture, so each picture is one access unit.
    encoder.options = {
        "profile": "baseline",
        "tune": "zerolatency",
        "crf": "23",
        "sliced-threads": "0",
        "threads": "1",
    }
    output = bytearray()
    for index in range(8):
        pixels = np.zeros((240, 320, 3), dtype=np.uint8)
        pixels[..., 0] = 20 + index * 20
        pixels[..., 1] = 90
        pixels[..., 2] = 180 - index * 10
        # A yellow rectangle in the middle (not green: green frames are the
        # corrupted ones the integration rejects).
        pixels[30:210, 40:280, 0] = 230
        pixels[30:210, 40:280, 1] = 230
        pixels[30:210, 40:280, 2] = 60
        frame = av.VideoFrame.from_ndarray(pixels, format="rgb24").reformat(
            format="yuv420p"
        )
        frame.pts = index
        for packet in encoder.encode(frame):
            output += bytes(packet)
    for packet in encoder.encode(None):
        output += bytes(packet)
    return bytes(output)


def split_access_units(stream: bytes) -> list[bytes]:
    """Split an Annex-B stream into access units (one per picture)."""
    nals = [
        nal[1:] if nal.startswith(b"\x00") else nal
        for nal in re.split(b"\x00\x00\x01", stream)
        if nal and nal != b"\x00"
    ]
    units: list[list[bytes]] = []
    parameter_sets: list[bytes] = []
    for nal in nals:
        nal_type = nal[0] & 0x1F
        if nal_type in (7, 8):
            parameter_sets.append(nal)
        elif nal_type == 5:
            units.append([*parameter_sets, nal])
            parameter_sets = []
        elif nal_type == 1:
            units.append([nal])
    return [b"".join(START_CODE + nal for nal in unit) for unit in units]


def _fu_a(nal: bytes, size: int = 600) -> list[bytes]:
    indicator = nal[0] & 0xE0 | 28
    nal_type = nal[0] & 0x1F
    pieces = []
    for offset in range(1, len(nal), size):
        chunk = nal[offset : offset + size]
        start = offset == 1
        end = offset + size >= len(nal)
        pieces.append(
            bytes([indicator, (0x80 if start else 0) | (0x40 if end else 0) | nal_type])
            + chunk
        )
    return pieces


def packetize(
    units: list[bytes], *, ssrc: int = 0x12345678, first_seq: int = 100
) -> list[bytes]:
    """Turn access units into RTP packets (single NAL units and FU-A)."""
    packets: list[bytes] = []
    seq = first_seq
    for timestamp, unit in enumerate(units):
        nals = unit.split(START_CODE)[1:]
        for n, nal in enumerate(nals):
            pieces = [nal] if len(nal) <= 600 else _fu_a(nal)
            for p, piece in enumerate(pieces):
                marker = n == len(nals) - 1 and p == len(pieces) - 1
                packets.append(
                    bytes([0x80, (0x80 if marker else 0) | 96])
                    + seq.to_bytes(2, "big")
                    + (timestamp * 3000).to_bytes(4, "big")
                    + ssrc.to_bytes(4, "big")
                    + piece
                )
                seq += 1
    return packets


def encrypt_packets(
    packets: list[bytes], inline_key: str, **kwargs: Any
) -> list[bytes]:
    """Turn RTP packets into SRTP packets."""
    encryptor = SrtpReferenceEncryptor(inline_key, **kwargs)
    return [encryptor.encrypt(packet) for packet in packets]
