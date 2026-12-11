"""Client of the Legrand developer API used by the BTicino Door Entry cloud.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/api/BticinoApiClient.js`` and
``lib/auth/BticinoRegisterDevice.js``), MIT, Copyright (c) 2025 Simone Di Maio.

Only the endpoints the door entry needs are implemented. Requests go through the
HTTP session Home Assistant provides, so TLS is verified with the system trust
store.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
import re
import secrets
from typing import Any

import aiohttp

from .auth import user_oid_from_token
from .const import API_BASE_URL, API_SUBSCRIPTION_KEY, API_USER_AGENT, SIP_CLIENT_NAME
from .exceptions import (
    BticinoApiError,
    BticinoAuthError,
    BticinoConnectionError,
    BticinoTimeoutError,
)

REQUEST_TIMEOUT = 30.0

# Ids that end up in a URL path must be plain identifiers, never paths or queries.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

TokenProvider = Callable[[], Awaitable[str]]


def check_id(value: str, name: str) -> str:
    """Validate an identifier that is put into a request path."""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise BticinoApiError(f"Invalid {name}")
    return value


def _as_list(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _as_str(data: Any) -> str | None:
    return data if isinstance(data, str) and data else None


def _unwrap(data: Any) -> dict[str, Any]:
    """Return the object itself, or the ``plant`` object some endpoints wrap."""
    if isinstance(data, dict):
        if isinstance(data.get("plant"), dict):
            return data["plant"]
        return data
    return {}


def generate_sip_client_id() -> str:
    """Return a numeric SIP client id of 21 to 23 digits, like the mobile apps."""
    length = 21 + secrets.randbelow(3)
    digits = [str(1 + secrets.randbelow(9))]
    digits += [str(secrets.randbelow(10)) for _ in range(length - 1)]
    return "".join(digits)


class BticinoApiClient:
    """Thin asynchronous wrapper of the REST endpoints."""

    def __init__(
        self, session: aiohttp.ClientSession, token_provider: TokenProvider
    ) -> None:
        """Create the client; ``token_provider`` returns a valid access token."""
        self._session = session
        self._token_provider = token_provider

    async def _request(
        self, method: str, path: str, *, json_body: dict[str, Any] | None = None
    ) -> Any:
        token = await self._token_provider()
        headers = {
            "Authorization": f"Bearer {token}",
            "Ocp-Apim-Subscription-Key": API_SUBSCRIPTION_KEY,
            "UserToken": token,
            "Accept": "application/json",
            "User-Agent": API_USER_AGENT,
        }
        try:
            async with self._session.request(
                method,
                f"{API_BASE_URL}{path}",
                json=json_body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                status = response.status
                if status == 204:
                    return None
                body = await response.text()
        except TimeoutError as err:
            raise BticinoTimeoutError(
                f"The BTicino service did not answer ({path})"
            ) from err
        except aiohttp.ClientError as err:
            raise BticinoConnectionError(
                f"Cannot reach the BTicino service ({path}): {err}"
            ) from err

        if status in (401, 403):
            raise BticinoAuthError(
                f"The BTicino service rejected the login (HTTP {status})"
            )
        if status >= 400:
            # The body can echo account details, so only the status is reported.
            raise BticinoApiError(
                f"The BTicino service answered HTTP {status} for {path}", status=status
            )
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except ValueError as err:
            raise BticinoApiError(
                f"The BTicino service returned invalid JSON for {path}"
            ) from err

    async def _get(self, path: str) -> Any:
        return await self._request("GET", path)

    async def _post(self, path: str, json_body: dict[str, Any]) -> Any:
        return await self._request("POST", path, json_body=json_body)

    # --- Plants and modules --------------------------------------------------

    async def async_get_plants(self) -> list[dict[str, Any]]:
        """Return the plants (installations) of the account."""
        data = await self._get("/servicecatalog/api/v3.0/plants")
        if isinstance(data, dict):
            data = data.get("plants", data.get("items"))
        return _as_list(data)

    async def async_get_plant(self, plant_id: str) -> dict[str, Any]:
        """Return the details of one plant."""
        return _unwrap(
            await self._get(
                f"/servicecatalog/api/v3.0/plants/{check_id(plant_id, 'plant id')}"
            )
        )

    async def async_get_modules(self) -> list[dict[str, Any]]:
        """Return every module of the account."""
        return _as_list(await self._get("/servicecatalog/api/v3.0/modules"))

    async def async_get_plant_modules(self, plant_id: str) -> list[dict[str, Any]]:
        """Return the modules that belong to a plant."""
        return [
            module
            for module in await self.async_get_modules()
            if module.get("plantId") == plant_id or module.get("plant_id") == plant_id
        ]

    # --- SIP accounts --------------------------------------------------------

    async def async_get_sip_accounts(self, gateway_id: str) -> list[dict[str, Any]]:
        """Return the SIP accounts registered on a gateway."""
        return _as_list(
            await self._get(
                "/vde/sip/v1.0/devices/"
                f"{check_id(gateway_id, 'gateway id')}/sipaccounts"
            )
        )

    async def async_register_sip_account(
        self,
        gateway_id: str,
        *,
        client_id: str,
        user_oid: str | None = None,
        client_name: str = SIP_CLIENT_NAME,
    ) -> dict[str, Any]:
        """Register a new SIP account on the gateway (a new "device" in the app)."""
        gateway_id = check_id(gateway_id, "gateway id")
        if user_oid is None:
            user_oid = user_oid_from_token(await self._token_provider())
        if not user_oid:
            raise BticinoAuthError("The access token does not identify the user")
        sip_uri = f"{user_oid}_{client_id}@{gateway_id}.bs.iotleg.com"
        result = await self._post(
            f"/vde/sip/v1.0/devices/{gateway_id}/sipaccount",
            {"clientId": client_id, "clientName": client_name, "sipUri": sip_uri},
        )
        return result if isinstance(result, dict) else {}

    # --- Certificates --------------------------------------------------------

    async def async_provision_certificate(self, payload: dict[str, Any]) -> str:
        """Send a CSR and return the signed certificate as base64 DER."""
        result = await self._post(
            "/certificate/api/v1.0/ca/information/clientCerts", payload
        )
        cert = _as_str(result.get("cert")) if isinstance(result, dict) else None
        if not cert:
            raise BticinoApiError("The certificate service returned no certificate")
        return cert
