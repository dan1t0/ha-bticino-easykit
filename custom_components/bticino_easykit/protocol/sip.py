"""SIP helpers: the subset of RFC 3261 the BTicino service needs.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/sip/BticinoSipListener.js``,
``lib/sip/BticinoSipClient.js`` and ``lib/video/BticinoVideoStreamer.js``), MIT,
Copyright (c) 2025 Simone Di Maio.

Two things are done differently from the library, both to be correct rather than to
change the protocol: messages are reassembled by ``Content-Length`` (the library
parsed every TCP chunk as a whole message), and response headers are kept as lists
so that several ``Via`` lines survive.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import re
import secrets

from .const import SIP_USER_AGENT

MAX_SIP_MESSAGE_BYTES = 64 * 1024

_REQUEST_LINE_RE = re.compile(r"^([A-Z]+)\s+(\S+)\s+SIP/2\.0$")
_STATUS_LINE_RE = re.compile(r"^SIP/2\.0\s+(\d{3})\s*(.*)$")
_CONTENT_LENGTH_RE = re.compile(
    rb"(?im)^(?:content-length|l)[ \t]*:[ \t]*(\d+)[ \t]*\r?$"
)
_DIGEST_PARAM_RE = re.compile(
    r'([a-zA-Z][a-zA-Z0-9_-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))'
)
# RFC 3261: the compact form of CSeq is the sequence number itself (1 to 9).
_COMPACT_CSEQ = frozenset("123456789")

_TAG_RE = re.compile(r"tag=([^\s;>]+)")
_URI_PARAM_RE = re.compile(r"<([^>]+)>")

_COMPACT_HEADERS = {
    "a": "accept-contact",
    "b": "referred-by",
    "c": "content-type",
    "d": "request-disposition",
    "e": "content-encoding",
    "f": "from",
    "i": "call-id",
    "j": "reject-contact",
    "k": "supported",
    "l": "content-length",
    "m": "contact",
    "n": "identity-info",
    "o": "event",
    "r": "refer-to",
    "s": "subject",
    "t": "to",
    "u": "allow-events",
    "v": "via",
    "x": "session-expires",
    "y": "identity",
}


@dataclass(slots=True)
class SipMessage:
    """A parsed SIP request or response."""

    headers: dict[str, list[str]] = field(default_factory=dict)
    body: bytes = b""
    method: str | None = None
    uri: str | None = None
    status: int | None = None
    reason: str | None = None

    @property
    def is_request(self) -> bool:
        """Return whether this is a request."""
        return self.method is not None

    @property
    def is_response(self) -> bool:
        """Return whether this is a response."""
        return self.status is not None

    def header(self, name: str) -> str | None:
        """Return the first value of a header, or None."""
        values = self.headers.get(name.lower())
        return values[0] if values else None

    def headers_all(self, name: str) -> list[str]:
        """Return every value of a header."""
        return list(self.headers.get(name.lower(), ()))

    @property
    def call_id(self) -> str | None:
        """Return the Call-ID of the message."""
        return self.header("call-id")

    @property
    def cseq(self) -> str | None:
        """Return the CSeq header of the message."""
        return self.header("cseq")

    @property
    def cseq_method(self) -> str | None:
        """Return the method named in the CSeq header."""
        cseq = self.cseq
        if not cseq:
            return None
        parts = cseq.split()
        return parts[1].upper() if len(parts) == 2 else None

    def to_tag(self) -> str | None:
        """Return the tag of the To header, if any."""
        to = self.header("to")
        if not to:
            return None
        match = _TAG_RE.search(to)
        return match[1] if match else None

    def contact_uri(self) -> str | None:
        """Return the URI of the first Contact header."""
        contact = self.header("contact")
        if not contact:
            return None
        match = _URI_PARAM_RE.search(contact)
        return match[1] if match else contact.split(";")[0].strip()


def random_tag() -> str:
    """Return a random SIP tag."""
    return secrets.token_hex(8)


def random_call_id() -> str:
    """Return a random Call-ID."""
    return secrets.token_hex(8)


def random_branch() -> str:
    """Return a random branch with the RFC 3261 magic cookie."""
    return "z9hG4bK." + secrets.token_hex(8)


def _sanitize_header(value: str) -> str:
    """Remove line breaks, so a value can never inject another header."""
    return value.replace("\r", "").replace("\n", "").strip()


def _serialize(
    first_line: str, headers: Sequence[tuple[str, str]], body: bytes
) -> bytes:
    lines = [first_line]
    has_length = False
    for name, value in headers:
        if name.lower() == "content-length":
            has_length = True
        lines.append(f"{name}: {_sanitize_header(str(value))}")
    if not has_length:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body


def build_request(
    method: str,
    uri: str,
    headers: Sequence[tuple[str, str]],
    body: bytes = b"",
) -> bytes:
    """Serialize a SIP request."""
    return _serialize(f"{method} {uri} SIP/2.0", headers, body)


def build_response(
    status: int,
    reason: str,
    request: SipMessage,
    *,
    extra_headers: Sequence[tuple[str, str]] = (),
    body: bytes = b"",
    to_tag: str | None = None,
    user_agent: str = SIP_USER_AGENT,
) -> bytes:
    """Serialize a response to a request, echoing the dialog headers."""
    headers: list[tuple[str, str]] = [
        ("Via", via) for via in request.headers_all("via")
    ]
    if (from_header := request.header("from")) is not None:
        headers.append(("From", from_header))
    if (to_header := request.header("to")) is not None:
        if to_tag and not _TAG_RE.search(to_header):
            to_header = f"{to_header};tag={to_tag}"
        headers.append(("To", to_header))
    if (call_id := request.call_id) is not None:
        headers.append(("Call-ID", call_id))
    if (cseq := request.cseq) is not None:
        headers.append(("CSeq", cseq))
    headers.extend(extra_headers)
    headers.append(("User-Agent", user_agent))
    return _serialize(f"SIP/2.0 {status} {reason}", headers, body)


def parse_sip_message(raw: bytes) -> SipMessage | None:
    """Parse one complete SIP message, or return None if it is not SIP."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("utf-8", "replace").split("\r\n")
    first = lines[0].strip()

    length_match = _CONTENT_LENGTH_RE.search(head)
    if length_match is not None:
        # Trust Content-Length: whatever follows the message is not part of it.
        body = body[: int(length_match[1])]
    message = SipMessage(body=body)
    if match := _STATUS_LINE_RE.match(first):
        message.status = int(match[1])
        message.reason = match[2].strip()
    elif match := _REQUEST_LINE_RE.match(first):
        message.method = match[1]
        message.uri = match[2]
    else:
        return None

    current_name: str | None = None
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t":
            # Obsolete header folding: a continuation of the previous value.
            if current_name is not None and message.headers[current_name]:
                message.headers[current_name][-1] += " " + line.strip()
            continue
        name, colon, value = line.partition(":")
        if not colon:
            continue
        key = name.strip().lower()
        if key in _COMPACT_CSEQ:
            # Compact form of CSeq: a single digit, the number itself.
            key, value = "cseq", f"{key} {value.strip()}"
        key = _COMPACT_HEADERS.get(key, key)
        message.headers.setdefault(key, []).append(value.strip())
        current_name = key

    return message


