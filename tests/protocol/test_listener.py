"""The SIP listener against a fake SIP server over TLS."""

from __future__ import annotations

import asyncio

from custom_components.bticino_easykit.protocol import (
    IncomingCall,
    SipAccount,
    SipListener,
    SipListenerCallbacks,
    build_request,
)
from custom_components.bticino_easykit.protocol.listener import SIP_USER_AGENT
from tests.conftest import (
    SIP_DOMAIN,
    SIP_PASSWORD,
    SIP_URI,
    FakeSipServer,
    eventually,
    make_certificate,
    track,
)

CHALLENGE = (
    f'Digest realm="{SIP_DOMAIN}", nonce="nonce-0001", '
    'opaque="opaque-0001", algorithm=MD5, qop="auth"'
)


class Events:
    """What the listener reported."""

    def __init__(self) -> None:
        self.log: list[tuple[str, str]] = []
        self.invite = asyncio.Event()
        self.registered = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.ended = asyncio.Event()
        self.last_call: IncomingCall | None = None

    def callbacks(self) -> SipListenerCallbacks:
        async def on_invite(call: IncomingCall) -> None:
            self.last_call = call
            self.log.append(("invite", call.call_id))
            self.invite.set()

        async def on_registered() -> None:
            self.log.append(("registered", ""))
            self.registered.set()

        async def on_disconnected() -> None:
            self.log.append(("disconnected", ""))
            self.disconnected.set()

        async def on_answered(call_id: str, reason: str) -> None:
            self.log.append(("answered", reason))
            self.ended.set()

        async def on_missed(call_id: str, reason: str) -> None:
            self.log.append(("missed", reason))
            self.ended.set()

        async def on_ended(call_id: str, method: str) -> None:
            self.log.append(("ended", method))

        return SipListenerCallbacks(
            on_registered=on_registered,
            on_disconnected=on_disconnected,
            on_invite=on_invite,
            on_call_answered=on_answered,
            on_call_missed=on_missed,
            on_call_ended=on_ended,
        )


def make_listener(
    server: FakeSipServer,
    callbacks: SipListenerCallbacks,
    *,
    extra_ca_pem: str | None | bool = True,
    password: str = SIP_PASSWORD,
    **kwargs: float,
) -> SipListener:
    cert_pem, key_pem = make_certificate()
    options: dict[str, float] = {"keepalive_interval": 3600, "reconnect_delay": 0.1}
    options.update(kwargs)
    return track(
        SipListener(
            account=SipAccount(sip_uri=SIP_URI, sip_password=password),
            cert_pem=cert_pem,
            key_pem=key_pem,
            callbacks=callbacks,
            server="127.0.0.1",
            port=server.port,
            extra_ca_pem=server.ca_pem if extra_ca_pem is True else None,
            **options,
        )
    )


async def test_register_with_digest_authentication(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)
    assert listener.registered
    assert events.log == [("registered", "")]

    registers = sip_server.requests("REGISTER")
    assert len(registers) == 2
    plain, authenticated = registers
    assert plain.header("proxy-authorization") is None
    assert plain.uri == f"sip:{SIP_DOMAIN}"
    assert plain.cseq == "1 REGISTER"
    assert "expires=600" in (plain.header("contact") or "")
    assert plain.header("user-agent") == SIP_USER_AGENT
    assert authenticated.header("proxy-authorization")
    assert authenticated.cseq == "2 REGISTER"
    assert authenticated.call_id == plain.call_id
    assert authenticated.header("from") == plain.header("from")
    assert SIP_PASSWORD not in str(authenticated.headers)
    assert sip_server.verify_digest(authenticated, "REGISTER", f"sip:{SIP_DOMAIN}")

    await listener.stop()
    assert not listener.registered
    await asyncio.sleep(0.1)
    assert sip_server.writers == []


async def test_server_with_an_untrusted_certificate_is_refused(
    sip_server: FakeSipServer,
) -> None:
    """TLS verification stays on: only the pinned (here: test) CA is accepted."""
    events = Events()
    listener = make_listener(sip_server, events.callbacks(), extra_ca_pem=False)
    await listener.start()

    async def _failed() -> None:
        while listener.last_error is None:
            await asyncio.sleep(0.05)

    await asyncio.wait_for(_failed(), 10)
    assert not listener.registered
    assert "CERTIFICATE_VERIFY_FAILED" in (listener.last_error or "")
    assert not events.log
    await listener.stop()


