"""Keys, CSR and certificate helpers."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest

from custom_components.bticino_easykit.protocol.certificates import (
    build_csr_der,
    build_provision_payload,
    certificate_expiry,
    certificate_matches_key,
    certificate_pem,
    certificate_subject_common_name,
    csr_to_base64,
    generate_private_key_pem,
    load_private_key,
)
from custom_components.bticino_easykit.protocol.const import CERTIFICATE_TEMPLATE
from tests.conftest import make_certificate

FIXTURES = Path(__file__).parent.parent / "fixtures"
LIBRARY_CSR = FIXTURES / "bticino-door-entry_v2.1.0_csr.der"
LIBRARY_KEY = FIXTURES / "bticino-door-entry_v2.1.0_test_key.pem"

# The values the reference CSR was made with (all fake).
DEVICE_ID = "1234567890123456789012"
OWNER_EMAIL = "test.user+tag@example.com"
SIP_URI = (
    "sip:11111111-2222-3333-4444-555555555555_1234567890123456789012"
    "@aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.bs.iotleg.com"
)


def test_csr_is_encoded_exactly_like_the_library() -> None:
    """The Python CSR has the same bytes as the Node.js one, bar the signature.

    ECDSA signatures are randomized, so only ``CertificationRequestInfo`` and
    the signature algorithm can be compared byte for byte; both signatures are
    then checked against the same public key.
    """
    reference = LIBRARY_CSR.read_bytes()
    mine = build_csr_der(
        LIBRARY_KEY.read_text(),
        device_id=DEVICE_ID,
        owner_email=OWNER_EMAIL,
        sip_uri=SIP_URI,
    )
    # SEQUENCE { SEQUENCE(403) info, SEQUENCE(12) algorithm, BIT STRING }
    # 4 + 403 + 12 = 419 bytes before the signature.
    assert mine[4:419] == reference[4:419]
    assert len(reference) == 493
    # The signature is 70, 71 or 72 bytes long, depending on the random numbers.
    assert len(mine) in (491, 492, 493, 494)
    assert mine[419:] != reference[419:]
    public_key = load_private_key(LIBRARY_KEY.read_text()).public_key()
    for der in (mine, reference):
        _verify_csr_signature(public_key, der)


def _verify_csr_signature(public_key: Any, der: bytes) -> None:
    """Check the ECDSA signature of a DER CSR over its CertificationRequestInfo.

    The generic parser of ``cryptography`` refuses this CSR, because the e-mail
    address is a PrintableString (as the app makes them), so it is done by hand.
    """
    # SEQUENCE { info SEQUENCE(403), algorithm SEQUENCE(12), BIT STRING }
    info = der[4:407]
    assert der[407] == 0x30 and der[419] == 0x03
    bit_string = der[419:]
    assert bit_string[2] == 0x00  # no unused bits
    assert bit_string[1] == len(bit_string) - 2
    public_key.verify(bit_string[3:], info, ec.ECDSA(hashes.SHA256()))


def test_csr_structure() -> None:
    key_pem = generate_private_key_pem()
    csr = x509.load_der_x509_csr(
        build_csr_der(
            key_pem,
            device_id="123",
            owner_email="owner.example.test",
            sip_uri="sip:o_123@1.bs.iotleg.com",
        )
    )
    assert csr.is_signature_valid
    assert [(a.oid, a.value) for a in csr.subject] == [
        (NameOID.COMMON_NAME, "123"),
        (NameOID.ORGANIZATIONAL_UNIT_NAME, "DIY"),
        (NameOID.ORGANIZATION_NAME, "LEGRAND"),
        (NameOID.LOCALITY_NAME, "Paris"),
        (NameOID.STATE_OR_PROVINCE_NAME, "France"),
        (NameOID.COUNTRY_NAME, "FR"),
        (NameOID.EMAIL_ADDRESS, "owner.example.test"),
    ]
    san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.value.get_values_for_type(x509.UniformResourceIdentifier) == [
        "sip:o_123@1.bs.iotleg.com"
    ]
    # One attribute (the extension request) in the [0] set.
    assert len(csr.attributes) == 1
    assert csr.attributes[0].oid.dotted_string == "1.2.840.113549.1.9.14"
    public_key = (
        load_private_key(key_pem)
        .public_key()
        .public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    assert (
        csr.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        == public_key
    )


def test_csr_to_base64_has_no_line_breaks() -> None:
    key_pem = generate_private_key_pem()
    encoded = csr_to_base64(
        build_csr_der(key_pem, device_id="1", owner_email="a.b", sip_uri="sip:a_1@x")
    )
    assert "\n" not in encoded and "\r" not in encoded
    assert base64.b64decode(encoded)[:2] == b"0\x82"


def test_generate_private_key_is_pkcs8_p256() -> None:
    key_pem = generate_private_key_pem()
    assert "BEGIN PRIVATE KEY" in key_pem
    key = load_private_key(key_pem)
    assert key.curve.name == "secp256r1"
    assert key_pem != generate_private_key_pem()


def test_load_private_key_rejects_other_keys() -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    ).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(ValueError, match="elliptic curve"):
        load_private_key(other.decode())


def test_provision_payload_is_the_one_of_the_library() -> None:
    key_pem = generate_private_key_pem()
    csr = build_csr_der(
        key_pem,
        device_id="123",
        owner_email="a@b.c",
        sip_uri="sip:o_123@g.bs.iotleg.com",
    )
    payload = build_provision_payload(
        csr,
        plant_id="plant-1",
        plant_name="Home",
        owner_id="owner-1",
        owner_email="a@b.c",
        plant_type="typeX",
        country="FR",
    )
    assert payload == {
        "csr": base64.b64encode(csr).decode(),
        "sender": {
            "addressType": "addressLocation",
            "plant": {
                "_gatewayDbIdx": -1,
                "country": "FR",
                "dbIdx": -1,
                "id": "plant-1",
                "name": "Home",
                "ownerEmail": "a@b.c",
                "ownerId": "owner-1",
                "type": "typeX",
            },
            "system": "information",
        },
        "template": CERTIFICATE_TEMPLATE,
    }
    assert CERTIFICATE_TEMPLATE == "sipuser-DIY"


def test_provision_payload_defaults_and_omitted_values() -> None:
    payload = build_provision_payload(
        b"\x30\x00",
        plant_id="plant-1",
        plant_name=None,
        owner_id="owner-1",
        owner_email=None,
        plant_type=None,
        country=None,
    )
    plant = payload["sender"]["plant"]
    assert plant["country"] == "it"
    assert "name" not in plant and "type" not in plant and "ownerEmail" not in plant
    assert payload["csr"] == base64.b64encode(b"\x30\x00").decode()


def test_certificate_pem_wraps_the_base64_of_the_api() -> None:
    cert_pem, _key_pem = make_certificate()
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    der = cert.public_bytes(serialization.Encoding.DER)
    base64_der = base64.b64encode(der).decode()
    pem = certificate_pem(base64_der)
    assert (
        x509.load_pem_x509_certificate(pem.encode()).serial_number == cert.serial_number
    )
    lines = pem.strip().splitlines()
    assert lines[0] == "-----BEGIN CERTIFICATE-----"
    assert lines[-1] == "-----END CERTIFICATE-----"
    assert max(len(line) for line in lines[1:-1]) == 64
    # With line breaks or already in PEM, the same certificate comes out.
    wrapped = "\n".join(base64_der[i : i + 76] for i in range(0, len(base64_der), 76))
    assert certificate_pem(wrapped) == pem
    assert certificate_pem(pem) == pem


def test_certificate_expiry_and_key_match() -> None:
    cert_pem, key_pem = make_certificate(days=10)
    expiry = certificate_expiry(cert_pem)
    assert expiry.tzinfo == UTC
    assert timedelta(days=9) < expiry - datetime.now(UTC) <= timedelta(days=10)
    assert certificate_matches_key(cert_pem, key_pem)
    assert not certificate_matches_key(cert_pem, generate_private_key_pem())
    assert certificate_subject_common_name(cert_pem) == "bticino-easykit-test"


def test_invalid_certificate_raises() -> None:
    with pytest.raises(ValueError):
        certificate_expiry("not a certificate")
    with pytest.raises(ValueError):
        certificate_matches_key(
            "-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----",
            generate_private_key_pem(),
        )
