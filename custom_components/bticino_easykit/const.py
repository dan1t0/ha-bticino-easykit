"""Constants of the BTicino EASYKIT integration."""

from __future__ import annotations

from datetime import timedelta
from logging import Logger, getLogger
from typing import Final

from homeassistant.util import slugify

LOGGER: Final[Logger] = getLogger(__package__)

DOMAIN: Final = "bticino_easykit"
# Must match the version in manifest.json (a test checks it).
VERSION: Final = "0.1.0"
MANUFACTURER: Final = "BTicino"
MODEL: Final = "EASY KIT Connected"

# --- Guided login (see login.py) ----------------------------------------------
B2C_LOGIN_VALID_MINUTES: Final = 10
B2C_LOGIN_COOKIE: Final = "bticino_easykit_login"
B2C_CALLBACK_PATH: Final = "/api/bticino_easykit/login/callback"

# --- Config entry data (credentials and connection details) -------------------
CONF_CAMERA_ID: Final = "camera_id"
CONF_GATEWAY_ID: Final = "gateway_id"
CONF_LOCKS: Final = "locks"
CONF_PLANT_ID: Final = "plant_id"
CONF_PLANT_NAME: Final = "plant_name"
CONF_PRIVATE_KEY: Final = "private_key"
CONF_SIP_ACCOUNT: Final = "sip_account"
CONF_SIP_CLIENT_ID: Final = "sip_client_id"
CONF_TOKEN: Final = "token"  # noqa: S105
CONF_CLIENT_CERTIFICATE: Final = "client_certificate"

# Lock entry keys
CONF_LOCK_ID: Final = "id"
CONF_LOCK_NAME: Final = "name"

# SIP account keys
CONF_SIP_URI: Final = "sip_uri"
CONF_SIP_PASSWORD: Final = "sip_password"  # noqa: S105

# --- Options (settings the user can change later) -----------------------------
CONF_CAMERA_INDEX: Final = "camera_index"
CONF_RING_PREVIEW: Final = "ring_preview"
CONF_SIP_CA_CERTIFICATE: Final = "sip_ca_certificate"
CONF_SNAPSHOT_ON_RING: Final = "snapshot_on_ring"

DEFAULT_CAMERA_INDEX: Final = 1
DEFAULT_RING_PREVIEW: Final = True
DEFAULT_SNAPSHOT_ON_RING: Final = True

# Config flow only
CONF_LOGIN_METHOD: Final = "login_method"
CONF_LOGIN_PORT: Final = "login_port"
CONF_PLANT: Final = "plant"
CONF_REDIRECT_URL: Final = "redirect_url"

LOGIN_METHOD_GUIDED: Final = "guided"
LOGIN_METHOD_MANUAL: Final = "manual"
DEFAULT_LOGIN_PORT: Final = 8099

# --- Entities ----------------------------------------------------------------
EVENT_ANSWERED_ELSEWHERE: Final = "answered_elsewhere"
EVENT_MISSED_CALL: Final = "missed_call"
EVENT_RING: Final = "ring"

EVENT_CALL: Final = f"{DOMAIN}_call"
EVENT_LOCK_OPENED: Final = f"{DOMAIN}_lock_opened"
# What that event carries: the lock, its name, and the button that opens it.
ATTR_LOCK_ID: Final = "lock_id"
ATTR_LOCK_NAME: Final = "lock_name"


def lock_button_suffix(name: str) -> str:
    """Return the suffix of the unique id of the button that opens a lock."""
    return f"open_{slugify(name or 'Lock')}"


ATTR_CALLS: Final = "calls"
ATTR_EVENT_TYPE: Final = "event_type"
ATTR_UNSEEN_CALLS: Final = "unseen_calls"

OUTCOME_ANSWERED: Final = "answered"
OUTCOME_MISSED: Final = "missed"
OUTCOME_RINGING: Final = "ringing"

# --- Behaviour carried over from the add-on (index.js) ------------------------
# A ring is cleared by itself after this long without news from the server.
RING_AUTO_OFF_SECONDS: Final = 60.0
# "Call in progress" is cleared by itself after this long (safety limit).
CALL_IN_PROGRESS_AUTO_OFF_SECONDS: Final = 180.0
# BTicino reports "missed" also when somebody answers on the indoor monitor;
# the real timeout comes after about 30 s, so a shorter call was answered.
ANSWERED_ELSEWHERE_MAX_SECONDS: Final = 25.0
# While the panel rings it is busy: the photo is taken when the call is over.
RING_PHOTO_DELAY_SECONDS: Final = 40.0
# ... waiting for the panel to be free for at most this long.
PHOTO_WAIT_FOR_FREE_PANEL_SECONDS: Final = 180.0
PHOTO_RETRY_DELAY_SECONDS: Final = 4.0
# A photo belongs to a call only when taken within this time from the ring.
CALL_PHOTO_MAX_AGE_SECONDS: Final = 300.0
HISTORY_SIZE: Final = 10
# The same open command is not sent twice in a row within this time.
OPEN_LOCK_MIN_INTERVAL_SECONDS: Final = 3.0
# With the video preview, the photo is taken from the preview stream.
PREVIEW_PHOTO_DELAY_SECONDS: Final = 2.5
PREVIEW_PHOTO_ATTEMPTS: Final = 6
PREVIEW_PHOTO_RETRY_SECONDS: Final = 1.5
SNAPSHOT_TIMEOUT_SECONDS: Final = 20.0

# How long the service may stay unreachable before a repair is created.
CONNECTIVITY_ISSUE_AFTER_SECONDS: Final = 600.0
# The client certificate is renewed this long before it expires (the library
# checks once a week).
CERTIFICATE_RENEW_BEFORE: Final = timedelta(days=30)
CERTIFICATE_RECHECK_INTERVAL: Final = timedelta(days=7)