async def test_wrong_password_is_rejected(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks(), password="wrong")
    await listener.start()

    async def _failed() -> None:
        while listener.last_error is None:
            await asyncio.sleep(0.05)

    await asyncio.wait_for(_failed(), 10)
    assert not listener.registered
    assert "403" in (listener.last_error or "")
    assert not events.log
    await listener.stop()


async def test_ringing_missed_and_answered_elsewhere(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)

    # Somebody presses the button.
    sip_server.push(sip_server.invite("call-1"))
    await asyncio.wait_for(events.invite.wait(), 5)
    call = events.last_call
    assert call is not None and call.call_id == "call-1"
    assert call.from_uri.startswith("<sip:panel@")
    assert call.offer is None  # no SDP in this INVITE
    assert call.response_sent  # 180 Ringing was sent by the listener

    # Nobody answers: CANCEL without "answered elsewhere".
    events.ended.clear()
    sip_server.push(sip_server.cancel("call-1", reason='SIP;cause=480;text="Timeout"'))
    await asyncio.wait_for(events.ended.wait(), 5)
    assert ("missed", 'SIP;cause=480;text="Timeout"') in events.log
    assert ("ended", "CANCEL") in events.log
    # For the CANCEL a 200 OK, and the INVITE is terminated with 487.
    await eventually(lambda: len(sip_server.responses(487)) == 1)
    assert len(sip_server.responses(200)) == 1
    assert sip_server.responses(487)[0].call_id == "call-1"

    # Answered on the indoor monitor or on a phone.
    events.invite.clear()
    events.ended.clear()
    sip_server.push(sip_server.invite("call-2"))
    await asyncio.wait_for(events.invite.wait(), 5)
    sip_server.push(
        sip_server.cancel(
            "call-2", reason='SIP;cause=200;text="Call completed elsewhere"'
        )
    )
    await asyncio.wait_for(events.ended.wait(), 5)
    assert ("answered", 'SIP;cause=200;text="Call completed elsewhere"') in events.log
    assert not any(
        entry == ("missed", 'SIP;cause=200;text="Call completed elsewhere"')
        for entry in events.log
    )

    # A call that was accepted ends with BYE.
    sip_server.push(sip_server.bye("call-3"))

    async def _bye() -> None:
        while ("ended", "BYE") not in events.log:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_bye(), 5)
    assert sip_server.responses(200)[-1].cseq == "1 BYE"
    await listener.stop()


async def test_preview_hook_can_answer_before_the_default(
    sip_server: FakeSipServer,
) -> None:
    """A callback that already answered the INVITE keeps the listener silent."""

    answered: list[str] = []

    async def on_invite(call: IncomingCall) -> None:
        answered.append(call.call_id)
        await call.respond(183, "Session Progress", body=b"v=0")

    cert_pem, key_pem = make_certificate()
    listener = track(
        SipListener(
            account=SipAccount(sip_uri=SIP_URI, sip_password=SIP_PASSWORD),
            cert_pem=cert_pem,
            key_pem=key_pem,
            callbacks=SipListenerCallbacks(on_invite=on_invite),
            server="127.0.0.1",
            port=sip_server.port,
            extra_ca_pem=sip_server.ca_pem,
        )
    )
    await listener.start()
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    sip_server.push(
        sip_server.invite("call-preview", sdp="v=0\r\nm=video 1 RTP/SAVP 96\r\n")
    )

    async def _answered() -> None:
        while not answered:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_answered(), 5)
    await asyncio.sleep(0.1)
    assert answered == ["call-preview"]
    # The client only answered with the 183 of the hook, no 180 Ringing.
    assert [m.status for m in sip_server.received if m.is_response] == [183]
    await listener.stop()


async def test_options_ping_and_unknown_requests_are_acknowledged(
    sip_server: FakeSipServer,
) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)
    sip_server.push(sip_server.options())
    sip_server.push(
        build_request(
            "INFO", f"sip:user@{SIP_DOMAIN}", [("Call-ID", "i1"), ("CSeq", "1 INFO")]
        )
    )
    sip_server.push(
        build_request(
            "ACK", f"sip:user@{SIP_DOMAIN}", [("Call-ID", "i2"), ("CSeq", "1 ACK")]
        )
    )

    async def _acked() -> None:
        while len(sip_server.responses(200)) < 2:  # OPTIONS and INFO
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_acked(), 5)
    await asyncio.sleep(0.1)
    assert len(sip_server.responses(200)) == 2  # ACK gets no answer
    await listener.stop()


