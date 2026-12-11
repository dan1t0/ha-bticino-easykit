"""SIP helpers: parsing, framing, digest authentication and SDP."""

from __future__ import annotations

import pytest

from custom_components.bticino_easykit.protocol.sip import (
    SipStreamFramer,
    build_authorization,
    build_request,
    build_response,
    compute_digest_response,
    connection_address,
    parse_digest_challenge,
    parse_sdp,
    parse_sip_message,
)

REGISTER = (
    b"REGISTER sip:gateway.bs.iotleg.com SIP/2.0\r\n"
    b"Via: SIP/2.0/TLS 10.0.0.2:40000;branch=z9hG4bK.abc;rport\r\n"
    b"From: <sip:user@gateway.bs.iotleg.com>;tag=fromtag\r\n"
    b"To: <sip:user@gateway.bs.iotleg.com>\r\n"
    b"Call-ID: callid1\r\n"
    b"CSeq: 1 REGISTER\r\n"
    b"Contact: <sip:user@10.0.0.2:40000;transport=tls>;expires=600\r\n"
    b"Max-Forwards: 70\r\n"
    b"Content-Length: 0\r\n\r\n"
)
CHALLENGE = (
    'Digest realm="gateway.bs.iotleg.com", nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", '
    'opaque="5ccc069c403ebaf9f0171e9517f40e41", algorithm=MD5, qop="auth"'
)


def test_parse_request() -> None:
    message = parse_sip_message(REGISTER)
    assert message is not None
    assert message.is_request
    assert message.method == "REGISTER"
    assert message.uri == "sip:gateway.bs.iotleg.com"
    assert message.call_id == "callid1"
    assert message.cseq_method == "REGISTER"
    assert message.header("max-forwards") == "70"
    assert message.to_tag() is None


def test_parse_response_with_compact_headers_and_two_via() -> None:
    raw = (
        b"SIP/2.0 200 OK\r\n"
        b"v: SIP/2.0/TLS a.example:1;branch=z9hG4bK.1\r\n"
        b"Via: SIP/2.0/TLS b.example:2;branch=z9hG4bK.1;received=10.0.0.2\r\n"
        b"f: <sip:user@gateway.bs.iotleg.com>;tag=fromtag\r\n"
        b"t: <sip:user@gateway.bs.iotleg.com>;tag=totag\r\n"
        b"i: callid1\r\nk: replaces\r\n2: REGISTER\r\n"
        b"m: <sip:user@10.0.0.2:40000;transport=tls>\r\n"
        b"l: 0\r\n\r\n"
    )
    message = parse_sip_message(raw)
    assert message is not None
    assert message.is_response
    assert message.status == 200
    assert message.reason == "OK"
    assert message.headers_all("via") == [
        "SIP/2.0/TLS a.example:1;branch=z9hG4bK.1",
        "SIP/2.0/TLS b.example:2;branch=z9hG4bK.1;received=10.0.0.2",
    ]
    assert message.to_tag() == "totag"
    assert message.contact_uri() == "sip:user@10.0.0.2:40000;transport=tls"
    assert message.call_id == "callid1"
    assert message.cseq == "2 REGISTER"  # the compact form is the bare number
    assert message.cseq_method == "REGISTER"
    assert message.header("supported") == "replaces"
    assert message.header("content-length") == "0"


def test_parse_body_follows_content_length() -> None:
    body = b"v=0\r\nm=video 4000 RTP/SAVP 96\r\n"
    raw = (
        b"INVITE sip:diy@gateway.bs.iotleg.com SIP/2.0\r\n"
        b"Via: SIP/2.0/TLS a.example:1;branch=z9hG4bK.1\r\n"
        b"From: <sip:a@b>;tag=1\r\nTo: <sip:c@d>\r\nCall-ID: x\r\nCSeq: 1 INVITE\r\n"
        + f"Content-Type: application/sdp\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
        + b"NOT SIP"
    )
    message = parse_sip_message(raw)
    assert message is not None
    assert message.body == body


