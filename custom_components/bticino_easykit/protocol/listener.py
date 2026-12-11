"""Persistent SIP listener: receives the doorbell calls.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/sip/BticinoSipListener.js``),
MIT, Copyright (c) 2025 Simone Di Maio, with the ring handling of the add-on
(``addon-reference/bticino_easykit/app/index.js``), MIT, Copyright (c) 2026
Gapman1980.

The listener keeps one TLS connection to the BTicino SIP server registered for
the SIP account of this Home Assistant. When someone presses the button, the
server sends an ``INVITE``; the call ends with ``CANCEL`` (with a ``Reason``
header when it was answered elsewhere) or ``BYE``.

The protocol layer knows nothing about entities: it reports calls through the
callbacks of ``SipListenerCallbacks``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
import re
from typing import Any

from .const import (
    SIP_DOMAIN,
    SIP_IDLE_TIMEOUT,
    SIP_KEEPALIVE_INTERVAL,
    SIP_PORT,
    SIP_RECONNECT_DELAY,
    SIP_REGISTER_EXPIRES,
    SIP_SERVER,
    SIP_USER_AGENT,
)
from .exceptions import BticinoConnectionError, BticinoSipError
from .sip import (
    SdpSession,
    SipMessage,
    SipStreamFramer,
    build_authorization,
    build_request,
    build_response,
    parse_digest_challenge,
    parse_sdp,
    parse_sip_message,
    random_branch,
    random_call_id,
    random_tag,
)
from .tls import create_sip_ssl_context

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 20.0
RESPONSE_TIMEOUT = 15.0
MAX_RECONNECT_DELAY = 300.0
MAX_TRACKED_CALLS = 16

# RFC 3326 Reason header values that mean "answered on another device".
_ANSWERED_ELSEWHERE_RE = re.compile(
    r"cause\s*=\s*200|completed\s+elsewhere|answered\s+elsewhere", re.IGNORECASE
)


@dataclass(slots=True)
class SipAccount:
    """The SIP account registered for this Home Assistant on the plant."""

    sip_uri: str
    sip_password: str

    @property
    def username(self) -> str:
        """Return the user part of the SIP URI."""
        clean = re.sub(r"^sips?:", "", self.sip_uri, flags=re.IGNORECASE).strip()
        return clean.split("@")[0].strip()

    @property
    def domain(self) -> str:
        """Return the domain of the SIP URI."""
        parts = re.sub(r"^sips?:", "", self.sip_uri, flags=re.IGNORECASE).split("@")
        return parts[1].strip() if len(parts) > 1 and parts[1].strip() else SIP_DOMAIN


@dataclass(slots=True)
class IncomingCall:
    """An incoming call (someone pressed the button)."""

    call_id: str
    from_uri: str
    to_uri: str
    received_at: datetime
    offer: SdpSession | None = None
    request: SipMessage | None = field(default=None, repr=False)
    _send: Callable[[bytes], None] | None = field(default=None, repr=False)
    response_sent: bool = False

    async def respond(
        self,
        status: int,
        reason: str,
        *,
        body: bytes = b"",
        extra_headers: Sequence[tuple[str, str]] = (),
        to_tag: str | None = None,
    ) -> None:
        """Answer the INVITE with a provisional or final response."""
        if self._send is None or self.request is None:
            raise BticinoConnectionError("The call is no longer connected")
        self._send(
            build_response(
                status,
                reason,
                self.request,
                extra_headers=extra_headers,
                body=body,
                to_tag=to_tag,
            )
        )
        self.response_sent = True


type Callback = Callable[..., Awaitable[None]]
"""An asynchronous callback of the listener."""


async def _noop(*_args: Any) -> None:
    """Do nothing, whatever the event."""


@dataclass(slots=True)
class SipListenerCallbacks:
    """What the listener reports back. Every member is optional."""

    on_registered: Callback = _noop
    on_disconnected: Callback = _noop
    on_invite: Callback = _noop
    on_call_answered: Callback = _noop
    on_call_missed: Callback = _noop
    on_call_ended: Callback = _noop


class SipListener:
    """Keep a SIP registration alive and turn incoming requests into events."""

    def __init__(
        self,
        *,
        account: SipAccount,
        cert_pem: str,
        key_pem: str,
        callbacks: SipListenerCallbacks,
        server: str = SIP_SERVER,
        port: int = SIP_PORT,
        extra_ca_pem: str | None = None,
        keepalive_interval: float = SIP_KEEPALIVE_INTERVAL,
        reconnect_delay: float = SIP_RECONNECT_DELAY,
        register_expires: int = SIP_REGISTER_EXPIRES,
        idle_timeout: float = SIP_IDLE_TIMEOUT,
    ) -> None:
        """Create the listener; call ``start`` to connect."""
        self._account = account
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._callbacks = callbacks
        self._server = server
        self._port = port
        self._extra_ca_pem = extra_ca_pem
        self._keepalive_interval = keepalive_interval
        self._reconnect_delay = reconnect_delay
        self._register_expires = register_expires
        self._idle_timeout = idle_timeout

        self._task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._register_task: asyncio.Task[None] | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._framer = SipStreamFramer()
        self._local_tag = random_tag()
        self._local_ip = "127.0.0.1"
        self._local_port = 5060
        self._calls: dict[str, IncomingCall] = {}
        self._register_waiter: asyncio.Future[SipMessage] | None = None
        self._stopping = False
        self._registered = False
        self.reconnect_attempts = 0
        self.last_error: str | None = None

    @property
    def registered(self) -> bool:
        """Return whether the SIP registration is active."""
        return self._registered

    def update_certificates(self, cert_pem: str, key_pem: str) -> None:
        """Use a new client certificate from the next connection on."""
        self._cert_pem = cert_pem
        self._key_pem = key_pem

    async def start(self) -> None:
        """Connect and keep the registration alive until ``stop``."""
        if self._task is None:
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="bticino-sip-listener")

    async def stop(self) -> None:
        """Close the connection and stop reconnecting."""
        self._stopping = True
        self._registered = False
        for task in (self._register_task, self._keepalive_task, self._task):
            if task is not None:
                task.cancel()
        self._close_connection()
        for task in (self._register_task, self._keepalive_task, self._task):
            if task is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self._register_task = self._keepalive_task = self._task = None

    # --- Connection loop -----------------------------------------------------

    async def _run(self) -> None:
        # Read when first needed, so a changed delay applies to a running listener.
        delay: float | None = None
        while not self._stopping:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.last_error = f"{type(err).__name__}: {err}"[:300]
                _LOGGER.debug("SIP listener session ended: %s", err)
            was_registered, self._registered = self._registered, False
            self._close_connection()
            if self._stopping:
                break
            if was_registered:
                await self._run_callback(self._callbacks.on_disconnected)
            self.reconnect_attempts += 1
            if delay is None:
                delay = self._reconnect_delay
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, MAX_RECONNECT_DELAY)

    async def _session(self) -> None:
        """Connect, register and read until the connection is lost."""
        context = await asyncio.to_thread(
            create_sip_ssl_context,
            self._cert_pem,
            self._key_pem,
            extra_ca_pem=self._extra_ca_pem,
        )
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                self._server, self._port, ssl=context, server_hostname=self._server
            ),
            timeout=CONNECT_TIMEOUT,
        )
        self._writer = writer
        sockname = writer.get_extra_info("sockname")
        if sockname:
            self._local_ip, self._local_port = sockname[0], sockname[1]
        self._framer.reset()
        # Read first: the REGISTER below waits for a response that only the
        # read loop can deliver.
        read_task = asyncio.create_task(
            self._read_loop(reader), name="bticino-sip-reader"
        )
        try:
            await self._register()
        except BaseException:
            read_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await read_task
            self._close_connection()
            raise
        self._registered = True
        self.reconnect_attempts = 0
        self.last_error = None
        await self._run_callback(self._callbacks.on_registered)
        # A new keepalive per session: the loop of the previous one has left
        # (it stops when the connection drops), and without a new task the
        # registration would lapse after one outage and rings would stop
        # arriving while "registered" still says yes.
        self._cancel_keepalive()
        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(), name="bticino-sip-keepalive"
        )
        try:
            await read_task
        finally:
            read_task.cancel()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while not self._stopping:
            try:
                data = await asyncio.wait_for(
                    reader.read(65536), timeout=self._idle_timeout
                )
            except TimeoutError:
                # Nothing arrived for a long time: re-register to keep alive.
                self._request_keepalive()
                continue
            if not data:
                raise BticinoConnectionError("The SIP server closed the connection")
            for raw in self._framer.feed(data):
                message = parse_sip_message(raw)
                if message is None:
                    continue
                if message.is_response:
                    self._handle_response(message)
                else:
                    await self._handle_request(message)

    async def _keepalive_loop(self) -> None:
        """Re-register on the interval, as long as the connection is up."""
        while not self._stopping:
            await asyncio.sleep(self._keepalive_interval)
            if self._stopping or not self._registered:
                return
            await self._register_once()

    def _cancel_keepalive(self) -> None:
        """Forget the keepalive of the previous session, if any is left."""
        task, self._keepalive_task = self._keepalive_task, None
        if task is not None:
            task.cancel()

    def _request_keepalive(self) -> None:
        """Re-register now, at most one at a time."""
        if self._register_task is not None or self._stopping:
            return
        self._register_task = asyncio.create_task(
            self._register_once(), name="bticino-sip-reregister"
        )

    async def _register_once(self) -> None:
        try:
            await self._register()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("SIP re-registration failed, reconnecting: %s", err)
            self._registered = False
            self._close_connection()
        finally:
            self._register_task = None

    # --- Register ------------------------------------------------------------

    async def _register(self) -> None:
        """Send REGISTER, answer the digest challenge, wait for 200 OK."""
        username, domain = self._account.username, self._account.domain
        call_id, tag, cseq = random_call_id(), random_tag(), 1
        proxy_auth: str | None = None
        nonce_count = 0

        for _ in range(4):
            headers: list[tuple[str, str]] = [
                (
                    "Via",
                    f"SIP/2.0/TLS {self._local_ip}:{self._local_port};"
                    f"branch={random_branch()};rport",
                ),
                ("From", f"<sip:{username}@{domain}>;tag={tag}"),
                ("To", f"<sip:{username}@{domain}>"),
                ("Call-ID", call_id),
                ("CSeq", f"{cseq} REGISTER"),
                (
                    "Contact",
                    f"<sip:{username}@{self._local_ip}:{self._local_port};"
                    f"transport=tls>;expires={self._register_expires}",
                ),
                ("Max-Forwards", "70"),
                ("User-Agent", SIP_USER_AGENT),
                ("Supported", "replaces, outbound, gruu, path"),
            ]
            if proxy_auth:
                headers.append(("Proxy-Authorization", proxy_auth))

            self._register_waiter = asyncio.get_running_loop().create_future()
            self._send(build_request("REGISTER", f"sip:{domain}", headers))
            try:
                response = await asyncio.wait_for(
                    self._register_waiter, timeout=RESPONSE_TIMEOUT
                )
            finally:
                self._register_waiter = None

            if response.status in (401, 407):
                challenge_value = (
                    response.header("proxy-authenticate")
                    or response.header("www-authenticate")
                    or ""
                )
                nonce_count += 1
                _, proxy_auth = build_authorization(
                    "Proxy-Authorization",
                    parse_digest_challenge(challenge_value),
                    username=username,
                    password=self._account.sip_password,
                    method="REGISTER",
                    uri=f"sip:{domain}",
                    nonce_count=nonce_count,
                )
                cseq += 1
                continue
            if response.status == 200:
                return
            raise BticinoSipError(
                f"The SIP registration was rejected ({response.status})",
                status=response.status,
            )
        raise BticinoSipError("The SIP registration did not succeed")

    # --- Incoming traffic ----------------------------------------------------

    def _handle_response(self, message: SipMessage) -> None:
        waiter = self._register_waiter
        if (
            waiter is not None
            and not waiter.done()
            and message.cseq_method == "REGISTER"
        ):
            waiter.set_result(message)

    async def _handle_request(self, message: SipMessage) -> None:
        method = message.method or ""
        if method == "INVITE":
            await self._handle_invite(message)
            return
        if method == "ACK":
            return

        if method == "BYE":
            self._send(build_response(200, "OK", message, to_tag=self._local_tag))
            call_id = message.call_id or ""
            self._calls.pop(call_id, None)
            await self._run_callback(self._callbacks.on_call_ended, call_id, "BYE")
            return

        if method == "CANCEL":
            await self._handle_cancel(message)
            return

        # OPTIONS pings, MESSAGE and anything else: acknowledge and move on.
        self._send(build_response(200, "OK", message, to_tag=self._local_tag))

    async def _handle_cancel(self, message: SipMessage) -> None:
        call_id = message.call_id or ""
        self._send(build_response(200, "OK", message, to_tag=self._local_tag))
        call = self._calls.pop(call_id, None)
        if call is not None and call.request is not None:
            # The INVITE only had provisional responses: terminate it (RFC 3261 9.2).
            self._send(
                build_response(
                    487, "Request Terminated", call.request, to_tag=self._local_tag
                )
            )
        reason = message.header("reason") or ""
        if _ANSWERED_ELSEWHERE_RE.search(reason):
            await self._run_callback(self._callbacks.on_call_answered, call_id, reason)
        else:
            await self._run_callback(self._callbacks.on_call_missed, call_id, reason)
        await self._run_callback(self._callbacks.on_call_ended, call_id, "CANCEL")

    async def _handle_invite(self, message: SipMessage) -> None:
        call_id = message.call_id or random_call_id()
        offer = None
        if message.body and b"v=0" in message.body[:64]:
            offer = parse_sdp(message.body)
        call = IncomingCall(
            call_id=call_id,
            from_uri=message.header("from") or "",
            to_uri=message.header("to") or "",
            received_at=datetime.now(UTC),
            offer=offer,
            request=message,
            _send=self._send,
        )
        self._calls[call_id] = call
        while len(self._calls) > MAX_TRACKED_CALLS:
            self._calls.pop(next(iter(self._calls)))

        await self._run_callback(self._callbacks.on_invite, call)

        if not call.response_sent:
            # Default answer, as the library does; the callback may have sent a
            # 183 Session Progress instead when the video preview is enabled.
            self._send(build_response(180, "Ringing", message, to_tag=self._local_tag))
            call.response_sent = True

    # --- Helpers -------------------------------------------------------------

    def _send(self, raw: bytes) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise BticinoConnectionError("The SIP connection is closed")
        writer.write(raw)

    def _close_connection(self) -> None:
        writer, self._writer = self._writer, None
        self._calls.clear()
        if writer is not None:
            with suppress(Exception):
                writer.close()

    async def _run_callback(self, callback: Callback, *args: Any) -> None:
        """Run a callback; a failing callback must not take the listener down."""
        try:
            await callback(*args)
        except Exception:
            _LOGGER.exception("Unexpected error in a SIP listener callback")
