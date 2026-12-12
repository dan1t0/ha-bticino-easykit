"""OAuth 2.0 against the BTicino login service (Azure AD B2C)."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest

from custom_components.bticino_easykit.protocol.auth import (
    BticinoAuth,
    Token,
    build_authorize_url,
    build_local_authorize_path,
    generate_state,
    parse_redirect,
    redirect_error,
    user_oid_from_token,
)
from custom_components.bticino_easykit.protocol.const import (
    B2C_CLIENT_ID,
    B2C_POLICY,
    B2C_REDIRECT_URI,
    B2C_SCOPE,
    B2C_TENANT,
)
from custom_components.bticino_easykit.protocol.exceptions import (
    BticinoAuthError,
    BticinoConnectionError,
    BticinoTimeoutError,
)
from tests.conftest import (
    ACCESS_TOKEN,
    AUTH_CODE,
    LOGIN_STATE,
    OWNER_ID,
    REDIRECT_URL,
    REFRESH_TOKEN,
)

TOKEN_URL = f"https://eliotclouduamprd.b2clogin.com/{B2C_TENANT}/oauth2/v2.0/token?p={B2C_POLICY}"


@pytest.mark.parametrize(
    ("text", "code", "state"),
    [
        (REDIRECT_URL, AUTH_CODE, LOGIN_STATE),
        # What a browser shows after failing to open the app.
        (f" {REDIRECT_URL} ", AUTH_CODE, LOGIN_STATE),
        # Pasted with text around it.
        (f"Impossibile aprire {REDIRECT_URL} prova ancora", AUTH_CODE, LOGIN_STATE),
        # Percent-encoded once by the browser.
        (
            "com.legrandgroup.diy%3A%2F%2Foauth2redirect%3Fcode%3DeyJjb2RlIjoiZmFrZSJ9.fake-signature%26state%3D000102030405060708090a0b0c0d0e0f",
            AUTH_CODE,
            LOGIN_STATE,
        ),
        # No state at all.
        ("com.legrandgroup.diy://oauth2redirect?code=abc", "abc", None),
    ],
)
def test_parse_redirect(text: str, code: str, state: str | None) -> None:
    result = parse_redirect(text)
    assert result is not None
    assert result.code == code
    assert result.state == state


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "https://eliotclouduamprd.b2clogin.com/eliotclouduamprd.onmicrosoft.com/oauth2/v2.0/authorize",
        "com.legrandgroup.diy://oauth2redirect?state=abc",
        "com.legrandgroup.diy://oauth2redirect?error=access_denied&state=abc",
    ],
)
def test_parse_redirect_rejects_anything_else(text: str) -> None:
    assert parse_redirect(text) is None


def test_any_address_with_a_code_is_parsed_and_the_flow_checks_the_state() -> None:
    """What the browser shows is not controlled, so parsing stays lenient.

    A code coming from somewhere else is refused later by the config flow,
    which only accepts the ``state`` it issued itself.
    """
    result = parse_redirect("https://example.com/?code=abc&state=def")
    assert result is not None and result.code == "abc" and result.state == "def"
    result = parse_redirect("oauth2redirect?code=abc")
    assert result is not None and result.code == "abc" and result.state is None


def test_redirect_error() -> None:
    assert (
        redirect_error("com.legrandgroup.diy://oauth2redirect?error=access_denied")
        == "access_denied"
    )
    assert redirect_error("x?error%3Dserver_error") == "server_error"
    assert redirect_error(REDIRECT_URL) is None


def test_authorize_url_is_the_one_of_the_app() -> None:
    url = build_authorize_url(LOGIN_STATE)
    split = urlsplit(url)
    assert split.scheme == "https"
    assert split.netloc == "eliotclouduamprd.b2clogin.com"
    assert split.path == f"/{B2C_TENANT}/oauth2/v2.0/authorize"
    assert parse_qs(split.query) == {
        "client_id": [B2C_CLIENT_ID],
        "redirect_uri": [B2C_REDIRECT_URI],
        "response_type": ["code"],
        "scope": [B2C_SCOPE],
        "p": [B2C_POLICY],
        "state": [LOGIN_STATE],
    }
    local = urlsplit(build_local_authorize_path(LOGIN_STATE))
    assert local.path == split.path and local.query == split.query
    assert generate_state() != generate_state()
    assert len(generate_state()) == 32


def test_token_from_response_and_roundtrip() -> None:
    before = int(time.time())
    token = Token.from_response(
        {
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "expires_in": "3600",
            "token_type": "Bearer",
        }
    )
    assert token.access_token == ACCESS_TOKEN
    assert before + 3600 <= token.expires_at <= int(time.time()) + 3600
    assert not token.is_expired
    assert Token.from_dict(token.to_dict()) == token
    assert "access_token" in token.to_dict()


def test_token_keeps_the_old_refresh_token_when_none_is_returned() -> None:
    token = Token.from_response(
        {"access_token": "a", "expires_in": 60}, previous_refresh_token="old"
    )
    assert token.refresh_token == "old"
    with pytest.raises(BticinoAuthError):
        Token.from_response({"access_token": "", "expires_in": 60})
    with pytest.raises(BticinoAuthError):
        Token.from_response({"access_token": "a", "expires_in": "soon"})
    with pytest.raises(BticinoAuthError):
        Token.from_dict({"access_token": "a"})


def test_token_is_expired_with_the_refresh_skew() -> None:
    now = int(time.time())
    assert Token("a", "r", now + 59).is_expired
    assert not Token("a", "r", now + 61).is_expired


def test_user_oid_from_token() -> None:
    assert user_oid_from_token(ACCESS_TOKEN) == OWNER_ID
    assert user_oid_from_token("garbage") is None
    assert user_oid_from_token("a.b.c") is None


async def test_exchange_code_sends_the_app_request(hass, aioclient_mock) -> None:
    aioclient_mock.post(
        TOKEN_URL,
        json={
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "expires_in": 3600,
        },
    )
    token = await BticinoAuth(async_get_clientsession(hass)).exchange_code(AUTH_CODE)
    assert token.access_token == ACCESS_TOKEN and token.refresh_token == REFRESH_TOKEN
    method, url, data, _headers = aioclient_mock.mock_calls[0]
    assert method == "POST"
    assert str(url) == TOKEN_URL
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == AUTH_CODE
    assert data["redirect_uri"] == B2C_REDIRECT_URI
    assert data["client_id"] == B2C_CLIENT_ID
    assert data["scope"] == B2C_SCOPE
    assert "client_secret" not in data
    assert "password" not in data


async def test_refresh_sends_the_refresh_token(hass, aioclient_mock) -> None:
    aioclient_mock.post(
        TOKEN_URL,
        json={"access_token": "new", "expires_in": 3600, "token_type": "Bearer"},
    )
    token = await BticinoAuth(async_get_clientsession(hass)).refresh(REFRESH_TOKEN)
    assert token.access_token == "new"
    # The service sends no new refresh token: the old one stays valid.
    assert token.refresh_token == REFRESH_TOKEN
    assert aioclient_mock.mock_calls[0][2]["grant_type"] == "refresh_token"
    assert aioclient_mock.mock_calls[0][2]["refresh_token"] == REFRESH_TOKEN


async def test_rejected_login_is_an_authentication_error(hass, aioclient_mock) -> None:
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with pytest.raises(BticinoAuthError, match="400"):
        await BticinoAuth(async_get_clientsession(hass)).exchange_code("wrong")
    aioclient_mock.clear_requests()
    aioclient_mock.post(TOKEN_URL, status=200, text="<html>not json</html>")
    with pytest.raises(BticinoAuthError):
        await BticinoAuth(async_get_clientsession(hass)).refresh("x")


async def test_network_failures_are_not_authentication_errors(
    hass, aioclient_mock
) -> None:
    auth = BticinoAuth(async_get_clientsession(hass))
    aioclient_mock.post(TOKEN_URL, exc=aiohttp.ClientConnectionError("down"))
    with pytest.raises(BticinoConnectionError):
        await auth.exchange_code(AUTH_CODE)
    aioclient_mock.clear_requests()
    aioclient_mock.post(TOKEN_URL, exc=TimeoutError())
    with pytest.raises(BticinoTimeoutError):
        await auth.refresh(REFRESH_TOKEN)


async def test_token_error_exposes_only_safe_identifiers(hass, aioclient_mock) -> None:
    aioclient_mock.post(
        TOKEN_URL,
        status=400,
        json={
            "error": "secret-in-error",
            "error_description": "AADB2C90085 secret-code user@example.test password",
        },
    )
    with pytest.raises(BticinoAuthError) as caught:
        await BticinoAuth(async_get_clientsession(hass)).exchange_code("private-code")
    message = str(caught.value)
    assert "AADB2C90085" in message
    assert "unknown_error" in message
    for secret in (
        "secret-in-error",
        "secret-code",
        "user@example.test",
        "password",
        "private-code",
    ):
        assert secret not in message


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
async def test_temporary_token_outage_is_not_expired_login(
    hass, aioclient_mock, status
) -> None:
    aioclient_mock.post(
        TOKEN_URL, status=status, text="<html>private gateway error</html>"
    )
    with pytest.raises(BticinoConnectionError, match=str(status)) as caught:
        await BticinoAuth(async_get_clientsession(hass)).refresh(REFRESH_TOKEN)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("error", ["server_error", "temporarily_unavailable"])
async def test_transient_oauth_error_is_retriable(hass, aioclient_mock, error) -> None:
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": error})
    with pytest.raises(BticinoConnectionError):
        await BticinoAuth(async_get_clientsession(hass)).refresh(REFRESH_TOKEN)


@pytest.mark.parametrize("error", [["invalid_grant"], {"message": "private"}, None])
async def test_malformed_oauth_error_remains_safe(hass, aioclient_mock, error) -> None:
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": error})
    with pytest.raises(BticinoAuthError, match="unknown_error"):
        await BticinoAuth(async_get_clientsession(hass)).exchange_code("private-code")
