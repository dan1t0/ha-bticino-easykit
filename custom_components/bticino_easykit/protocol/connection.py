"""One SIP over TLS connection used for short requests (video call, door opening).

Ported from the request/response handling of ``bticino-door-entry`` v2.1.0
(``lib/video/BticinoVideoStreamer.js``), MIT, Copyright (c) 2025 Simone Di Maio.

A background task reads everything the server sends. Provisional responses
(``100 Trying``, ``180 Ringing``) are skipped, requests that arrive while a
response is awaited (``OPTIONS``, ``BYE``) are answered, and ``request`` returns
the first final response of the call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import logging

from .const import SIP_PORT, SIP_SERVER, SIP_USER_AGENT
from .exceptions import BticinoConnectionError, BticinoTimeoutError
from .sip import SipMessage, SipStreamFramer, build_response, parse_sip_message
from .tls import create_sip_ssl_context

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 20.0
RESPONSE_TIMEOUT = 15.0

RequestHandler = Callable[[SipMessage], Awaitable[None]]


class SipConnection:
    """A SIP connection over TLS with mutual authentication."""

    def __init__(
        self,
        *,
        cert_pem: str,
        key_pem: str,
        server: str = SIP_SERVER,
        port: int = SIP_PORT,
        extra_ca_pem: str | None = None,
        user_agent: str = SIP_USER_AGENT,
        on_request: RequestHandler | None = None,
    ) -> None:
        """Create the connection; ``on_request`` sees every incoming request."""
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._server = server
        self._port = port
        self._extra_ca_pem = extra_ca_pem
        self._user_agent = user_agent
        self._on_request = on_request
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._framer = SipStreamFramer()
        self._reader_task: asyncio.Task[None] | None = None
        self._waiter: asyncio.Future[SipMessage] | None = None
        self._waiter_call_id: str | None = None
        self.local_ip = "127.0.0.1"
        self.local_port = 5060
        self._closed = False

    @property
    def closed(self) -> bool:
        """Return whether the connection is closed."""
        return self._closed

    async def connect(self) -> None:
        """Open the TLS connection."""
        context = await asyncio.to_thread(
            create_sip_ssl_context,
            self._cert_pem,
            self._key_pem,
            extra_ca_pem=self._extra_ca_pem,
        )
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._server, self._port, ssl=context, server_hostname=self._server
                ),
                timeout=CONNECT_TIMEOUT,
            )
        except TimeoutError as err:
            raise BticinoTimeoutError(
                f"The BTicino SIP service did not answer ({self._server}:{self._port})"
            ) from err
        except OSError as err:
            # Includes certificate verification failures: the connection is
            # refused, never downgraded.
            raise BticinoConnectionError(
                f"Cannot connect to {self._server}:{self._port}: {err}"
            ) from err
        sockname = self._writer.get_extra_info("sockname")
        if sockname:
            self.local_ip, self.local_port = sockname[0], sockname[1]
        self._reader_task = asyncio.create_task(self._read_loop())

    def send(self, raw: bytes) -> None:
        """Write a message to the connection."""
        writer = self._writer
        if writer is None or writer.is_closing() or self._closed:
            raise BticinoConnectionError("The SIP connection is closed")
        writer.write(raw)

    async def request(
        self,
        raw: bytes,
        *,
        call_id: str | None = None,
        timeout: float = RESPONSE_TIMEOUT,
    ) -> SipMessage:
        """Send a request and wait for its final response."""
        if self._waiter is not None:
            raise RuntimeError("Another SIP request is already waiting")
        waiter = asyncio.get_running_loop().create_future()
        self._waiter = waiter
        self._waiter_call_id = call_id
        try:
            self.send(raw)
            return await asyncio.wait_for(waiter, timeout=timeout)
        except TimeoutError as err:
            raise BticinoTimeoutError(
                "The BTicino SIP service did not answer in time"
            ) from err
        finally:
            self._waiter = None
            self._waiter_call_id = None

    async def close(self) -> None:
        """Close the connection."""
        self._closed = True
        task, self._reader_task = self._reader_task, None
        writer, self._writer = self._writer, None
        if task is not None:
            task.cancel()
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        waiter, self._waiter = self._waiter, None
        if waiter is not None and not waiter.done():
            waiter.set_exception(
                BticinoConnectionError("The SIP connection was closed")
            )

    async def _read_loop(self) -> None:
        reader = self._reader
        try:
            while not self._closed:
                data = await reader.read(65536)
                if not data:
                    break
                for raw in self._framer.feed(data):
                    message = parse_sip_message(raw)
                    if message is None:
                        continue
                    if message.is_response:
                        self._dispatch_response(message)
                    else:
                        await self._handle_request(message)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError) as err:
            _LOGGER.debug("SIP connection lost: %s", err)
        finally:
            self._closed = True
            waiter = self._waiter
            if waiter is not None and not waiter.done():
                waiter.set_exception(
                    BticinoConnectionError("The SIP connection was closed")
                )

    def _dispatch_response(self, message: SipMessage) -> None:
        waiter = self._waiter
        if waiter is None or waiter.done():
            return
        if (
            self._waiter_call_id
            and message.call_id
            and message.call_id != self._waiter_call_id
        ):
            return
        if message.status is not None and message.status >= 200:
            waiter.set_result(message)

    async def _handle_request(self, message: SipMessage) -> None:
        method = message.method or ""
        if method == "ACK":
            return
        try:
            self.send(
                build_response(
                    200, "Ok", message, to_tag=None, user_agent=self._user_agent
                )
            )
        except BticinoConnectionError:
            return
        if self._on_request is not None:
            try:
                await self._on_request(message)
            except Exception:
                _LOGGER.exception("Unexpected error handling a SIP request")
