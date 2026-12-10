"""TLS for the SIP server.

The SIP server ``vdesip.bs.iotleg.com:5228`` presents a certificate issued by a
private Legrand root ("Legrand Non-Public - PROD") that is not in any public trust
store. The original library therefore switched TLS verification off everywhere.
Here the Legrand root is pinned instead, so the connection is still verified:
chain, validity period and host name.

If Legrand rotates that root, connecting fails with a certificate error instead of
silently trusting whoever is on the other side. A new release with the new root is
then needed, or the user can add the new root as an extra trusted CA in the options
of the integration.
"""

from __future__ import annotations

import logging
import os
import ssl
import tempfile
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

SIP_SERVER_NAME = "vdesip.bs.iotleg.com"

# Legrand Non-Public - PROD, self-signed, valid 2026-06-26 .. 2036-06-23.
# SHA-256 fingerprint B3:D4:78:FA:A1:5C:1E:98:A7:D1:1A:4F:83:56:1C:13:97:BD:8A:
# 4E:14:35:8B:DB:62:93:46:B7:F1:6D:38:E8
LEGRAND_ROOT_CA = """-----BEGIN CERTIFICATE-----
MIIByjCCAXCgAwIBAgIUemcF7AAG4KyxtSvMBwTb9O/pm80wCgYIKoZIzj0EAwIw
QzELMAkGA1UEBhMCRlIxEDAOBgNVBAoMB0xlZ3JhbmQxIjAgBgNVBAMMGUxlZ3Jh
bmQgTm9uLVB1YmxpYyAtIFBST0QwHhcNMjYwNjI2MDgzNTM0WhcNMzYwNjIzMDgz
NTM0WjBDMQswCQYDVQQGEwJGUjEQMA4GA1UECgwHTGVncmFuZDEiMCAGA1UEAwwZ
TGVncmFuZCBOb24tUHVibGljIC0gUFJPRDBZMBMGByqGSM49AgEGCCqGSM49AwEH
A0IABAS5Sdu5k0PbQPrigqBRcG4RDfJXjAPKwA37oir+ADe331fBGjOqBdX4oLpN
3NZdRacwx0UGybPu7ucqOnX+UkijQjBAMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0P
AQH/BAQDAgEGMB0GA1UdDgQWBBQ7+nkUrHfK6QiAzTRLd21K4PaYVTAKBggqhkjO
PQQDAgNIADBFAiBZVei3EsuR7gVhUDHxhg/t4NSAM2xVjCWQveeBUt/uvwIhAPWp
M5QzJyDROtUJA2CZTgoJpSwhVXh7ayVnb8ih5AH/
-----END CERTIFICATE-----
"""


def is_valid_certificate_pem(pem: str) -> bool:
    """Return whether the text contains at least one PEM certificate."""
    return (
        "-----BEGIN CERTIFICATE-----" in pem
        and "-----END CERTIFICATE-----" in pem
    )


def create_sip_ssl_context(
    cert_pem: str,
    key_pem: str,
    *,
    extra_ca_pem: str | None = None,
) -> ssl.SSLContext:
    """Create a verified client TLS context for the SIP server.

    ``cert_pem`` and ``key_pem`` are the client certificate and private key
    provisioned for this Home Assistant on the plant (mutual TLS).
    ``extra_ca_pem`` optionally adds certificates to the trusted roots; it never
    turns verification off.
    """
    ca_data = LEGRAND_ROOT_CA
    if extra_ca_pem:
        if not is_valid_certificate_pem(extra_ca_pem):
            raise ValueError("The extra CA certificate is not a valid PEM certificate")
        ca_data += "\n" + extra_ca_pem.strip() + "\n"

    # Blocking: this writes the client certificate to a private temporary folder,
    # because Python can only load a client certificate from files.
    context = ssl.create_default_context(cadata=ca_data)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2

    with tempfile.TemporaryDirectory(prefix="bticino-easykit-") as tmp:
        tmp_path = Path(tmp)
        cert_file = tmp_path / "client.pem"
        key_file = tmp_path / "client.key"
        cert_file.write_text(cert_pem.strip() + "\n", encoding="utf-8")
        key_file.write_text(key_pem.strip() + "\n", encoding="utf-8")
        os.chmod(key_file, 0o600)
        context.load_cert_chain(cert_file, key_file)

    return context
