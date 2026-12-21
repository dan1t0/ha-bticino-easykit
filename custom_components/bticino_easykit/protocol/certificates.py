"""Client certificate provisioning (SIP over TLS uses mutual TLS).

Ported from ``bticino-door-entry`` v2.1.0 (``lib/certs/BticinoCertificates.js``),
MIT, Copyright (c) 2025 Simone Di Maio.

The CSR is encoded by hand instead of with a general-purpose builder, to produce
the same bytes as the library: every subject attribute is a ``PrintableString`` in
its own RDN, including the e-mail address, which is not what generic encoders do.
The BTicino certificate service receives exactly what it receives from the app.
"""

from __future__ import annotations

import base64
from datetime import datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .const import CERTIFICATE_TEMPLATE

_OID_SUBJECT = {
    "CN": "2.5.4.3",
    "OU": "2.5.4.11",
    "O": "2.5.4.10",
    "L": "2.5.4.7",
    "ST": "2.5.4.8",
    "C": "2.5.4.6",
    "emailAddress": "1.2.840.113549.1.9.1",
}
_OID_EXTENSION_REQUEST = "1.2.840.113549.1.9.14"
_OID_SUBJECT_ALT_NAME = "2.5.29.17"
_OID_ECDSA_WITH_SHA256 = "1.2.840.10045.4.3.2"

EMAIL_OID = NameOID.EMAIL_ADDRESS
COMMON_NAME_OID = NameOID.COMMON_NAME


# --- Minimal DER encoding ----------------------------------------------------


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _der_length(length=len(content)) + content


def _sequence(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


def _set(*items: bytes) -> bytes:
    return _tlv(0x31, b"".join(items))


def _oid(dotted: str) -> bytes:
    parts = [int(part) for part in dotted.split(".")]
    body = bytearray([parts[0] * 40 + parts[1]])
    for arc_value in parts[2:]:
        chunk = bytearray([arc_value & 0x7F])
        remaining = arc_value >> 7
        while remaining:
            chunk.insert(0, 0x80 | (remaining & 0x7F))
            remaining >>= 7
        body += chunk
    return _tlv(0x06, bytes(body))


def _printable_string(text: str) -> bytes:
    return _tlv(0x13, text.encode("utf-8"))


def _integer(value: int) -> bytes:
    return _tlv(0x02, value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big"))


# --- Public API --------------------------------------------------------------


def generate_private_key_pem() -> str:
    """Generate an EC P-256 private key, PKCS#8 PEM, like the mobile app."""
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def load_private_key(private_key_pem: str) -> ec.EllipticCurvePrivateKey:
    """Load the private key of the client certificate."""
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("The private key is not an elliptic curve key")
    return key


def build_csr_der(
    private_key_pem: str,
    *,
    device_id: str,
    owner_email: str,
    sip_uri: str,
) -> bytes:
    """Build the certificate signing request, DER encoded.

    ``device_id`` is the SIP client id (subject CN), ``owner_email`` the e-mail
    of the plant owner and ``sip_uri`` the ``sip:`` URI that goes in the
    Subject Alternative Name.
    """
    key = load_private_key(private_key_pem)

    subject = _sequence(
        *(
            _set(_sequence(_oid(_OID_SUBJECT[name]), _printable_string(value)))
            for name, value in (
                ("CN", device_id),
                ("OU", "DIY"),
                ("O", "LEGRAND"),
                ("L", "Paris"),
                ("ST", "France"),
                ("C", "FR"),
                ("emailAddress", owner_email),
            )
        )
    )
    public_key_info = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    # GeneralNames ::= SEQUENCE OF GeneralName; [6] is uniformResourceIdentifier.
    general_names = _sequence(_tlv(0x86, sip_uri.encode("ascii")))
    extension = _sequence(_oid(_OID_SUBJECT_ALT_NAME), _tlv(0x04, general_names))
    # attributes [0] IMPLICIT SET OF Attribute
    attributes = _tlv(
        0xA0,
        _sequence(_oid(_OID_EXTENSION_REQUEST), _set(_sequence(extension))),
    )
    info = _sequence(_integer(0), subject, public_key_info, attributes)
    signature = key.sign(info, ec.ECDSA(hashes.SHA256()))
    return _sequence(
        info, _sequence(_oid(_OID_ECDSA_WITH_SHA256)), _tlv(0x03, b"\x00" + signature)
    )


def generate_key_and_csr(
    *,
    device_id: str,
    owner_email: str,
    sip_uri: str,
) -> tuple[str, bytes]:
    """Generate a private key and its CSR in one go.

    Both steps are CPU-bound crypto, so callers on an event loop should run
    this in an executor. Returns the PKCS#8 PEM key and the DER CSR.
    """
    key_pem = generate_private_key_pem()
    csr = build_csr_der(
        key_pem,
        device_id=device_id,
        owner_email=owner_email,
        sip_uri=sip_uri,
    )
    return key_pem, csr


def csr_to_base64(csr_der: bytes) -> str:
    """Return the CSR as the base64 string the API expects (no line breaks)."""
    return base64.b64encode(csr_der).decode("ascii")


def build_provision_payload(
    csr_der: bytes,
    *,
    plant_id: str,
    plant_name: str | None,
    owner_id: str,
    owner_email: str | None,
    plant_type: str | None,
    country: str | None,
) -> dict[str, object]:
    """Build the body of the certificate provisioning request."""
    plant: dict[str, object] = {
        "_gatewayDbIdx": -1,
        "country": country or "it",
        "dbIdx": -1,
        "id": plant_id,
        "name": plant_name,
        "ownerEmail": owner_email,
        "ownerId": owner_id,
        "type": plant_type,
    }
    return {
        "csr": csr_to_base64(csr_der),
        "sender": {
            "addressType": "addressLocation",
            "plant": {key: value for key, value in plant.items() if value is not None},
            "system": "information",
        },
        "template": CERTIFICATE_TEMPLATE,
    }


def certificate_pem(cert_base64: str) -> str:
    """Return a PEM certificate from the base64 DER returned by the API.

    Base64 with or without line breaks is accepted, and so is a PEM that only
    needs its line breaks normalized.
    """
    text = cert_base64.strip()
    if "-----BEGIN CERTIFICATE-----" in text:
        return (
            "\n".join(line.strip() for line in text.splitlines() if line.strip()) + "\n"
        )
    cleaned = "".join(text.split())
    lines = [cleaned[index : index + 64] for index in range(0, len(cleaned), 64)]
    return (
        "-----BEGIN CERTIFICATE-----\n"
        + "\n".join(lines)
        + "\n-----END CERTIFICATE-----\n"
    )


def certificate_expiry(cert_pem: str) -> datetime:
    """Return the UTC end of validity of a PEM certificate."""
    return x509.load_pem_x509_certificate(cert_pem.encode()).not_valid_after_utc


def certificate_matches_key(cert_pem: str, private_key_pem: str) -> bool:
    """Return whether the certificate belongs to the private key."""
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    return cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) == load_private_key(private_key_pem).public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def certificate_subject_common_name(cert_pem: str) -> str | None:
    """Return the subject CN of a PEM certificate (the SIP client id)."""
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    attributes = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return attributes[0].value if attributes else None
