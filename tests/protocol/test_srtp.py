"""SRTP: key derivation (RFC 3711 test vectors) and decryption with checks."""

from __future__ import annotations

import base64

import pytest

from custom_components.bticino_easykit.protocol.srtp import (
    SrtpDecryptor,
    derive_session_keys,
    rtp_header_length,
)
from tests.conftest import SrtpReferenceEncryptor, make_inline_key

# RFC 3711, appendix B.3 (AES_CM_128_HMAC_SHA1_80).
MASTER_KEY = bytes.fromhex("E1F97A0D3E018BE0D64FA32C06DE4139")
MASTER_SALT = bytes.fromhex("0EC675AD498AFEEBB6960B3AABE6")
INLINE_KEY = base64.b64encode(MASTER_KEY + MASTER_SALT).decode()


def rtp(
    seq: int,
    *,
    ssrc: int = 0xDEADBEEF,
    payload_type: int = 96,
    body: bytes = b"\xf0" * 28,
) -> bytes:
    return (
        bytes([0x80, payload_type])
        + seq.to_bytes(2, "big")
        + (0x12345678).to_bytes(4, "big")
        + ssrc.to_bytes(4, "big")
        + body
    )


def test_key_derivation_matches_the_rfc_3711_vectors() -> None:
    encryption, authentication, salt = derive_session_keys(MASTER_KEY, MASTER_SALT)
    assert encryption.hex() == "c61e7a93744f39ee10734afe3ff7a087"
    assert authentication.hex() == ("cebe321f6ff7716b6fd4ab49af256a156d38baa4")
    assert salt.hex() == "30cbbc08863d8c85d49db34a9ae1"


def test_header_length_with_csrs_and_extension() -> None:
    assert rtp_header_length(rtp(1)) == 12
    with_csrcs = bytes([0x80 | 0x02, 96]) + rtp(1)[2:12] + bytes(8) + b"\xf0" * 4
    assert rtp_header_length(with_csrcs) == 20
    # One extension word: 12 + 4 + 4 bytes of header.
    extension = bytes([0x90, 96]) + rtp(1)[2:12] + b"\xab\xcd\x00\x01" + bytes(4)
    assert rtp_header_length(extension) == 20
    # Two extension words: 12 + 4 + 8.
    extension2 = bytes([0x90, 96]) + rtp(1)[2:12] + b"\xab\xcd\x00\x02" + bytes(8)
    assert rtp_header_length(extension2) == 24
    # The extension claims 16 words but the packet ends earlier.
    truncated = bytes([0x90, 96]) + rtp(1)[2:12] + b"\xab\xcd\x00\x10" + bytes(4)
    assert rtp_header_length(truncated) is None
    assert rtp_header_length(b"\x00" * 11) is None
    assert rtp_header_length(bytes([0x40, 96]) + bytes(20)) is None  # version 1


@pytest.mark.parametrize(
    "suite", ["AES_CM_128_HMAC_SHA1_80", "AES_CM_128_HMAC_SHA1_32"]
)
def test_decrypt_packets_of_a_reference_encryptor(suite: str) -> None:
    decryptor = SrtpDecryptor(INLINE_KEY, suite=suite)
    encryptor = SrtpReferenceEncryptor(INLINE_KEY, suite=suite)
    for seq in (0, 1, 2, 100, 32767, 32768, 65535):
        plain = rtp(seq)
        assert decryptor.decrypt(encryptor.encrypt(plain)) == plain
    assert decryptor.packets_ok == 7
    assert decryptor.packets_auth_failed == 0
    assert not decryptor.authentication_gave_up


def test_forged_packet_is_rejected() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    encrypted = bytearray(SrtpReferenceEncryptor(INLINE_KEY).encrypt(rtp(1)))
    assert decryptor.decrypt(bytes(encrypted)) == rtp(1)
    for position in (12, 20, -1):  # payload and tag
        tampered = bytearray(encrypted)
        tampered[position] ^= 0x01
        assert decryptor.decrypt(bytes(tampered)) is None
    # A replayed packet that does not change state is still a valid packet.
    assert decryptor.decrypt(bytes(encrypted)) == rtp(1)


def test_packet_from_another_key_is_rejected() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    other = SrtpReferenceEncryptor(make_inline_key())
    assert decryptor.decrypt(other.encrypt(rtp(1))) is None
    assert decryptor.packets_auth_failed == 1
    assert decryptor.decrypt(bytes(40)) is None  # version 0


def test_rollover_counter_follows_the_sequence_number() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    encryptor = SrtpReferenceEncryptor(INLINE_KEY)
    assert decryptor.decrypt(encryptor.encrypt(rtp(65535), roc=0)) == rtp(65535)
    # The sequence number wrapped: the sender uses ROC 1.
    assert decryptor.decrypt(encryptor.encrypt(rtp(0), roc=1)) == rtp(0)
    assert decryptor.decrypt(encryptor.encrypt(rtp(1), roc=1)) == rtp(1)
    assert decryptor.decrypt(encryptor.encrypt(rtp(2), roc=1)) == rtp(2)


def test_authentication_is_abandoned_only_for_a_peer_that_never_authenticates() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    encryptor = SrtpReferenceEncryptor(INLINE_KEY)

    # A sender with the right key whose tags do not verify.
    def bad_tag(packet: bytes) -> bytes:
        forged = bytearray(encryptor.encrypt(packet))
        forged[-1] ^= 0xFF
        return bytes(forged)

    for _ in range(11):
        assert decryptor.decrypt(bad_tag(rtp(1))) is None
    assert not decryptor.authentication_gave_up
    # The 12th bad tag means the sender does not compute the tag like RFC 3711.
    assert decryptor.decrypt(bad_tag(rtp(1))) is None
    assert decryptor.authentication_gave_up
    # From then on the tag is only stripped, exactly as the library does.
    assert decryptor.decrypt(bad_tag(rtp(2))) == rtp(2)


def test_verification_stays_on_after_a_first_good_packet() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    encryptor = SrtpReferenceEncryptor(INLINE_KEY)
    assert decryptor.decrypt(encryptor.encrypt(rtp(1))) == rtp(1)
    other = SrtpReferenceEncryptor(make_inline_key())
    for _ in range(20):
        assert decryptor.decrypt(other.encrypt(rtp(2))) is None
    assert not decryptor.authentication_gave_up


def test_packets_that_are_too_short_or_not_rtp_are_dropped() -> None:
    decryptor = SrtpDecryptor(INLINE_KEY)
    assert decryptor.decrypt(b"") is None
    assert decryptor.decrypt(b"\x80" * 22) is None  # shorter than header + tag


def test_invalid_key_material_is_refused() -> None:
    with pytest.raises(ValueError, match="SRTP key"):
        SrtpDecryptor(base64.b64encode(b"not long enough").decode())
    with pytest.raises(ValueError, match="SRTP key"):
        SrtpDecryptor("!!!not-base64!!!")
