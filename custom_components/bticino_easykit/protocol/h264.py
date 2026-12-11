"""RFC 6184 H.264 RTP depacketizer.

Ported from ``bticino-door-entry`` v2.1.0
(``lib/video/BticinoSnapshotExtractor.js``), MIT, Copyright (c) 2025 Simone Di Maio.
The library only assembled IDR keyframes; here complete access units are assembled
for every picture, so that a decoder can also follow the P-frames of a live stream.
"""

from __future__ import annotations

from dataclasses import dataclass

from .srtp import rtp_header_length

ANNEX_B_START_CODE = b"\x00\x00\x00\x01"
MAX_ACCESS_UNIT_BYTES = 2 * 1024 * 1024

_NAL_SLICE_IDR = 5
_NAL_SPS = 7
_NAL_PPS = 8
_NAL_AUD = 9
_NAL_STAP_A = 24
_NAL_FU_A = 28


@dataclass(slots=True)
class AccessUnit:
    """One complete picture, ready for a decoder (Annex-B byte stream)."""

    data: bytes
    is_idr: bool
    timestamp: bytes


class H264Depacketizer:
    """Turn RTP payloads into H.264 access units."""

    def __init__(self) -> None:
        """Start with an empty state."""
        self.reset()

    def reset(self) -> None:
        """Forget parameter sets and anything partially assembled."""
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._fragment: bytearray | None = None
        self._fragment_type = 0
        self._pending: list[bytes] = []
        self._pending_idr = False
        self._pending_timestamp: bytes | None = None
        self._last_seq: int | None = None

    @property
    def has_parameter_sets(self) -> bool:
        """Return whether SPS and PPS have been received."""
        return self._sps is not None and self._pps is not None

    def push(self, packet: bytes) -> list[AccessUnit]:
        """Feed one RTP packet and return the access units it completes."""
        header_length = rtp_header_length(packet)
        if header_length is None or len(packet) <= header_length:
            return []
        # The marker bit is the top bit of the payload-type byte.
        marker = bool(packet[1] & 0x80)
        seq = int.from_bytes(packet[2:4], "big")
        timestamp = packet[4:8]

        if (
            self._last_seq is not None
            and (seq - self._last_seq) % 65536 > 1
            and (self._pending or self._fragment is not None)
        ):
            # Packets were lost: what is being assembled is incomplete.
            self._pending.clear()
            self._pending_idr = False
            self._pending_timestamp = None
            self._fragment = None
        self._last_seq = seq

        units: list[AccessUnit] = []
        for nal_type, nalu in self._extract(packet[header_length:]):
            unit = self._handle(nal_type, nalu, timestamp)
            if unit is not None:
                units.append(unit)
        if marker:
            unit = self._flush()
            if unit is not None:
                units.append(unit)
        return units

    def _handle(
        self, nal_type: int, nalu: bytes, timestamp: bytes
    ) -> AccessUnit | None:
        """Store one NAL unit; return a completed access unit when there is one."""
        if len(nalu) > MAX_ACCESS_UNIT_BYTES:
            return None
        if nal_type == _NAL_SPS:
            self._sps = nalu
        elif nal_type == _NAL_PPS:
            self._pps = nalu
        elif nal_type == _NAL_AUD:
            # An access unit delimiter starts a new picture.
            return self._flush()
        elif 1 <= nal_type <= 23:
            if nal_type == _NAL_SLICE_IDR and len(nalu) < 64:
                # A bogus or tiny IDR slice (a dummy probe packet): ignored,
                # as the library does.
                return None
            unit = None
            if self._pending and self._pending_timestamp != timestamp:
                # No marker bit: a new timestamp also starts a new picture.
                unit = self._flush()
            self._pending.append(ANNEX_B_START_CODE + nalu)
            self._pending_timestamp = timestamp
            if nal_type == _NAL_SLICE_IDR:
                self._pending_idr = True
            return unit
        return None

    def _flush(self) -> AccessUnit | None:
        """Return the picture being assembled, with parameter sets if it is an IDR."""
        if not self._pending:
            return None
        parts = self._pending
        is_idr = self._pending_idr
        timestamp = self._pending_timestamp or b"\x00\x00\x00\x00"
        self._pending = []
        self._pending_idr = False
        self._pending_timestamp = None
        if is_idr:
            if self._sps is None or self._pps is None:
                # Cannot be decoded on its own: ignored, as the library does.
                return None
            parts = [
                ANNEX_B_START_CODE + self._sps,
                ANNEX_B_START_CODE + self._pps,
                *parts,
            ]
        return AccessUnit(b"".join(parts), is_idr, timestamp)

    def _extract(self, payload: bytes) -> list[tuple[int, bytes]]:
        """Return the (type, data) NAL units carried by one RTP payload."""
        if not payload:
            return []
        nal_type = payload[0] & 0x1F

        if 1 <= nal_type <= 23:
            return [(nal_type, payload)]

        if nal_type == _NAL_STAP_A:
            units: list[tuple[int, bytes]] = []
            offset = 1
            while offset + 2 <= len(payload):
                size = int.from_bytes(payload[offset : offset + 2], "big")
                offset += 2
                if size == 0 or offset + size > len(payload):
                    break
                nalu = payload[offset : offset + size]
                offset += size
                units.append((nalu[0] & 0x1F, nalu))
            return units

        if nal_type == _NAL_FU_A and len(payload) >= 2:
            fu_header = payload[1]
            start = bool(fu_header & 0x80)
            end = bool(fu_header & 0x40)
            original_type = fu_header & 0x1F
            data = payload[2:]
            if start:
                self._fragment = bytearray([(payload[0] & 0xE0) | original_type])
                self._fragment_type = original_type
            if self._fragment is None:
                return []
            self._fragment += data
            if len(self._fragment) > MAX_ACCESS_UNIT_BYTES:
                self._fragment = None
                return []
            if end:
                nalu = bytes(self._fragment)
                self._fragment = None
                return [(self._fragment_type, nalu)]

        return []
