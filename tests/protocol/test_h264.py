"""H.264 depacketizer (RFC 6184) and access unit assembly."""

from __future__ import annotations

from custom_components.bticino_easykit.protocol.h264 import (
    ANNEX_B_START_CODE,
    AccessUnit,
    H264Depacketizer,
)
from tests.conftest import packetize, split_access_units

SC = ANNEX_B_START_CODE
SPS = b"\x67\x42\xc0\x1e\xda\x01\x40\x16\xec\x04\x40\x00\x00\x03\x00\x40\x00\x00\x0c\xa3\xc5\x8b\xa8"
PPS = b"\x68\xce\x3c\x80"
IDR = bytes([0x65]) + bytes(range(1, 200))  # an IDR slice long enough to be real
P_FRAME = bytes([0x41]) + bytes(range(1, 200))


def rtp(payload: bytes, *, seq: int, marker: bool, timestamp: int = 7) -> bytes:
    return (
        bytes([0x80, (0x80 if marker else 0) | 96])
        + seq.to_bytes(2, "big")
        + timestamp.to_bytes(4, "big")
        + b"\x12\x34\x56\x78"
        + payload
    )


def fu_a(nal: bytes, size: int = 100) -> list[bytes]:
    pieces = []
    for offset in range(1, len(nal), size):
        start = offset == 1
        end = offset + size >= len(nal)
        pieces.append(
            bytes(
                [
                    nal[0] & 0xE0 | 28,
                    (0x80 if start else 0) | (0x40 if end else 0) | (nal[0] & 0x1F),
                ]
            )
            + nal[offset : offset + size]
        )
    return pieces


def test_single_nal_units_are_assembled_into_a_keyframe() -> None:
    depacketizer = H264Depacketizer()
    assert depacketizer.push(rtp(SPS, seq=1, marker=False)) == []
    assert depacketizer.push(rtp(PPS, seq=2, marker=False)) == []
    assert depacketizer.has_parameter_sets
    units = depacketizer.push(rtp(IDR, seq=3, marker=True))
    assert units == [
        AccessUnit(SC + SPS + SC + PPS + SC + IDR, True, (7).to_bytes(4, "big"))
    ]
    assert depacketizer.push(rtp(P_FRAME, seq=4, marker=True, timestamp=8)) == [
        AccessUnit(SC + P_FRAME, False, (8).to_bytes(4, "big"))
    ]


def test_fragmented_nal_unit_is_reassembled() -> None:
    depacketizer = H264Depacketizer()
    depacketizer.push(rtp(SPS, seq=1, marker=False))
    depacketizer.push(rtp(PPS, seq=2, marker=False))
    pieces = fu_a(IDR)
    units = []
    for index, piece in enumerate(pieces):
        units += depacketizer.push(
            rtp(piece, seq=3 + index, marker=index == len(pieces) - 1)
        )
    assert units == [
        AccessUnit(SC + SPS + SC + PPS + SC + IDR, True, (7).to_bytes(4, "big"))
    ]


def test_aggregation_packet_is_split() -> None:
    depacketizer = H264Depacketizer()
    stap = (
        bytes([24])
        + len(SPS).to_bytes(2, "big")
        + SPS
        + len(PPS).to_bytes(2, "big")
        + PPS
    )
    assert depacketizer.push(rtp(stap, seq=1, marker=False)) == []
    assert depacketizer.has_parameter_sets


def test_picture_without_marker_ends_when_the_timestamp_changes() -> None:
    depacketizer = H264Depacketizer()
    assert depacketizer.push(rtp(P_FRAME, seq=1, marker=False, timestamp=1)) == []
    # Next picture starts: the previous one is complete.
    assert depacketizer.push(rtp(P_FRAME, seq=2, marker=False, timestamp=2)) == [
        AccessUnit(SC + P_FRAME, False, (1).to_bytes(4, "big"))
    ]


def test_access_unit_delimiter_ends_a_picture() -> None:
    depacketizer = H264Depacketizer()
    depacketizer.push(rtp(P_FRAME, seq=1, marker=False))
    assert depacketizer.push(rtp(b"\x09\x30", seq=2, marker=False)) == [
        AccessUnit(SC + P_FRAME, False, (7).to_bytes(4, "big"))
    ]


def test_lost_packets_drop_the_incomplete_picture() -> None:
    depacketizer = H264Depacketizer()
    pieces = fu_a(IDR)
    depacketizer.push(rtp(pieces[0], seq=10, marker=False))
    # Sequence jumps: the middle of the frame was lost.
    assert depacketizer.push(rtp(pieces[-1], seq=14, marker=True)) == []
    # And the next keyframe is assembled correctly.
    depacketizer.push(rtp(SPS, seq=15, marker=False))
    depacketizer.push(rtp(PPS, seq=16, marker=False))
    units = depacketizer.push(rtp(IDR, seq=17, marker=True))
    assert len(units) == 1 and units[0].is_idr


def test_tiny_idr_slices_are_ignored_like_the_library() -> None:
    depacketizer = H264Depacketizer()
    depacketizer.push(rtp(SPS, seq=1, marker=False))
    depacketizer.push(rtp(PPS, seq=2, marker=False))
    assert depacketizer.push(rtp(b"\x65\x00\x00\x00", seq=3, marker=True)) == []


def test_keyframe_without_parameter_sets_is_not_marked_idr_ready() -> None:
    depacketizer = H264Depacketizer()
    units = depacketizer.push(rtp(IDR, seq=1, marker=True))
    # An IDR without SPS/PPS cannot be decoded on its own; it is not completed.
    assert units == []


def test_reset_forgets_everything() -> None:
    depacketizer = H264Depacketizer()
    depacketizer.push(rtp(SPS, seq=1, marker=False))
    depacketizer.reset()
    assert not depacketizer.has_parameter_sets
    assert depacketizer.push(rtp(IDR, seq=3, marker=True)) == []


def test_not_rtp_is_ignored() -> None:
    assert H264Depacketizer().push(b"\x00" * 8) == []


def test_full_stream_is_packetized_and_reassembled(h264_stream: bytes) -> None:
    """The test stream survives packetization, fragmentation and depacketizing."""
    units = split_access_units(h264_stream)
    assert len(units) == 8
    assert units[0][4] & 0x1F == 7  # starts with the SPS
    depacketizer = H264Depacketizer()
    rebuilt: list[AccessUnit] = []
    for packet in packetize(units):
        rebuilt += depacketizer.push(packet)
    assert len(rebuilt) == 8
    assert rebuilt[0].is_idr
    assert not any(unit.is_idr for unit in rebuilt[1:])
    assert rebuilt[0].data == units[0]
    assert [unit.data for unit in rebuilt] == units