class SipStreamFramer:
    """Reassemble SIP messages from a byte stream (TCP segments)."""

    def __init__(self) -> None:
        """Start with an empty buffer."""
        self._buffer = bytearray()

    def reset(self) -> None:
        """Drop everything that was buffered."""
        self._buffer.clear()

    def feed(self, data: bytes) -> list[bytes]:
        """Return every complete message contained in the buffer."""
        self._buffer += data
        messages: list[bytes] = []
        while True:
            while self._buffer.startswith(b"\r\n"):
                del self._buffer[:2]
            head_end = self._buffer.find(b"\r\n\r\n")
            if head_end < 0:
                break
            match = _CONTENT_LENGTH_RE.search(self._buffer[:head_end])
            content_length = int(match[1]) if match else 0
            total = head_end + 4 + content_length
            if len(self._buffer) < total:
                break
            message = bytes(self._buffer[:total])
            del self._buffer[:total]
            messages.append(message)

        if len(self._buffer) > MAX_SIP_MESSAGE_BYTES:
            # Not SIP, or a peer that keeps sending without a message boundary.
            self._buffer.clear()
        return messages


def parse_digest_challenge(value: str) -> dict[str, str]:
    """Parse the parameters of a Digest challenge (401/407)."""
    scheme, _, rest = value.partition(" ")
    if scheme.strip().lower() != "digest":
        return {}
    params: dict[str, str] = {}
    for match in _DIGEST_PARAM_RE.finditer(rest):
        params[match[1].lower()] = match[2] if match[2] is not None else match[3]
    return params


