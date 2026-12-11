"""The guided login page: who may use it, and what it passes on.

The page is a small reverse proxy in front of the official BTicino login
site. The tests talk to it over real HTTP on the loopback interface; the
login site behind it is the HTTP mock of Home Assistant. The cookies and the
headers used below are the ones the real site sent on the 11th of December
2026, when the page was checked against it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import re
import socket
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
from homeassistant import setup
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import NoURLAvailableError
from multidict import CIMultiDict
import pytest
from yarl import URL

from custom_components.bticino_easykit.const import (
    B2C_CALLBACK_PATH,
    B2C_LOGIN_COOKIE,
    B2C_LOGIN_VALID_MINUTES,
)
from custom_components.bticino_easykit.login import (
    LOGIN_VALID_SECONDS,
    GuidedLogin,
    GuidedLoginError,
    GuidedLoginManager,
    _page,
    rewrite_set_cookie,
    strip_login_cookie,
)
from custom_components.bticino_easykit.protocol.const import (
    B2C_BASE_DOMAIN,
    B2C_TENANT,
)

UPSTREAM = f"https://{B2C_BASE_DOMAIN}"
TENANT = f"/{B2C_TENANT}/"
AUTHORIZE = f"{TENANT}oauth2/v2.0/authorize"
API = f"{TENANT}B2C_1_DoorEliot-DIY-SignUporSignIn/api/CombinedSigninAndSignup"
CONFIRMED = f"{API}/confirmed?csrf_token=abc"
EVERYTHING_ON_THE_LOGIN_SITE = re.compile(rf"{re.escape(UPSTREAM)}/.*")

# As sent by the login site (values shortened).
CSRF_COOKIE = (
    "x-ms-cpim-csrf=dnFjT201QWJ4NjJvMQ==; domain=eliotclouduamprd.b2clogin.com;"
    " path=/; SameSite=None; secure; HttpOnly"
)
TRANS_COOKIE = (
    "x-ms-cpim-trans=eyJUX0RJQyI6W119; domain=eliotclouduamprd.b2clogin.com;"
    " path=/; SameSite=None; secure; HttpOnly"
)
LOGIN_PAGE = "<!doctype html><html><body>Sign in</body></html>"
HTML = {"Content-Type": "text/html; charset=utf-8"}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def manager(
    hass: HomeAssistant, socket_enabled: None
) -> AsyncIterator[GuidedLoginManager]:
    """The manager of the login pages, with the callback page of Home Assistant."""
    assert await setup.async_setup_component(hass, "http", {})
    yield GuidedLoginManager.async_get(hass)


@pytest.fixture
async def login(manager: GuidedLoginManager) -> AsyncIterator[GuidedLogin]:
    """A login page that is being served."""
    page = await manager.async_start(flow_id="flow-1", port=free_port())
    yield page
    await page.async_stop()


@pytest.fixture
async def browser(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    """The browser of the user: no knowledge of Home Assistant."""
    # No cookie jar: each test says exactly what a browser would send back.
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        yield session


@pytest.fixture
def login_site(aioclient_mock) -> list[tuple[str, Any, Any, Any]]:
    """The official login site: every request is recorded, the page is returned."""
    for method in ("get", "post"):
        aioclient_mock.request(
            method, EVERYTHING_ON_THE_LOGIN_SITE, text=LOGIN_PAGE, headers=HTML
        )
    return aioclient_mock.mock_calls


def link_of(page: GuidedLogin) -> str:
    """The link the user opens: path and query on the local page."""
    link = urlsplit(page.url)
    return f"{link.path}?{link.query}"


def state_of(page: GuidedLogin) -> str:
    return parse_qs(urlsplit(page.url).query)["state"][0]


def another_state(state: str) -> str:
    """A state that is surely not the one of this login."""
    return state[:-1] + ("1" if state[-1] == "0" else "0")


async def open_page(
    browser: aiohttp.ClientSession,
    page: GuidedLogin,
    path: str,
    method: str = "GET",
    **options: Any,
) -> tuple[aiohttp.ClientResponse, bytes]:
    """Open the local page like a browser that does not follow redirects."""
    async with browser.request(
        method, f"http://127.0.0.1:{page.port}{path}", allow_redirects=False, **options
    ) as response:
        return response, await response.read()


def cookies_of(response: aiohttp.ClientResponse) -> dict[str, str]:
    """The cookies a browser keeps after this answer."""
    kept: dict[str, str] = {}
    for header in response.headers.getall("Set-Cookie", []):
        name, _, value = header.split(";", 1)[0].partition("=")
        kept[name] = value
    return kept


def cookie_header(cookies: dict[str, str]) -> dict[str, str]:
    """The Cookie header a browser sends back for these cookies."""
    return {"Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items())}


async def first_visit(
    browser: aiohttp.ClientSession, page: GuidedLogin
) -> tuple[aiohttp.ClientResponse, dict[str, str]]:
    """Open the link; return the answer and the cookies the browser keeps."""
    response, body = await open_page(browser, page, link_of(page))
    assert response.status == 200 and body == LOGIN_PAGE.encode()
    return response, cookies_of(response)


# --- Pure functions -----------------------------------------------------------------


def test_cookies_of_the_login_site_are_made_to_work_on_the_local_page() -> None:
    """On plain HTTP a cookie marked Secure or bound to the domain is dropped."""
    assert rewrite_set_cookie(CSRF_COOKIE) == (
        "x-ms-cpim-csrf=dnFjT201QWJ4NjJvMQ==; path=/; HttpOnly"
    )
    assert rewrite_set_cookie(TRANS_COOKIE) == (
        "x-ms-cpim-trans=eyJUX0RJQyI6W119; path=/; HttpOnly"
    )
    # A cookie that needs no change.
    assert rewrite_set_cookie("x-ms-cpim-cache|abc_0=M1.2==; path=/") == (
        "x-ms-cpim-cache|abc_0=M1.2==; path=/"
    )


@pytest.mark.parametrize(
    ("sent", "forwarded"),
    [
        ("a=1; bticino_easykit_login=secret; b=2", "a=1; b=2"),
        ("bticino_easykit_login=secret", ""),
        ("bticino_easykit_login=secret; a=1", "a=1"),
        ("a=1; BTICINO_EASYKIT_LOGIN=secret", "a=1"),
        ("a=1; xbticino_easykit_login=1", "a=1; xbticino_easykit_login=1"),
        ("", ""),
    ],
)
def test_the_cookie_of_the_local_page_is_not_sent_to_bticino(
    sent: str, forwarded: str
) -> None:
    assert strip_login_cookie(sent) == forwarded


def test_the_page_lives_ten_minutes() -> None:
    assert LOGIN_VALID_SECONDS == B2C_LOGIN_VALID_MINUTES * 60 == 600


def test_the_last_pages_are_translated(hass: HomeAssistant) -> None:
    for language, title in (
        ("en", "Login complete"),
        ("es", "Inicio de sesión completado"),
        ("it", "Accesso completato"),
        ("de", "Login complete"),  # a language without a text: English
    ):
        hass.config.language = language
        response = _page(hass, "success")
        assert title in (response.text or "")
        assert response.headers["Cache-Control"] == "no-store"
    hass.config.language = "en"
    assert "Login not completed" in (_page(hass, "failed").text or "")
    assert "no longer valid" in (_page(hass, "expired").text or "")


# --- Who may use the page ----------------------------------------------------------


async def test_the_page_opens_only_for_its_link(
    browser: aiohttp.ClientSession, login: GuidedLogin, login_site: list
) -> None:
    """Without the state of this login nothing is served, nothing is asked."""
    state = state_of(login)
    for query in (
        "",
        "?state=",
        f"?state={'0' * 32}",
        f"?state={another_state(state)}",
    ):
        response, _body = await open_page(browser, login, AUTHORIZE + query)
        assert response.status == 404
    # Other sites are never served, not even with the right state, and there
    # is no climbing out of the tenant's folder with an encoded path.
    for path in (
        "/other/site",
        f"{TENANT}%2F..%2F..%2Fother",
        f"{TENANT}..%2Fother",
        f"{TENANT}%2e%2e/other",
        f"{TENANT}a//b",
    ):
        response, _body = await open_page(browser, login, f"{path}?state={state}")
        assert response.status == 404, path
    assert not login_site

    # The link of this login opens the page.
    response, cookies = await first_visit(browser, login)
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    assert response.headers["Cache-Control"] == "no-store"
    assert set(cookies) == {B2C_LOGIN_COOKIE}
    session = response.headers.getall("Set-Cookie")[0]
    assert session.startswith(f"{B2C_LOGIN_COOKIE}=")
    assert "HttpOnly" in session and "Secure" not in session  # the page is HTTP
    # The page asked the login site for the same address.
    method, url, data, _headers = login_site[0]
    assert method == "GET" and data is None
    assert url == URL(f"{UPSTREAM}{link_of(login)}")


async def test_after_the_link_the_cookie_of_the_page_is_the_key(
    browser: aiohttp.ClientSession, login: GuidedLogin, login_site: list
) -> None:
    """The page is not an open relay: later requests need its session cookie."""
    _response, cookies = await first_visit(browser, login)
    login_site.clear()
    query = "?csrf_token=abc&tx=xyz&p=B2C_1_DoorEliot-DIY-SignUporSignIn"

    # The browser sends the cookies of the login site and the one of the page.
    response, _body = await open_page(
        browser, login, API + query, headers=cookie_header(cookies)
    )
    assert response.status == 200
    assert len(login_site) == 1

    # Without the cookie of the page nothing more is served.
    foreign = {
        name: value for name, value in cookies.items() if name != B2C_LOGIN_COOKIE
    }
    for sent in ({}, foreign, {**cookies, B2C_LOGIN_COOKIE: "made-up"}):
        response, _body = await open_page(
            browser, login, API + query, headers=cookie_header(sent)
        )
        assert response.status == 404
    # Not even with a copy of the link: its state is spent.
    response, _body = await open_page(browser, login, link_of(login))
    assert response.status == 404
    assert len(login_site) == 1


# --- What reaches BTicino -----------------------------------------------------------


async def test_bticino_sees_its_own_site_not_the_local_page(
    browser: aiohttp.ClientSession, login: GuidedLogin, login_site: list
) -> None:
    """The user logs in on the real site: it must see a request of its own site."""
    _response, cookies = await first_visit(browser, login)
    login_site.clear()
    credentials = b'{"UserName":"someone@example.com","Password":"secret"}'
    query = "?csrf_token=abc&tx=xyz&p=B2C_1_DoorEliot-DIY-SignUporSignIn"
    response, _body = await open_page(
        browser,
        login,
        API + query,
        method="POST",
        data=credentials,
        headers={
            **cookie_header({**cookies, "x-ms-cpim-csrf": "dnFjT201QWJ4NjJvMQ=="}),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-TOKEN": "dnFjT201QWJ4NjJvMQ==",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Origin": f"http://127.0.0.1:{login.port}",
            "Referer": login.url,
            "User-Agent": "Mozilla/5.0 (iPhone) Safari",
        },
    )
    assert response.status == 200
    method, url, data, headers = login_site[0]
    assert method == "POST"
    assert url == URL(f"{UPSTREAM}{API}{query}")
    assert data == credentials  # the login itself, unchanged
    assert headers["Host"] == B2C_BASE_DOMAIN
    assert headers["User-Agent"] == "Mozilla/5.0"
    assert headers["Content-Type"] == "application/json"
    assert headers["X-CSRF-TOKEN"] == "dnFjT201QWJ4NjJvMQ=="
    # The local page is hidden: the site sees itself as origin and referrer.
    assert headers["Origin"] == UPSTREAM
    assert headers["Referer"] == f"{UPSTREAM}{link_of(login)}"
    # Only the cookies of the site go through, and only compressions that the
    # proxy can undo.
    assert headers["Cookie"] == "x-ms-cpim-csrf=dnFjT201QWJ4NjJvMQ=="
    assert "Accept-Encoding" not in headers


async def test_the_browser_gets_the_page_with_working_cookies(
    browser: aiohttp.ClientSession, login: GuidedLogin, aioclient_mock
) -> None:
    for method in ("get", "post"):
        aioclient_mock.request(
            method,
            EVERYTHING_ON_THE_LOGIN_SITE,
            text=LOGIN_PAGE,
            headers=CIMultiDict(
                [
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Cache-Control", "no-store, must-revalidate, no-cache"),
                    ("X-Frame-Options", "DENY"),
                    (
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    ),
                    ("Set-Cookie", CSRF_COOKIE),
                    ("Set-Cookie", TRANS_COOKIE),
                ]
            ),
        )
    response, body = await open_page(browser, login, link_of(login))
    assert response.status == 200 and body == LOGIN_PAGE.encode()
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    assert response.headers["X-Frame-Options"] == "DENY"
    # A rule of the HTTPS site is not passed on as a rule of Home Assistant.
    assert "Strict-Transport-Security" not in response.headers
    assert response.headers["Cache-Control"] == "no-store"
    session = cookies_of(response)[B2C_LOGIN_COOKIE]
    assert response.headers.getall("Set-Cookie") == [
        f"{B2C_LOGIN_COOKIE}={session}; Path=/; HttpOnly; SameSite=Lax",
        "x-ms-cpim-csrf=dnFjT201QWJ4NjJvMQ==; path=/; HttpOnly",
        "x-ms-cpim-trans=eyJUX0RJQyI6W119; path=/; HttpOnly",
    ]


@pytest.mark.parametrize(
    "problem", [aiohttp.ClientConnectionError("offline"), TimeoutError()]
)
async def test_when_bticino_cannot_be_reached_the_page_says_so(
    browser: aiohttp.ClientSession,
    login: GuidedLogin,
    aioclient_mock,
    problem: Exception,
) -> None:
    for method in ("get", "post"):
        aioclient_mock.request(method, EVERYTHING_ON_THE_LOGIN_SITE, exc=problem)
    response, body = await open_page(browser, login, link_of(login))
    assert response.status == 502
    assert body == b"BTicino is not reachable"


# --- The end of the login -------------------------------------------------------------


async def test_the_result_of_the_login_is_handed_to_home_assistant(
    hass: HomeAssistant,
    manager: GuidedLoginManager,
    browser: aiohttp.ClientSession,
    aioclient_mock,
) -> None:
    """The site sends the browser to the app: the page catches it."""
    hass.config.internal_url = "http://homeassistant.local:8123"
    page = await manager.async_start(flow_id="flow-1", port=free_port())
    try:
        state = state_of(page)
        for method in ("get", "post"):
            aioclient_mock.request(
                method,
                EVERYTHING_ON_THE_LOGIN_SITE,
                status=302,
                headers={
                    "Location": f"com.legrandgroup.diy://oauth2redirect?code=the-code&state={state}"
                },
            )
        response, _body = await open_page(browser, page, f"{CONFIRMED}&state={state}")
        assert response.status == 302
        assert response.headers["Location"] == (
            f"http://homeassistant.local:8123{B2C_CALLBACK_PATH}?token={page.token}"
        )
        assert page.code == "the-code" and page.error is None
    finally:
        await page.async_stop()


async def test_a_refused_login_is_reported(
    browser: aiohttp.ClientSession, login: GuidedLogin, aioclient_mock
) -> None:
    state = state_of(login)
    for method in ("get", "post"):
        aioclient_mock.request(
            method,
            EVERYTHING_ON_THE_LOGIN_SITE,
            status=302,
            headers={
                "Location": "com.legrandgroup.diy://oauth2redirect?error=access_denied"
                f"&state={state}"
            },
        )
    response, body = await open_page(browser, login, f"{CONFIRMED}&state={state}")
    assert response.status == 200
    assert "Login not completed" in body.decode()
    assert login.code is None
    assert login.error == "login_rejected"


async def test_the_result_of_another_login_is_not_taken(
    browser: aiohttp.ClientSession, login: GuidedLogin, aioclient_mock
) -> None:
    state = state_of(login)
    for method in ("get", "post"):
        aioclient_mock.request(
            method,
            EVERYTHING_ON_THE_LOGIN_SITE,
            status=302,
            headers={
                "Location": "com.legrandgroup.diy://oauth2redirect?code=someone-elses"
                f"&state={another_state(state)}"
            },
        )
    response, body = await open_page(browser, login, f"{CONFIRMED}&state={state}")
    assert response.status == 200
    assert "Login not completed" in body.decode()
    assert login.code is None
    assert login.error == "state_mismatch"


@pytest.mark.parametrize(
    ("location", "shown"),
    [
        # Inside the login site: the browser stays on the local page.
        (
            f"{UPSTREAM}{TENANT}oauth2/v2.0/authorize?p=other",
            f"{TENANT}oauth2/v2.0/authorize?p=other",
        ),
        (f"{TENANT}B2C_1_SignUp?x=1", f"{TENANT}B2C_1_SignUp?x=1"),
        # Anywhere else: left as it is, the browser goes there itself.
        ("https://www.bticino.com/en/", "https://www.bticino.com/en/"),
    ],
)
async def test_other_redirects_are_passed_on(
    browser: aiohttp.ClientSession,
    login: GuidedLogin,
    aioclient_mock,
    location: str,
    shown: str,
) -> None:
    for method in ("get", "post"):
        aioclient_mock.request(
            method,
            EVERYTHING_ON_THE_LOGIN_SITE,
            status=302,
            headers={"Location": location},
        )
    response, _body = await open_page(browser, login, link_of(login))
    assert response.status == 302
    assert response.headers["Location"] == shown
    assert login.code is None and login.error is None


# --- Life of a login page ------------------------------------------------------------


async def test_the_page_closes_itself_after_ten_minutes(
    hass: HomeAssistant,
    manager: GuidedLoginManager,
    browser: aiohttp.ClientSession,
    login: GuidedLogin,
    login_site: list,
) -> None:
    assert login.running
    _response, cookies = await first_visit(browser, login)

    # Ten minutes passed (the real timer is not waited for here).
    login._async_expired(None)
    await hass.async_block_till_done()
    assert not login.running
    assert list(manager.all()) == []  # nothing is kept about it
    login_site.clear()
    with pytest.raises(aiohttp.ClientConnectorError):
        await open_page(browser, login, link_of(login), headers=cookie_header(cookies))
    assert not login_site


async def test_a_page_past_its_time_answers_nothing(
    browser: aiohttp.ClientSession, login: GuidedLogin, login_site: list, monkeypatch
) -> None:
    """Even if the timer did not run yet, the link stops working."""
    late = SimpleNamespace(time=lambda: login._expires_at + 1)
    monkeypatch.setattr("custom_components.bticino_easykit.login.time", late)
    response, _body = await open_page(browser, login, link_of(login))
    assert response.status == 404
    assert not login_site
    assert time.time() < login._expires_at  # the clock of the rest is untouched


async def test_a_port_serves_one_login(
    manager: GuidedLoginManager, login: GuidedLogin
) -> None:
    with pytest.raises(GuidedLoginError):
        await manager.async_start(flow_id="flow-2", port=login.port)
    # The page that has the port keeps working, and nothing else was kept.
    assert login.running
    assert [page.flow_id for page in manager.all()] == ["flow-1"]


async def test_logins_do_not_know_each_other(
    manager: GuidedLoginManager,
    login: GuidedLogin,
    browser: aiohttp.ClientSession,
    login_site: list,
) -> None:
    other = await manager.async_start(flow_id="flow-2", port=free_port())
    try:
        assert other.token != login.token and other.state != login.state
        assert other.url != login.url
        # The state of one page does not open the other.
        response, _body = await open_page(
            browser, other, f"{AUTHORIZE}?state={login.state}"
        )
        assert response.status == 404
        # The cookie of one page does not open the other either.
        response, cookies = await first_visit(browser, login)
        response, _body = await open_page(
            browser, other, API, headers=cookie_header(cookies)
        )
        assert response.status == 404
    finally:
        await other.async_stop()
    # The one-time token gives its login once.
    assert manager.pop(login.token) is login
    assert manager.pop(login.token) is None


async def test_closing_a_page_frees_its_port(manager: GuidedLoginManager) -> None:
    port = free_port()
    page = await manager.async_start(flow_id="flow-1", port=port)
    await page.async_stop()
    again = await manager.async_start(flow_id="flow-1", port=port)
    assert again.port == port and again.running
    await again.async_stop()
    assert list(manager.all()) == []


async def test_stopping_twice_is_harmless(login: GuidedLogin) -> None:
    await login.async_stop()
    await login.async_stop()
    assert not login.running


# --- Where the browser is sent back ------------------------------------------------


@pytest.mark.parametrize(
    "configured",
    ["http://homeassistant.local:8123", "https://ha.example.org:8123"],
)
def test_the_browser_comes_back_to_the_address_of_home_assistant(
    hass: HomeAssistant, manager: GuidedLoginManager, configured: str
) -> None:
    hass.config.internal_url = configured
    assert manager._callback_base() == configured


def test_without_a_configured_address_the_local_one_is_used(
    hass: HomeAssistant, manager: GuidedLoginManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.config.internal_url = None
    hass.config.external_url = None

    def no_url(*_args: Any, **_kwargs: Any) -> str:
        raise NoURLAvailableError

    monkeypatch.setattr("custom_components.bticino_easykit.login.get_url", no_url)
    # The port is the one of Home Assistant, not a fixed 8123.
    assert manager._callback_base() == f"http://127.0.0.1:{hass.config.api.port}"
