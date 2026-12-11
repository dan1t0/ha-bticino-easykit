"""A fake media relay: sends SRTP to whoever sends it a packet first."""

from __future__ import annotations

import asyncio

from tests.conftest import SrtpReferenceEncryptor, track


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, relay: FakeRelay) -> None:
        self.relay = relay

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.relay.on_datagram(data, addr)

    def error_received(self, exc: Exception | None) -> None:
        pass


class FakeRelay:
    """The media relay of the cloud, on the loopback interface.

    Like the real one, it "latches" on the first packet it receives and then
    sends the media to that address. ``inline_key`` is the SRTP key the relay
    announces in its SDP answer.
    """

    def __init__(self, inline_key: str, *, interval: float = 0.03) -> None:
        self.inline_key = inline_key
        self.interval = interval
        self.encryptor = SrtpReferenceEncryptor(inline_key)
        self.port = 0
        self.client: tuple[str, int] | None = None
        self.sent = 0
        self.packets: list[bytes] = []
        self._transport: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> FakeRelay:
        """Bind a UDP port on the loopback interface."""
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _Protocol(self), local_addr=("127.0.0.1", 0)
        )
        self.port = self._transport.get_extra_info("sockname")[1]
        return track(self)

    async def stop(self) -> None:
        """Stop sending."""
        if self._task is not None:
            self._task.cancel()
        if self._transport is not None:
            self._transport.close()

    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.client is None:
            self.client = addr
            self._task = asyncio.get_running_loop().create_task(self._send_media())

    def send_now(self, packet: bytes, addr: tuple[str, int]) -> None:
        """Send one SRTP packet to an address, outside of the stream."""
        assert self._transport is not None
        self._transport.sendto(self.encryptor.encrypt(packet), addr)

    async def _send_media(self) -> None:
        assert self.client is not None
        index = 0
        while True:
            packet = self.packets[index % len(self.packets)]
            assert self._transport is not None
            self._transport.sendto(self.encryptor.encrypt(packet), self.client)
            self.sent += 1
            index += 1
            await asyncio.sleep(self.interval)

    async def wait_until(self, count: int, timeout: float = 5.0) -> None:
        """Wait until at least ``count`` packets were sent."""

        async def _wait() -> None:
            while self.sent < count:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_wait(), timeout)