def _hash(algorithm: str, data: str) -> str:
    name = algorithm.lower().removesuffix("-sess").replace("-", "_")
    if name not in {"md5", "sha_256", "sha_256_192", "sha_512", "sha_512_256"}:
        raise ValueError(f"Unsupported digest algorithm: {algorithm}")
    digest = hashlib.new(name.replace("_", "-"), usedforsecurity=False)
    digest.update(data.encode("utf-8"))
    return digest.hexdigest()


def compute_digest_response(
    *,
    username: str,
    realm: str,
    password: str,
    method: str,
    uri: str,
    nonce: str,
    nonce_count: str,
    cnonce: str,
    qop: str | None,
    algorithm: str = "MD5",
) -> str:
    """Compute the ``response`` value of a Digest challenge (RFC 7616)."""
    a1 = f"{username}:{realm}:{password}"
    if algorithm.lower().endswith("-sess"):
        a1 = f"{_hash(algorithm, a1)}:{nonce}:{cnonce}"
    a2 = f"{method}:{uri}"
    if qop:
        return _hash(
            algorithm,
            f"{_hash(algorithm, a1)}:{nonce}:{nonce_count}:{cnonce}:{qop}:"
            f"{_hash(algorithm, a2)}",
        )
    return _hash(algorithm, f"{_hash(algorithm, a1)}:{nonce}:{_hash(algorithm, a2)}")


def build_authorization(
    header_name: str,
    challenge: dict[str, str],
    *,
    username: str,
    password: str,
    method: str,
    uri: str,
    nonce_count: int = 1,
    cnonce: str | None = None,
) -> tuple[str, str]:
    """Build a ``Proxy-Authorization`` style header from a challenge.

    Return the header ``(name, value)``. The challenge realm is used for HA1,
    as the protocol requires; when the server sends none, the caller cannot
    authenticate and a ``ValueError`` is raised.
    """
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    if not realm or not nonce:
        raise ValueError("The authentication challenge has no realm or nonce")
    opaque = challenge.get("opaque", "")
    algorithm = challenge.get("algorithm", "MD5").strip('"')
    offered_qop = [q.strip('" ') for q in challenge.get("qop", "").split(",")]
    qop = "auth" if "auth" in offered_qop else next(iter(offered_qop), None)
    if qop not in {"auth", None, ""}:
        qop = "auth"
    nonce_count_text = f"{nonce_count:08x}"
    cnonce = cnonce or secrets.token_hex(8)

    response = compute_digest_response(
        username=username,
        realm=realm,
        password=password,
        method=method,
        uri=uri,
        nonce=nonce,
        nonce_count=nonce_count_text,
        cnonce=cnonce,
        qop=qop,
        algorithm=algorithm,
    )
    parts = [
        f'Digest realm="{realm}"',
        f'nonce="{nonce}"',
        f"algorithm={algorithm}",
        f'opaque="{opaque}"',
        f'username="{username}"',
        f'uri="{uri}"',
        f'response="{response}"',
        f'cnonce="{cnonce}"',
        f"nc={nonce_count_text}",
    ]
    if qop:
        parts.append(f"qop={qop}")
    return header_name, ", ".join(parts)


