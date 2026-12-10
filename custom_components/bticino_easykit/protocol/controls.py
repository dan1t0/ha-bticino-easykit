"""Door opening: a SIP ``MESSAGE`` with a JSON-RPC 2.0 body.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/sip/BticinoControls.js`` and
``lib/sip/BticinoSipClient.js``), MIT, Copyright (c) 2025 Simone Di Maio.

This is the command the official app sends to open a lock. There is no way to
read back the state of the lock: the only result is that the gateway accepted
the message (``200 OK``).
"""

from __future__ import annotations

import asyncio
from email.utils import formatdate
import json
import logging
import secrets

from .connection import SipConnection
from .const import SIP_PORT, SIP_SERVER
from .exceptions import BticinoSipError
from .listener import SipAccount
from .sip import (
    build_authorization,
    build_request,
    parse_digest_challenge,
    random_branch,
    random_call_id,
    random_tag,
)

_LOGGER = logging.getLogger(__name__)

RESPONSE_TIMEOUT = 20.0
CALL_USER_AGENT = "bticino-client/1.0"


def build_lock_open_payload(lock_id: str) -> bytes:
    """Build the JSON-RPC 2.0 body of the door opening command."""
    return json.dumps(
        {
            "id": str(secrets.randbelow(100000000)),
            "jsonrpc": "2.0",
            "method": "lock.setStatus",
            "params": [
                {
                    "receiver": {"plant": {"coal": {"id": lock_id}, "id": None}},
                    "status": "open",
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _is_valid_lock_id(lock_id: str) -> bool:
    return 1 <= len(lock_id) <= 64 and all(
        character.isalnum() or character in "_-" for character in lock_id
    )


class SipControls:
    """Open a lock with an ephemeral SIP connection."""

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
        """Keep the credentials used for every command."""
        self._account = account
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._server = server
        self._port = port
        self._extra_ca_pem = extra_ca_pem
        self._lock = asyncio.Lock()

    def update_certificates(self, cert_pem: str, key_pem: str) -> None:
        """Use a new client certificate from the next command on."""
        self._cert_pem = cert_pem
        self._key_pem = key_pem

    async def open_lock(
        self, lock_id: str, *, timeout: float = RESPONSE_TIMEOUT
    ) -> None:
        """Send the open command for a lock and wait for the gateway to accept it.

        One command runs at a time, so two openings can never interleave on the
        2-wire bus.
        """
        if not _is_valid_lock_id(lock_id):
            raise BticinoSipError("Invalid lock id")
        async with self._lock:
            await self._send(lock_id, timeout)

    async def _send(self, lock_id: str, timeout: float) -> None:
        username, domain = self._account.username, self._account.domain
        uri = f"sip:diy@{domain}"
        call_id, tag, cseq = random_call_id(), random_tag(), 20
        body = build_lock_open_payload(lock_id)
        proxy_auth: str | None = None
        nonce_count = 0

        connection = SipConnection(
            cert_pem=self._cert_pem,
            key_pem=self._key_pem,
            server=self._server,
            port=self._port,
            extra_ca_pem=self._extra_ca_pem,
            user_agent=CALL_USER_AGENT,
        )
        await connection.connect()
        try:
            for _ in range(3):
                headers: list[tuple[str, str]] = [
                    (
                        "Via",
                        f"SIP/2.0/TLS {connection.local_ip}:{connection.local_port};"
                        f"branch={random_branch()};rport",
                    ),
                    ("From", f"<sip:{username}@{domain}>;tag={tag}"),
                    ("To", uri),
                    ("CSeq", f"{cseq} MESSAGE"),
                    ("Call-ID", call_id),
                    ("Max-Forwards", "70"),
                    ("Route", f"<sip:{self._server};transport=tls;lr>"),
                    ("Supported", "replaces, outbound, gruu, path"),
                    ("Date", formatdate(usegmt=True)),
                    ("Content-Type", "text/plain"),
                    ("User-Agent", CALL_USER_AGENT),
                ]
                if proxy_auth:
                    headers.append(("Proxy-Authorization", proxy_auth))
                response = await connection.request(
                    build_request("MESSAGE", uri, headers, body),
                    call_id=call_id,
                    timeout=timeout,
                )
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
                        method="MESSAGE",
                        uri=uri,
                        nonce_count=nonce_count,
                    )
                    cseq += 1
                    continue
                if response.status == 200:
                    _LOGGER.debug(
                        "Door opening command accepted for lock %s", lock_id[:4]
                    )
                    return
                raise BticinoSipError(
                    f"The gateway refused the door opening ({response.status})",
                    status=response.status,
                )
            raise BticinoSipError(
                "The gateway did not accept the login for the command"
            )
        finally:
            await connection.close()
