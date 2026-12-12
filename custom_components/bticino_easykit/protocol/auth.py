"""OAuth 2.0 against the Azure AD B2C tenant of the BTicino Door Entry cloud.

Ported from ``bticino-door-entry`` v2.1.0 (``lib/auth/BticinoProxy.js`` token
requests, ``lib/auth/BticinoAuthentication.js`` token handling), MIT, Copyright (c)
2025 Simone Di Maio.

The flow is the one of the mobile app: an authorization-code flow with a public
client (no secret, no PKCE) whose redirect URI is the custom scheme
``com.legrandgroup.diy://oauth2redirect``. Only the app itself can receive that
redirect, so Home Assistant cannot use its standard OAuth machinery; see
``docs/ARCHITECTURE.md``. This module covers everything after the user's login:
the token exchange and the token refresh.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import aiohttp

from .const import (
    B2C_BASE_DOMAIN,
    B2C_CLIENT_ID,
    B2C_POLICY,
    B2C_REDIRECT_URI,
    B2C_SCOPE,
    B2C_TENANT,
)
from .exceptions import BticinoAuthError, BticinoConnectionError, BticinoTimeoutError

TOKEN_URL = f"https://{B2C_BASE_DOMAIN}/{B2C_TENANT}/oauth2/v2.0/token?p={B2C_POLICY}"
REQUEST_TIMEOUT = 30.0
# Refresh this many seconds before the access token expires.
REFRESH_SKEW = 60

_REDIRECT_URL_RE = re.compile(r"com\.legrandgroup\.diy://[^\s\"'<>]+", re.IGNORECASE)
_OAUTH_ERROR_RE = re.compile(r"error=([A-Za-z0-9_\-]+)")


@dataclass(slots=True)
class Token:
    """An access token with its refresh token and expiry."""

    access_token: str
    refresh_token: str
    expires_at: int  # POSIX timestamp, UTC
    token_type: str = "Bearer"  # noqa: S105

    @classmethod
    def from_response(
        cls, data: Mapping[str, Any], *, previous_refresh_token: str | None = None
    ) -> Token:
        """Build a token from a token-endpoint response."""
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise BticinoAuthError("The token response has no access token")
        refresh_token = data.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            refresh_token = previous_refresh_token or ""
        try:
            expires_in = int(data.get("expires_in", 3600))
        except (TypeError, ValueError) as err:
            raise BticinoAuthError("The token response has an invalid expiry") from err
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=int(time.time()) + expires_in,
            token_type=str(data.get("token_type") or "Bearer"),
        )

    @property
    def is_expired(self) -> bool:
        """Return whether the token expires within the refresh skew."""
        return time.time() >= self.expires_at - REFRESH_SKEW

    def to_dict(self) -> dict[str, Any]:
        """Return the token in the shape Home Assistant stores for OAuth tokens."""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "token_type": self.token_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Token:
        """Build a token from stored data."""
        try:
            return cls(
                access_token=str(data["access_token"]),
                refresh_token=str(data["refresh_token"]),
                expires_at=int(data["expires_at"]),
                token_type=str(data.get("token_type") or "Bearer"),
            )
        except (KeyError, TypeError, ValueError) as err:
            raise BticinoAuthError("The stored token is incomplete") from err


@dataclass(slots=True)
class AuthorizationResult:
    """What comes back in the redirect after a successful login."""

    code: str
    state: str | None


def generate_state() -> str:
    """Return the random ``state`` of one login."""
    return secrets.token_hex(16)


def build_authorize_url(state: str) -> str:
    """Return the address of the official BTicino login page."""
    params = {
        "client_id": B2C_CLIENT_ID,
        "redirect_uri": B2C_REDIRECT_URI,
        "response_type": "code",
        "scope": B2C_SCOPE,
        "p": B2C_POLICY,
        "state": state,
    }
    return (
        f"https://{B2C_BASE_DOMAIN}/{B2C_TENANT}/oauth2/v2.0/authorize?"
        f"{urlencode(params)}"
    )


def build_local_authorize_path(state: str) -> str:
    """Return the same authorize request as a path for the guided login page."""
    params = {
        "client_id": B2C_CLIENT_ID,
        "redirect_uri": B2C_REDIRECT_URI,
        "response_type": "code",
        "scope": B2C_SCOPE,
        "p": B2C_POLICY,
        "state": state,
    }
    return f"/{B2C_TENANT}/oauth2/v2.0/authorize?{urlencode(params)}"


def parse_redirect(value: str) -> AuthorizationResult | None:
    """Extract the authorization code from the address after the login.

    The user pastes what the browser shows after being sent to the custom
    scheme, or the guided login page hands over the address it intercepted.
    Text around the address and a single layer of percent-encoding are tolerated.
    """
    text = value.strip()
    if not text or ("code=" not in text and "%3D" not in text.upper()):
        return None
    for candidate in (text, unquote(text)):
        match = _REDIRECT_URL_RE.search(candidate)
        address = match.group(0) if match else candidate
        split = urlsplit(address if "://" in address else "x://" + address.lstrip("/"))
        query = parse_qs(split.query)
        code = query.get("code", [None])[0]
        if code:
            return AuthorizationResult(code=code, state=query.get("state", [None])[0])
    return None


def redirect_error(value: str) -> str | None:
    """Return the OAuth error code of a failed login redirect, if any."""
    match = _OAUTH_ERROR_RE.search(unquote(value))
    return match[1] if match else None


def user_oid_from_token(access_token: str) -> str | None:
    """Return the user id (``oid`` or ``sub``) carried by the access token."""
    try:
        payload = access_token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, UnicodeDecodeError):
        return None
    for key in ("oid", "sub"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


class BticinoAuth:
    """Token exchange and refresh against the B2C token endpoint."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        """Use the given HTTP session for the token requests."""
        self._session = session

    async def exchange_code(self, code: str) -> Token:
        """Exchange the authorization code for a first token set."""
        return await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": B2C_REDIRECT_URI,
            }
        )

    async def refresh(self, refresh_token: str) -> Token:
        """Get a new access token with the refresh token."""
        return await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
            previous_refresh_token=refresh_token,
        )

    async def _token_request(
        self, data: dict[str, str], *, previous_refresh_token: str | None = None
    ) -> Token:
        body = {**data, "client_id": B2C_CLIENT_ID, "scope": B2C_SCOPE}
        try:
            async with self._session.post(
                TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                status = response.status
                # Gateway outages and rate limiting do not revoke a login.
                # Classify before parsing: gateways often return HTML.
                if status >= 500 or status in (408, 429):
                    raise BticinoConnectionError(
                        f"The login service is unavailable (HTTP {status})"
                    )
                try:
                    payload = await response.json(content_type=None)
                except ValueError as err:
                    raise BticinoAuthError(
                        f"The login service answered HTTP {status} "
                        "with unexpected content"
                    ) from err
        except TimeoutError as err:
            raise BticinoTimeoutError(
                "The BTicino login service did not answer"
            ) from err
        except aiohttp.ClientError as err:
            raise BticinoConnectionError(
                f"Cannot reach the BTicino login service: {err}"
            ) from err

        if status != 200:
            # Only known identifiers may leave the response: descriptions can
            # contain account data or echo credentials.
            error = payload.get("error") if isinstance(payload, dict) else None
            if not isinstance(error, str) or error not in {
                "invalid_grant",
                "invalid_request",
                "invalid_client",
                "unauthorized_client",
                "access_denied",
                "server_error",
                "temporarily_unavailable",
                "invalid_scope",
            }:
                error = "unknown_error"
            description = (
                str(payload.get("error_description", ""))
                if isinstance(payload, dict)
                else ""
            )
            identifiers = sorted(set(re.findall(r"\bAADB2C[0-9]{5,8}\b", description)))
            if error in {"server_error", "temporarily_unavailable"}:
                raise BticinoConnectionError(
                    f"The login service is unavailable (HTTP {status}, {error})"
                )
            raise BticinoAuthError(
                f"The token request was rejected (HTTP {status}, {error}, "
                f"B2C: {', '.join(identifiers) or 'none'})"
            )
        if not isinstance(payload, dict):
            raise BticinoAuthError("The token response is not a JSON object")
        return Token.from_response(
            payload, previous_refresh_token=previous_refresh_token
        )


__all__ = [
    "AuthorizationResult",
    "BticinoAuth",
    "Token",
    "build_authorize_url",
    "build_local_authorize_path",
    "generate_state",
    "parse_redirect",
    "redirect_error",
    "user_oid_from_token",
]
