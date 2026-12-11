"""Door opening: SIP MESSAGE with the lock.setStatus JSON-RPC body."""

from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.bticino_easykit.protocol import SipAccount, SipControls
from custom_components.bticino_easykit.protocol.exceptions import (
    BticinoConnectionError,
    BticinoSipError,
    BticinoTimeoutError,
)
from custom_components.bticino_easykit.protocol.sip import build_response
from tests.conftest import (
    LOCK_DOOR_ID,
    SIP_DOMAIN,
    SIP_PASSWORD,
    SIP_URI,
    FakeSipServer,
    make_certificate,
    track,
)

CHALLENGE = (
    f'Digest realm="{SIP_DOMAIN}", nonce="nonce-0001", algorithm=MD5, qop="auth"'
)


def make_controls(server: FakeSipServer) -> SipControls:
    cert_pem, key_pem = make_certificate()
    return track(
        SipControls(
            account=SipAccount(sip_uri=SIP_URI, sip_password=SIP_PASSWORD),
            cert_pem=cert_pem,
            key_pem=key_pem,
            server="127.0.0.1",
            port=server.port,
            extra_ca_pem=server.ca_pem,
        )
    )


def answering(server: FakeSipServer, *, status: int = 200):
    """Make the server challenge, then answer with ``status``."""

    async def handle(message, writer) -> None:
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
            writer.write(build_response(status, "Done", message, to_tag="relay"))

    server.on_request = handle


async def test_open_lock_sends_the_json_rpc_command(sip_server: FakeSipServer) -> None:
    answering(sip_server)
    await make_controls(sip_server).open_lock(LOCK_DOOR_ID)

    messages = sip_server.requests("MESSAGE")
    assert len(messages) == 2
    plain, authenticated = messages
    assert plain.header("proxy-authorization") is None
    assert authenticated.header("proxy-authorization")
    assert sip_server.verify_digest(authenticated, "MESSAGE", f"sip:diy@{SIP_DOMAIN}")
    assert authenticated.call_id == plain.call_id
    assert authenticated.cseq == "21 MESSAGE"
    assert plain.cseq == "20 MESSAGE"
    assert authenticated.uri == f"sip:diy@{SIP_DOMAIN}"
    assert authenticated.header("route") == "<sip:127.0.0.1;transport=tls;lr>"
    assert authenticated.header("content-type") == "text/plain"
    assert SIP_PASSWORD not in str(authenticated.headers)

    body = json.loads(authenticated.body)
    assert body["jsonrpc"] == "2.0"
    assert body["method"] == "lock.setStatus"
    assert body["params"] == [
        {
            "receiver": {"plant": {"coal": {"id": LOCK_DOOR_ID}, "id": None}},
            "status": "open",
        }
    ]
    assert isinstance(body["id"], str) and body["id"].isdigit()
    assert plain.body == authenticated.body
    # The connection is closed afterwards.
    await asyncio.sleep(0.1)
    assert sip_server.writers == []


async def test_rejected_command_is_an_error(sip_server: FakeSipServer) -> None:
    answering(sip_server, status=486)
    with pytest.raises(BticinoSipError) as info:
        await make_controls(sip_server).open_lock(LOCK_DOOR_ID)
    assert info.value.status == 486
    await asyncio.sleep(0.1)
    assert sip_server.writers == []


async def test_no_answer_is_a_timeout(sip_server: FakeSipServer) -> None:
    async def silence(message, writer) -> None:
        pass

    sip_server.on_request = silence
    with pytest.raises(BticinoTimeoutError):
        await make_controls(sip_server).open_lock(LOCK_DOOR_ID, timeout=0.3)


async def test_untrusted_server_is_refused(sip_server: FakeSipServer) -> None:
    cert_pem, key_pem = make_certificate()
    controls = SipControls(
        account=SipAccount(sip_uri=SIP_URI, sip_password=SIP_PASSWORD),
        cert_pem=cert_pem,
        key_pem=key_pem,
        server="127.0.0.1",
        port=sip_server.port,
    )
    with pytest.raises(BticinoConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
        await controls.open_lock(LOCK_DOOR_ID)
    assert not sip_server.requests("MESSAGE")


@pytest.mark.parametrize("lock_id", ["../x", "a b", "", "x" * 65, "a\nb"])
async def test_lock_id_is_validated_before_anything_is_sent(
    sip_server: FakeSipServer, lock_id: str
) -> None:
    with pytest.raises(BticinoSipError, match="Invalid lock id"):
        await make_controls(sip_server).open_lock(lock_id)
    assert not sip_server.received


async def test_commands_run_one_at_a_time(sip_server: FakeSipServer) -> None:
    order: list[str] = []

    async def handle(message, writer) -> None:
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
        order.append("start")
        await asyncio.sleep(0.1)
        order.append("end")
        writer.write(build_response(200, "OK", message, to_tag="relay"))

    sip_server.on_request = handle
    controls = make_controls(sip_server)
    await asyncio.gather(controls.open_lock("lock-a"), controls.open_lock("lock-b"))
    assert order == ["start", "end", "start", "end"]
