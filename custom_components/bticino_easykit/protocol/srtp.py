"""RFC 3711 SRTP decryption for the video stream.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/video/BticinoSrtpDecryptor.js``),
MIT, Copyright (c) 2025 Simone Di Maio. The key derivation is the one described in
RFC 3711 section 4.3.1 and is covered by the RFC test vectors in the tests.

One addition over the library: the authentication tag of every packet is verified.
The library only stripped it, so anyone able to send UDP packets to the right port
could feed forged frames to the decoder. Packets with a bad tag are dropped. When a
peer turns out not to produce valid tags at all (none of its first packets pass),
verification gives up for that session with a warning, so a non-conforming relay
still works, like it does with the library.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# Auth tag length in bytes, per crypto suite.
AUTH_TAG_LENGTH = {
    "AES_CM_128_HMAC_SHA1_80": 10,
    "AES_CM_128_HMAC_SHA1_32": 4,
}

# Give up on authentication when none of this many first packets had a valid tag.
_AUTH_PROBE_PACKETS = 12


def _aes_ctr(key: bytes, iv: bytes, data: bytes) -> bytes:
    """Encrypt or decrypt ``data`` with AES-128 counter mode."""
    encryptor = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def derive_session_keys(
    master_key: bytes, master_salt: bytes
) -> tuple[bytes, bytes, bytes]:
    """Derive the (encryption, authentication, salt) session keys (RFC 3711)."""

    def kdf(label: int, length: int) -> bytes:
        block = bytearray(master_salt + b"\x00\x00")
        block[7] ^= label
        counter = int.from_bytes(block, "big")
        output = b""
        while len(output) < length:
            output += _aes_ctr(master_key, counter.to_bytes(16, "big"), bytes(16))
            counter = (counter + 1) % (1 << 128)
        return output[:length]

    return kdf(0x00, 16), kdf(0x01, 20), kdf(0x02, 14)


def rtp_header_length(packet: bytes) -> int | None:
    """Return the length of the RTP header, or None if this is not RTP."""
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    header = 12 + (packet[0] & 0x0F) * 4
    if packet[0] & 0x10:
        if len(packet) < header + 4:
            return None
        extension = int.from_bytes(packet[header + 2 : header + 4], "big") * 4
        header += 4 + extension
    return header if header <= len(packet) else None


class SrtpDecryptor:
    """Decrypt SRTP packets of one stream, identified by an SDP ``inline`` key."""

    def __init__(
        self,
        inline_key: str,
        *,
        suite: str = "AES_CM_128_HMAC_SHA1_80",
        verify_auth: bool = True,
    ) -> None:
        """Initialize the decryptor with the key offered in the SDP answer."""
        base64_key = inline_key.split("|")[0].strip()
        try:
            raw = base64.b64decode(base64_key + "=" * (-len(base64_key) % 4))
        except (ValueError, TypeError) as err:
            raise ValueError("Invalid SRTP key") from err
        if len(raw) < 30:
            raise ValueError("Invalid SRTP key: less than 30 bytes of key material")

        self._enc_key, self._auth_key, self._salt = derive_session_keys(
            raw[:16], raw[16:30]
        )
        self._tag_length = AUTH_TAG_LENGTH.get(suite.upper(), 10)
        self._verify_auth = verify_auth
        self._lenient = not verify_auth
        # SSRC -> (rollover counter, highest sequence number seen)
        self._roc: dict[int, tuple[int, int]] = {}
        self.packets_ok = 0
        self.packets_auth_failed = 0

    @property
    def authentication_gave_up(self) -> bool:
        """Return whether tag verification had to be abandoned."""
        return self._verify_auth and self._lenient

    def _rollover_counter(self, ssrc: int, seq: int) -> int:
        """Track the 16-bit sequence rollover for an SSRC and return the ROC."""
        roc, highest = self._roc.get(ssrc, (0, seq))
        if ssrc not in self._roc:
            self._roc[ssrc] = (roc, highest)
        elif seq < highest and highest - seq > 32768:
            # The sequence number wrapped around.
            roc = (roc + 1) & 0xFFFFFFFF
            self._roc[ssrc] = (roc, seq)
        elif seq > highest:
            self._roc[ssrc] = (roc, seq)
        if len(self._roc) > 8:
            self._roc.pop(next(iter(self._roc)))
        return roc

    def decrypt(self, packet: bytes) -> bytes | None:
        """Return the decrypted RTP packet (header and payload, no tag)."""
        header_length = rtp_header_length(packet)
        if header_length is None or len(packet) < header_length + 1 + self._tag_length:
            return None

        ssrc = int.from_bytes(packet[8:12], "big")
        seq = int.from_bytes(packet[2:4], "big")
        roc = self._rollover_counter(ssrc, seq)

        if not self._lenient:
            tag = packet[-self._tag_length :]
            auth = hmac.new(
                self._auth_key,
                packet[: -self._tag_length] + roc.to_bytes(4, "big"),
                lambda data=b"": hashlib.sha1(data, usedforsecurity=False),
            ).digest()[: self._tag_length]
            if not hmac.compare_digest(auth, tag):
                self.packets_auth_failed += 1
                if (
                    self.packets_ok == 0
                    and self.packets_auth_failed >= _AUTH_PROBE_PACKETS
                ):
                    # The sender does not compute the tag the way RFC 3711 does.
                    self._lenient = True
                return None

        payload_length = len(packet) - header_length - self._tag_length
        if payload_length <= 0:
            return None

        # IV = (session salt << 16) XOR (SSRC << 64) XOR (index << 16)
        iv = bytearray(self._salt + b"\x00\x00")
        iv[4] ^= (ssrc >> 24) & 0xFF
        iv[5] ^= (ssrc >> 16) & 0xFF
        iv[6] ^= (ssrc >> 8) & 0xFF
        iv[7] ^= ssrc & 0xFF
        iv[8] ^= (roc >> 24) & 0xFF
        iv[9] ^= (roc >> 16) & 0xFF
        iv[10] ^= (roc >> 8) & 0xFF
        iv[11] ^= roc & 0xFF
        seq_x = int.from_bytes(iv[12:14], "big") ^ seq
        iv[12:14] = seq_x.to_bytes(2, "big")

        payload = _aes_ctr(
            self._enc_key,
            bytes(iv),
            packet[header_length : header_length + payload_length],
        )
        self.packets_ok += 1
        return packet[:header_length] + payload