def test_parse_rejects_garbage() -> None:
    assert parse_sip_message(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n") is None
    assert parse_sip_message(b"\r\n\r\n") is None
    assert parse_sip_message(b"") is None


def test_framer_reassembles_a_fragmented_message() -> None:
    framer = SipStreamFramer()
    messages = []
    for index in range(len(REGISTER)):
        messages += framer.feed(REGISTER[index : index + 1])
    assert messages == [REGISTER]


def test_framer_splits_several_messages_and_keepalives() -> None:
    framer = SipStreamFramer()
    challenge = (
        b"SIP/2.0 407 Proxy Authentication Required\r\n"
        b"Via: SIP/2.0/TLS 10.0.0.2:40000;branch=z9hG4bK.abc;rport\r\n"
        b"From: <sip:user@gateway.bs.iotleg.com>;tag=fromtag\r\n"
        b"To: <sip:user@gateway.bs.iotleg.com>;tag=servertag\r\n"
        b"Call-ID: callid1\r\nCSeq: 1 REGISTER\r\n"
        + f"Proxy-Authenticate: {CHALLENGE}\r\n".encode()
        + b"Content-Length: 0\r\n\r\n"
    )
    ok = challenge.replace(b"407 Proxy Authentication Required", b"200 OK")
    ok = ok.replace(b";tag=servertag", b";tag=other").replace(
        b"Proxy-Authenticate: " + CHALLENGE.encode() + b"\r\n", b""
    )
    messages = framer.feed(b"\r\n\r\n" + challenge[:30])
    assert messages == []
    messages += framer.feed(challenge[30:] + ok + b"\r\n")
    assert len(messages) == 2
    first = parse_sip_message(messages[0])
    second = parse_sip_message(messages[1])
    assert first is not None and first.status == 407
    assert second is not None and second.status == 200
    assert first.header("proxy-authenticate") == CHALLENGE


def test_framer_drops_a_stream_that_is_not_sip() -> None:
    framer = SipStreamFramer()
    assert framer.feed(b"x" * 70000) == []
    assert framer.feed(REGISTER) == [REGISTER]


def test_build_request_adds_content_length_and_strips_line_breaks() -> None:
    raw = build_request(
        "MESSAGE",
        "sip:diy@gateway.bs.iotleg.com",
        [("From", "<sip:a@b>\r\nX-Injected: yes"), ("X-Test", "1")],
        b"{}",
    )
    assert raw == (
        b"MESSAGE sip:diy@gateway.bs.iotleg.com SIP/2.0\r\n"
        b"From: <sip:a@b>X-Injected: yes\r\n"
        b"X-Test: 1\r\n"
        b"Content-Length: 2\r\n\r\n{}"
    )


def test_build_response_echoes_the_dialog_and_adds_a_to_tag() -> None:
    request = parse_sip_message(REGISTER)
    assert request is not None
    raw = build_response(180, "Ringing", request, to_tag="localtag")
    message = parse_sip_message(raw)
    assert message is not None
    assert message.status == 180
    assert message.reason == "Ringing"
    assert (
        message.header("via") == "SIP/2.0/TLS 10.0.0.2:40000;branch=z9hG4bK.abc;rport"
    )
    assert message.header("from") == "<sip:user@gateway.bs.iotleg.com>;tag=fromtag"
    assert message.header("to") == "<sip:user@gateway.bs.iotleg.com>;tag=localtag"
    assert message.call_id == "callid1"
    assert message.cseq == "1 REGISTER"
    assert message.header("content-length") == "0"
    assert message.header("user-agent")


@pytest.mark.parametrize(
    ("algorithm", "expected"),
    [
        # RFC 7616, sections 3.9.1 and 3.9.2 (the username has to be "Mufasa").
        ("MD5", "6629fae49393a05397450978507c4ef1"),
        ("SHA-256", "5abdd07184ba512a22c53f41470e5eea7dcaa3a93a59b630c13dfe0a5dc6e38b"),
    ],
)
def test_digest_matches_the_rfc_7616_examples(algorithm: str, expected: str) -> None:
    assert (
        compute_digest_response(
            username="Mufasa",
            realm="testrealm@host.com",
            password="Circle Of Life",
            method="GET",
            uri="/dir/index.html",
            nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093",
            nonce_count="00000001",
            cnonce="0a4f113b",
            qop="auth",
            algorithm=algorithm,
        )
        == expected
    )


def test_digest_without_qop() -> None:
    response = compute_digest_response(
        username="u",
        realm="r",
        password="p",
        method="REGISTER",
        uri="sip:r",
        nonce="n",
        nonce_count="",
        cnonce="",
        qop=None,
    )
    # response = MD5(HA1:nonce:HA2) with HA1 = MD5(u:r:p), HA2 = MD5(REGISTER:sip:r)
    import hashlib

    ha1 = hashlib.md5(b"u:r:p", usedforsecurity=False).hexdigest()
    ha2 = hashlib.md5(b"REGISTER:sip:r", usedforsecurity=False).hexdigest()
    assert (
        response
        == hashlib.md5(f"{ha1}:n:{ha2}".encode(), usedforsecurity=False).hexdigest()
    )


def test_parse_digest_challenge() -> None:
    challenge = parse_digest_challenge(CHALLENGE)
    assert challenge["realm"] == "gateway.bs.iotleg.com"
    assert challenge["nonce"] == "dcd98b7102dd2f0e8b11d0f600bfb0c093"
    assert challenge["qop"] == "auth"
    assert challenge["algorithm"] == "MD5"
    assert parse_digest_challenge("Basic realm=x") == {}
    assert parse_digest_challenge("") == {}


def test_build_authorization_uses_the_challenge_realm() -> None:
    header, value = build_authorization(
        "Proxy-Authorization",
        parse_digest_challenge(CHALLENGE),
        username="user",
        password="secret",
        method="REGISTER",
        uri="sip:gateway.bs.iotleg.com",
        cnonce="cnonce00",
    )
    assert header == "Proxy-Authorization"
    assert value.startswith('Digest realm="gateway.bs.iotleg.com"')
    assert 'username="user"' in value
    assert 'uri="sip:gateway.bs.iotleg.com"' in value
    assert "nc=00000001" in value
    assert "qop=auth" in value
    assert 'opaque="5ccc069c403ebaf9f0171e9517f40e41"' in value
    assert "secret" not in value
    assert (
        f'response="{compute_digest_response(username="user", realm="gateway.bs.iotleg.com", password="secret", method="REGISTER", uri="sip:gateway.bs.iotleg.com", nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", nonce_count="00000001", cnonce="cnonce00", qop="auth")}"'
        in value
    )


def test_build_authorization_increments_the_nonce_count() -> None:
    challenge = parse_digest_challenge(CHALLENGE)
    _, first = build_authorization(
        "Proxy-Authorization",
        challenge,
        username="u",
        password="p",
        method="INVITE",
        uri="sip:diy@x",
        nonce_count=2,
        cnonce="c",
    )
    assert "nc=00000002" in first


def test_build_authorization_without_challenge_raises() -> None:
    with pytest.raises(ValueError, match="realm or nonce"):
        build_authorization(
            "Proxy-Authorization",
            {},
            username="u",
            password="p",
            method="INVITE",
            uri="sip:x",
        )


SDP_ANSWER = (
    "v=0\r\n"
    "o=- 558 1 IN IP4 51.105.204.121\r\n"
    "s=Talk\r\n"
    "c=IN IP4 51.105.204.121\r\n"
    "t=0 0\r\n"
    "m=audio 40000 RTP/SAVP 98\r\n"
    "a=rtpmap:98 speex/8000\r\n"
    "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:PE6tMhss+2m3PAiu/EvzgXQCrFOtRxRP3fzTQGx4\r\n"
    "m=video 40002 RTP/SAVP 96\r\n"
    "a=rtpmap:96 H264/90000\r\n"
    "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:PE6tMhss+2m3PAiu/EvzgXQCrFOtRxRP3fzTQGx4|2^20|1:4\r\n"
    "a=recvonly\r\n"
)


def test_parse_sdp_answer() -> None:
    sdp = parse_sdp(SDP_ANSWER)
    video = sdp.video
    assert video is not None
    assert video.port == 40002
    assert video.formats == ["96"]
    assert video.rtpmap("96") == "H264/90000"
    assert video.has_attribute("recvonly")
    assert not video.has_attribute("sendonly")
    crypto = video.crypto()
    assert len(crypto) == 1
    assert crypto[0]["suite"] == "AES_CM_128_HMAC_SHA1_80"
    assert crypto[0]["tag"] == "1"
    # Lifetime and MKI after the key are dropped, as the library does.
    assert crypto[0]["key"] == "PE6tMhss+2m3PAiu/EvzgXQCrFOtRxRP3fzTQGx4"
    audio = sdp.media[0]
    assert audio.kind == "audio"
    assert audio.crypto()[0]["key"] == "PE6tMhss+2m3PAiu/EvzgXQCrFOtRxRP3fzTQGx4"
    assert connection_address(sdp.connection) == "51.105.204.121"


def test_parse_sdp_offer_with_custom_attributes() -> None:
    sdp = parse_sdp(
        "v=0\r\no=u 558 1 IN IP4 10.0.0.2\r\ns=Talk\r\nc=IN IP4 10.0.0.2\r\nt=0 0\r\n"
        "a=DEVADDR:9999\r\nm=video 40000 RTP/SAVP 96\r\nc=IN IP4 10.0.0.3\r\n"
        "a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:AAAA\r\na=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:BBBB\r\n"
    )
    assert sdp.attribute("DEVADDR") == "9999"
    video = sdp.video
    assert video is not None
    assert connection_address(video.connection) == "10.0.0.3"
    assert [c["suite"] for c in video.crypto()] == [
        "AES_CM_128_HMAC_SHA1_32",
        "AES_CM_128_HMAC_SHA1_80",
    ]


def test_parse_sdp_accepts_lf_only_lines_and_empty_input() -> None:
    sdp = parse_sdp("v=0\nm=video 1 RTP/SAVP 96\n")
    assert sdp.video is not None and sdp.video.port == 1
    assert parse_sdp("").media == []