async def test_fragmented_and_coalesced_messages(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)

    invite = sip_server.invite("call-split", sdp="v=0\r\n" * 200)
    # Byte by byte: the library parsed every chunk as a whole message.
    for index in range(0, len(invite), 7):
        sip_server.push(invite[index : index + 7])
    await asyncio.wait_for(events.invite.wait(), 5)
    assert events.last_call is not None
    assert events.last_call.offer is not None

    # Two requests in one write.
    events.ended.clear()
    sip_server.push(sip_server.cancel("call-split") + sip_server.bye("call-after"))
    await asyncio.wait_for(events.ended.wait(), 5)

    async def _bye() -> None:
        while ("ended", "BYE") not in events.log:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_bye(), 5)
    await listener.stop()


async def test_the_same_invite_twice_is_two_events_for_the_hub_to_sort_out(
    sip_server: FakeSipServer,
) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)
    sip_server.push(sip_server.invite("call-dup"))
    sip_server.push(sip_server.invite("call-dup"))

    async def _twice() -> None:
        while len([e for e in events.log if e[0] == "invite"]) < 2:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_twice(), 5)
    await listener.stop()


async def test_reconnects_after_the_connection_drops(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks(), reconnect_delay=0.1)
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)

    sip_server.registered.clear()
    sip_server.disconnect_clients()
    await asyncio.wait_for(events.disconnected.wait(), 5)
    assert not listener.registered
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    await eventually(lambda: listener.registered)
    assert listener.reconnect_attempts == 0
    assert len(sip_server.requests("REGISTER")) == 4
    await listener.stop()


async def test_keeps_reregistering_after_a_reconnect(sip_server: FakeSipServer) -> None:
    """One outage must not end the periodic re-REGISTER for good."""
    events = Events()
    listener = make_listener(
        sip_server, events.callbacks(), reconnect_delay=0.1, keepalive_interval=0.2
    )
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)

    sip_server.registered.clear()
    sip_server.disconnect_clients()
    await asyncio.wait_for(events.disconnected.wait(), 5)
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    await eventually(lambda: listener.registered)
    after_reconnect = len(sip_server.requests("REGISTER"))

    async def _count(count: int) -> None:
        while len(sip_server.requests("REGISTER")) < count:
            await asyncio.sleep(0.02)

    # Two more registrations (2 messages each) on the new connection.
    await asyncio.wait_for(_count(after_reconnect + 4), 10)
    assert listener.registered
    await listener.stop()


async def test_reconnects_when_the_server_refuses_the_registration(
    sip_server: FakeSipServer,
) -> None:
    events = Events()
    sip_server.reject = True
    listener = make_listener(sip_server, events.callbacks(), reconnect_delay=0.1)
    await listener.start()

    async def _tried(times: int) -> None:
        while len(sip_server.requests("REGISTER")) < 2 * times:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_tried(3), 10)
    assert not listener.registered
    assert not events.log
    sip_server.reject = False
    await asyncio.wait_for(events.registered.wait(), 10)
    await listener.stop()


async def test_reregisters_on_the_keepalive_interval(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks(), keepalive_interval=0.2)
    await listener.start()
    await asyncio.wait_for(events.registered.wait(), 10)

    async def _count(count: int) -> None:
        while len(sip_server.requests("REGISTER")) < count:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_count(6), 10)  # 2 per registration
    assert all(
        sip_server.verify_digest(m, "REGISTER", f"sip:{SIP_DOMAIN}")
        for m in sip_server.requests("REGISTER")
        if m.header("proxy-authorization")
    )
    await listener.stop()


async def test_failing_callback_does_not_take_the_listener_down(
    sip_server: FakeSipServer,
) -> None:
    async def boom(call: IncomingCall) -> None:
        raise RuntimeError("hub bug")

    cert_pem, key_pem = make_certificate()
    listener = track(
        SipListener(
            account=SipAccount(sip_uri=SIP_URI, sip_password=SIP_PASSWORD),
            cert_pem=cert_pem,
            key_pem=key_pem,
            callbacks=SipListenerCallbacks(on_invite=boom),
            server="127.0.0.1",
            port=sip_server.port,
            extra_ca_pem=sip_server.ca_pem,
        )
    )
    await listener.start()
    await asyncio.wait_for(sip_server.registered.wait(), 10)
    sip_server.push(sip_server.invite("call-boom"))

    async def _ringing() -> None:
        while len(sip_server.responses(180)) < 1:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_ringing(), 5)
    assert listener.registered
    sip_server.push(sip_server.cancel("call-boom"))
    await asyncio.sleep(0.1)
    assert listener.registered
    await listener.stop()


async def test_stop_before_start_is_harmless(sip_server: FakeSipServer) -> None:
    events = Events()
    listener = make_listener(sip_server, events.callbacks())
    await listener.stop()
    assert not listener.registered