# --- SDP (RFC 8866) ----------------------------------------------------------

_CRYPTO_RE = re.compile(
    r"^(\d+)\s+(\S+)\s+inline:([A-Za-z0-9+/=]+)(.*)$", re.IGNORECASE
)


@dataclass(slots=True)
class SdpMedia:
    """One ``m=`` section of an SDP description."""

    kind: str
    port: int
    proto: str
    formats: list[str]
    connection: str | None = None
    attributes: list[tuple[str, str | None]] = field(default_factory=list)

    def attribute(self, name: str) -> str | None:
        """Return the value of the first attribute with that name."""
        for attr_name, value in self.attributes:
            if attr_name.lower() == name.lower():
                return value
        return None

    def has_attribute(self, name: str) -> bool:
        """Return whether the flag attribute is present (``a=recvonly``)."""
        return any(
            attr_name.lower() == name.lower() for attr_name, _value in self.attributes
        )

    def rtpmap(self, payload_type: str) -> str | None:
        """Return ``codec/clock`` of a payload type, from ``a=rtpmap``."""
        for attr_name, attr_value in self.attributes:
            if attr_name.lower() == "rtpmap" and attr_value:
                pt, _, rest = attr_value.partition(" ")
                if pt.strip() == payload_type:
                    return rest.strip()
        return None

    def crypto(self) -> list[dict[str, str]]:
        """Return the ``a=crypto`` lines as ``tag``/``suite``/``key`` dicts."""
        result: list[dict[str, str]] = []
        for attr_name, value in self.attributes:
            if attr_name.lower() != "crypto" or not value:
                continue
            match = _CRYPTO_RE.match(value.strip())
            if match:
                result.append(
                    {"tag": match[1], "suite": match[2].upper(), "key": match[3]}
                )
        return result


@dataclass(slots=True)
class SdpSession:
    """A parsed SDP description."""

    connection: str | None = None
    attributes: list[tuple[str, str | None]] = field(default_factory=list)
    media: list[SdpMedia] = field(default_factory=list)

    def attribute(self, name: str) -> str | None:
        """Return the value of the first session attribute with that name."""
        for attr_name, value in self.attributes:
            if attr_name.lower() == name.lower():
                return value
        return None

    @property
    def video(self) -> SdpMedia | None:
        """Return the video section, if any."""
        return next((media for media in self.media if media.kind == "video"), None)


def parse_sdp(text: str | bytes) -> SdpSession:
    """Parse an SDP description (only the fields the video call needs)."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    lines = [
        line.strip()
        for block in text.replace("\r\n", "\n").split("\n\n")
        for line in block.split("\n")
        if line.strip()
    ]

    session = SdpSession()
    current: SdpMedia | None = None
    for line in lines:
        if len(line) < 2 or line[1] != "=":
            continue
        name, value = line[0], line[2:].strip()
        if name == "c":
            if current is None:
                session.connection = value
            else:
                current.connection = value
        elif name == "m":
            parts = value.split()
            if len(parts) >= 3:
                current = SdpMedia(
                    kind=parts[0].lower(),
                    port=int(parts[1]) if parts[1].isdigit() else 0,
                    proto=parts[2],
                    formats=parts[3:],
                )
                session.media.append(current)
        elif name == "a":
            attr_name, _, attr_value = value.partition(":")
            entry = (attr_name.strip(), attr_value.strip() or None)
            if current is None:
                session.attributes.append(entry)
            else:
                current.attributes.append(entry)
    return session


def connection_address(value: str | None) -> str | None:
    """Return the IP address of an ``c=IN IP4 ...`` line."""
    if not value:
        return None
    parts = value.split()
    return parts[2] if len(parts) >= 3 and parts[1].upper() == "IP4" else None
