"""Implementation of the BTicino Door Entry (EASYKIT) cloud protocol.

This package talks to the BTicino cloud like the *Door Entry EASYKIT* app does,
as reverse-engineered by the MIT library ``bticino-door-entry`` v2.1.0
(https://github.com/s-dimaio/BTicinoDoorEntry, Copyright (c) 2025 Simone Di
Maio) and used by the Home Assistant add-on by Gapman1980. It is a Python port
of that library and depends on Home Assistant for nothing: no ``homeassistant``
import, no Supervisor, no MQTT.
"""

from __future__ import annotations

from .api import BticinoApiClient
from .auth import BticinoAuth, Token
from .certificates import (
    build_csr_der,
    build_provision_payload,
    certificate_expiry,
    certificate_matches_key,
    certificate_pem,
    generate_key_and_csr,
    generate_private_key_pem,
)
from .controls import SipControls
from .exceptions import (
    BticinoApiError,
    BticinoAuthError,
    BticinoConnectionError,
    BticinoError,
    BticinoSipError,
    BticinoTimeoutError,
    BticinoVideoError,
)
from .h264 import AccessUnit, H264Depacketizer
from .listener import IncomingCall, SipAccount, SipListener, SipListenerCallbacks
from .sip import (
    SipMessage,
    SipStreamFramer,
    build_request,
    build_response,
    parse_sdp,
    parse_sip_message,
)
from .srtp import SrtpDecryptor, derive_session_keys
from .video import VideoController, VideoStream, decode_keyframe, pyav_available

__all__ = [
    "AccessUnit",
    "BticinoApiClient",
    "BticinoApiError",
    "BticinoAuth",
    "BticinoAuthError",
    "BticinoConnectionError",
    "BticinoError",
    "BticinoSipError",
    "BticinoTimeoutError",
    "BticinoVideoError",
    "H264Depacketizer",
    "IncomingCall",
    "SipAccount",
    "SipControls",
    "SipListener",
    "SipListenerCallbacks",
    "SipMessage",
    "SipStreamFramer",
    "SrtpDecryptor",
    "Token",
    "VideoController",
    "VideoStream",
    "build_csr_der",
    "build_provision_payload",
    "build_request",
    "build_response",
    "certificate_expiry",
    "certificate_matches_key",
    "certificate_pem",
    "decode_keyframe",
    "derive_session_keys",
    "generate_key_and_csr",
    "generate_private_key_pem",
    "parse_sdp",
    "parse_sip_message",
    "pyav_available",
]
