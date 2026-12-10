"""Protocol constants of the BTicino Door Entry (EASYKIT) cloud service.

The values are the ones published by the MIT library
``bticino-door-entry`` v2.1.0 (https://github.com/s-dimaio/BTicinoDoorEntry,
``lib/config/config.js``), which is what the official *Door Entry EASYKIT* app uses.
"""

from __future__ import annotations

from typing import Final

# --- Azure AD B2C (OAuth 2.0 authorization code, public client) ---------------
B2C_TENANT: Final = "EliotClouduamprd.onmicrosoft.com"
B2C_BASE_DOMAIN: Final = "eliotclouduamprd.b2clogin.com"
B2C_POLICY: Final = "B2C_1_DoorEliot-DIY-SignUporSignIn"
B2C_CLIENT_ID: Final = "032e1c93-4c8f-4618-9a9c-0355059678cf"
B2C_REDIRECT_URI: Final = "com.legrandgroup.diy://oauth2redirect"
B2C_SCOPE: Final = (
    "https://EliotClouduamprd.onmicrosoft.com/security/access.full "
    "offline_access openid"
)

# --- Legrand developer API ---------------------------------------------------
API_BASE_URL: Final = "https://api.developer.legrand.com"
# Subscription key of the mobile app, sent as ``Ocp-Apim-Subscription-Key``.
API_SUBSCRIPTION_KEY: Final = "f36968e522bf4ec3877fa491109d3d14"
API_USER_AGENT: Final = "bticino-easykit-home-assistant"

# --- SIP over TLS ------------------------------------------------------------
SIP_SERVER: Final = "vdesip.bs.iotleg.com"
SIP_PORT: Final = 5228
# Fallback realm / domain when the SIP account does not carry one.
SIP_DOMAIN: Final = "gateway.bs.iotleg.com"
SIP_USER_AGENT: Final = "bticino-doorentry/2.1.0"
SIP_KEEPALIVE_INTERVAL: Final = 2 * 60.0  # seconds
SIP_RECONNECT_DELAY: Final = 10.0  # seconds
SIP_REGISTER_EXPIRES: Final = 600  # seconds
SIP_IDLE_TIMEOUT: Final = 10 * 60.0  # seconds

# Device name registered on the plant, like the add-on does.
SIP_CLIENT_NAME: Final = "Home Assistant"
# Certificate template used by the app.
CERTIFICATE_TEMPLATE: Final = "sipuser-DIY"
