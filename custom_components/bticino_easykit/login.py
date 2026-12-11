"""Guided login: the official BTicino login pages, served from Home Assistant.

Why this exists: the BTicino app is a public OAuth client whose only registered
redirect is the custom scheme ``com.legrandgroup.diy://oauth2redirect``, which only
the app itself can receive. The original library catches that redirect with a
local reverse proxy. This is the same proxy, reduced to what it needs:

* It only runs while a login is in progress, for ten minutes at most.
* The first request must carry the random ``state`` of the config flow; later
  requests must carry a session cookie issued after that check. Anything else
  gets a 404, so it is not an open relay.
* The upstream is fixed and its certificate is verified.
* When BTicino redirects to the custom scheme, the page sends the browser back
  to Home Assistant with a one-time token and the listener is closed.

The login page is served over plain HTTP on the local network, which is why the
manual method (the same official page, opened directly over HTTPS) is the default.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from http import HTTPStatus
import re
import secrets
import time
from typing import Any

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util.hass_dict import HassKey
from multidict import CIMultiDict

from .const import (
    B2C_CALLBACK_PATH,
    B2C_LOGIN_COOKIE,
    B2C_LOGIN_VALID_MINUTES,
    CONF_LOGIN_PORT,
    LOGGER,
)
from .protocol.auth import build_local_authorize_path, parse_redirect
from .protocol.const import B2C_BASE_DOMAIN, B2C_REDIRECT_URI, B2C_TENANT
from .protocol.net import primary_local_ip

B2C_UPSTREAM = f"https://{B2C_BASE_DOMAIN}"
LOGIN_VALID_SECONDS = B2C_LOGIN_VALID_MINUTES * 60
UPSTREAM_TIMEOUT = 30.0
MAX_BODY_BYTES = 64 * 1024
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_TENANT_PREFIX = "/" + B2C_TENANT + "/"
_REDIRECT_SCHEME = B2C_REDIRECT_URI.split("://", 1)[0].lower() + "://"

# Headers that belong to one connection and must not be relayed.
_DROP_REQUEST_HEADERS = {
    "host",
    # Home Assistant asks only for the compressions it can undo itself.
    "accept-encoding",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "te",
    "trailer",
    "proxy-authorization",
    "proxy-authenticate",
    "expect",
}
_DROP_RESPONSE_HEADERS = {
    "content-length",
    "content-encoding",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "te",
    "trailer",
    "set-cookie",
    "location",
    "proxy-authenticate",
    "proxy-authorization",
    "www-authenticate",
    # A rule of the HTTPS login domain, which does not apply to the local page.
    "strict-transport-security",
}
# The session cookie of the local page, inside the Cookie header of a request.
_LOGIN_COOKIE_RE = re.compile(rf"(?:^|;\s*){B2C_LOGIN_COOKIE}=[^;]*", re.IGNORECASE)


def strip_login_cookie(header: str) -> str:
    """Remove the cookie that opens the local page from what goes to BTicino."""
    return _LOGIN_COOKIE_RE.sub("", header).strip("; ")


# Cookie attributes that only make sense on the real HTTPS domain.
_COOKIE_ATTRIBUTE_RE = re.compile(
    r"^\s*(domain\s*=|secure\b|samesite\s*=|partitioned\b)", re.IGNORECASE
)

DATA_GUIDED_LOGIN: HassKey[GuidedLoginManager] = HassKey("bticino_easykit_guided_login")

_PAGE_TEXT = {
    "en": {
        "success": (
            "Login complete",
            "You can close this page and go back to Home Assistant.",
        ),
        "expired": (
            "Link no longer valid",
            "Close this page and start the login again in Home Assistant.",
        ),
        "failed": (
            "Login not completed",
            "Close this page and try again in Home Assistant.",
        ),
    },
    "es": {
        "success": (
            "Inicio de sesión completado",
            "Puedes cerrar esta página y volver a Home Assistant.",
        ),
        "expired": (
            "Enlace ya no válido",
            "Cierra esta página y vuelve a iniciar el acceso en Home Assistant.",
        ),
        "failed": (
            "Inicio de sesión no completado",
            "Cierra esta página e inténtalo de nuevo en Home Assistant.",
        ),
    },
    "it": {
        "success": (
            "Accesso completato",
            "Puoi chiudere questa pagina e tornare a Home Assistant.",
        ),
        "expired": (
            "Collegamento non più valido",
            "Chiudi questa pagina e rifai l'accesso in Home Assistant.",
        ),
        "failed": (
            "Accesso non completato",
            "Chiudi questa pagina e riprova in Home Assistant.",
        ),
    },
}


class GuidedLoginError(Exception):
    """The temporary login page could not be started."""


def rewrite_set_cookie(cookie: str) -> str:
    """Make a cookie of the HTTPS login domain work on the local page."""
    parts: list[str] = []
    for index, part in enumerate(cookie.split(";")):
        if index and (not part.strip() or _COOKIE_ATTRIBUTE_RE.match(part)):
            continue
        parts.append(part.strip() if index else part)
    return "; ".join(parts)


def _page(hass: HomeAssistant, kind: str) -> web.Response:
    title, text = _PAGE_TEXT.get(hass.config.language[:2], _PAGE_TEXT["en"])[kind]
    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#111827;color:#f3f4f6;"
        "display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center}"
        "main{max-width:28rem;padding:2rem;text-align:center}h1{font-size:1.25rem}</style>"
        f"</head><body><main><h1>{title}</h1><p>{text}</p></main></body></html>"
    )
    return web.Response(
        text=body, content_type="text/html", headers={"Cache-Control": "no-store"}
    )


class GuidedLogin:
    """One temporary login page, bound to one config flow."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        flow_id: str,
        state: str,
        token: str,
        callback_base: str,
        on_closed: Callable[[GuidedLogin], None] | None = None,
    ) -> None:
        """Create the login page; ``async_start`` opens the port."""
        self.hass = hass
        self.flow_id = flow_id
        self.state = state
        self.token = token
        self._callback_base = callback_base.rstrip("/")
        self._on_closed = on_closed
        self._session_cookie = secrets.token_urlsafe(24)
        self._state_spent = False
        self._runner: web.AppRunner | None = None
        self._expiry_cancel: Callable[[], None] | None = None
        self._expires_at = 0.0
        self.port = 0
        self.url = ""
        self.code: str | None = None
        self.error: str | None = None

    @property
    def running(self) -> bool:
        """Return whether the login page is being served."""
        return self._runner is not None

    async def async_start(self, port: int) -> None:
        """Serve the login page on the given TCP port of every interface."""
        app = web.Application(client_max_size=MAX_BODY_BYTES)
        app.router.add_route("*", "/{tail:.*}", self._handle_request)
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            # Every interface: the user's phone or laptop must reach the page.
            site = web.TCPSite(runner, host="0.0.0.0", port=port, shutdown_timeout=1)  # noqa: S104
            await site.start()
        except OSError as err:
            await runner.cleanup()
            raise GuidedLoginError(f"Port {port} is not available") from err
        self._runner = runner
        self._expires_at = time.time() + LOGIN_VALID_SECONDS
        local_ip = await asyncio.to_thread(primary_local_ip)
        self.port = port
        self.url = f"http://{local_ip}:{port}{build_local_authorize_path(self.state)}"
        self._expiry_cancel = async_call_later(
            self.hass, LOGIN_VALID_SECONDS, self._async_expired
        )
        LOGGER.debug("Guided login page listening on port %s", port)

    @callback
    def _async_expired(self, _now: Any) -> None:
        self.hass.async_create_task(self.async_stop(), eager_start=True)

    async def async_stop(self) -> None:
        """Close the port."""
        if self._expiry_cancel is not None:
            self._expiry_cancel()
            self._expiry_cancel = None
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
        if self._on_closed is not None:
            self._on_closed(self)

    def _allowed(self, request: web.Request) -> bool:
        cookie = request.cookies.get(B2C_LOGIN_COOKIE, "")
        if secrets.compare_digest(cookie.encode(), self._session_cookie.encode()):
            # The browser holds the cookie of the page: from here on the state
            # in the link is spent, so a copy of the link opens nothing.
            self._state_spent = True
            return True
        if self._state_spent:
            return False
        state = request.query.get("state", "")
        return secrets.compare_digest(state.encode(), self.state.encode())

    @staticmethod
    def _within_tenant(request: web.Request) -> bool:
        """Only the tenant's own paths are relayed, with no way to climb out."""
        if not request.path.lower().startswith(_TENANT_PREFIX.lower()):
            return False
        raw = request.raw_path.split("?", 1)[0].lower()
        if "%2f" in raw or "%2e" in raw or "\\" in raw:
            return False
        return all(
            segment not in ("", ".", "..")
            for segment in request.path.strip("/").split("/")
        )

    async def _handle_request(self, request: web.Request) -> web.StreamResponse:
        if self._runner is None or time.time() > self._expires_at:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        if not self._within_tenant(request):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        if not self._allowed(request):
            return web.Response(status=HTTPStatus.NOT_FOUND)

        session_cookie = (
            f"{B2C_LOGIN_COOKIE}={self._session_cookie}; Path=/; HttpOnly; SameSite=Lax"
        )
        if request.method == "OPTIONS":
            return web.Response(
                status=HTTPStatus.NO_CONTENT,
                headers={"Set-Cookie": session_cookie, "Cache-Control": "no-store"},
            )

        local_origin = f"http://{request.host}"
        headers: CIMultiDict[str] = CIMultiDict()
        for name, header_value in request.headers.items():
            if name.lower() in _DROP_REQUEST_HEADERS:
                continue
            forwarded = header_value
            if name.lower() in ("referer", "origin"):
                forwarded = header_value.replace(local_origin, B2C_UPSTREAM)
            headers[name] = forwarded
        if "Cookie" in headers:
            # The session of the local page is not BTicino's business.
            cookies = strip_login_cookie(headers["Cookie"])
            del headers["Cookie"]
            if cookies:
                headers["Cookie"] = cookies
        headers["Host"] = B2C_BASE_DOMAIN
        headers["User-Agent"] = "Mozilla/5.0"
        body = await request.read() if request.can_read_body else None

        try:
            async with async_get_clientsession(self.hass).request(
                request.method,
                f"{B2C_UPSTREAM}{request.rel_url}",
                headers=headers,
                data=body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=UPSTREAM_TIMEOUT),
            ) as upstream:
                return await self._relay(request, upstream, session_cookie)
        except (TimeoutError, aiohttp.ClientError) as err:
            LOGGER.warning("The BTicino login service could not be reached: %s", err)
            return web.Response(
                status=HTTPStatus.BAD_GATEWAY, text="BTicino is not reachable"
            )

    async def _relay(
        self,
        request: web.Request,
        upstream: aiohttp.ClientResponse,
        session_cookie: str,
    ) -> web.StreamResponse:
        out_headers: CIMultiDict[str] = CIMultiDict()
        out_headers["Set-Cookie"] = session_cookie
        out_headers["Cache-Control"] = "no-store"

        location = upstream.headers.get("Location")
        if upstream.status in REDIRECT_STATUSES and location:
            if location.lower().startswith(_REDIRECT_SCHEME):
                return self._complete(location)
            if location.startswith(B2C_UPSTREAM):
                location = location[len(B2C_UPSTREAM) :]
            out_headers["Location"] = location

        for cookie in upstream.headers.getall("Set-Cookie", []):
            out_headers.add("Set-Cookie", rewrite_set_cookie(cookie))
        for name, value in upstream.headers.items():
            if name.lower() not in _DROP_RESPONSE_HEADERS:
                out_headers.add(name, value)

        if upstream.status not in REDIRECT_STATUSES and request.method != "HEAD":
            out = web.StreamResponse(status=upstream.status, headers=out_headers)
            await out.prepare(request)
            try:
                async for chunk in upstream.content.iter_any():
                    await out.write(chunk)
            except (ConnectionResetError, aiohttp.ClientError):
                return out
            await out.write_eof()
            return out
        return web.Response(status=upstream.status, headers=out_headers)

    def _complete(self, location: str) -> web.Response:
        """BTicino sent the browser to the app scheme: take the code and go back."""
        result = parse_redirect(location)
        if result is None or not result.code:
            # No code came back: the login was refused or cancelled.
            self.error = "login_rejected"
            return _page(self.hass, "failed")
        if result.state != self.state:
            self.error = "state_mismatch"
            return _page(self.hass, "failed")
        self.code = result.code
        return web.HTTPFound(
            f"{self._callback_base}{B2C_CALLBACK_PATH}?token={self.token}"
        )


class _LoginCallbackView(HomeAssistantView):
    """Receives the browser after the guided login and resumes the config flow.

    It has no login (the browser arrives from another port), so it only accepts
    the one-time token that the login page handed out for one specific flow.
    """

    requires_auth = False
    url = B2C_CALLBACK_PATH
    name = "api:bticino_easykit:login_callback"

    def __init__(self, manager: GuidedLoginManager) -> None:
        """Keep the manager that knows the pending logins."""
        self._manager = manager

    async def get(self, request: web.Request) -> web.Response:
        """Resume the flow the token belongs to."""
        hass = request.app["hass"]
        login = self._manager.pop(request.query.get("token", ""))
        if login is None:
            return _page(hass, "expired")
        code = login.code
        await login.async_stop()
        if code is None:
            return _page(hass, "failed")
        try:
            await hass.config_entries.flow.async_configure(
                flow_id=login.flow_id, user_input={CONF_LOGIN_PORT: login.port}
            )
        except UnknownFlow:
            return _page(hass, "expired")
        return _page(hass, "success")


class GuidedLoginManager:
    """Keeps the pending guided logins and the callback view."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Register the callback view once."""
        self._hass = hass
        self._logins: dict[str, GuidedLogin] = {}
        hass.http.register_view(_LoginCallbackView(self))

    @classmethod
    def async_get(cls, hass: HomeAssistant) -> GuidedLoginManager:
        """Return the manager, creating it on first use."""
        if (manager := hass.data.get(DATA_GUIDED_LOGIN)) is None:
            manager = hass.data[DATA_GUIDED_LOGIN] = cls(hass)
        return manager

    def _callback_base(self) -> str:
        """Return the address of Home Assistant on the local network."""
        hass = self._hass
        try:
            return get_url(
                hass, allow_external=False, allow_cloud=False, require_ssl=False
            )
        except NoURLAvailableError:
            # No address of Home Assistant is known: its own address and port.
            return f"http://{primary_local_ip()}:{hass.config.api.port}"

    async def async_start(self, *, flow_id: str, port: int) -> GuidedLogin:
        """Start a login page for a config flow."""
        login = GuidedLogin(
            self._hass,
            flow_id=flow_id,
            state=secrets.token_hex(16),
            token=secrets.token_hex(16),
            callback_base=self._callback_base(),
            on_closed=self._forget,
        )
        await login.async_start(port)
        self._logins[login.token] = login
        return login

    @callback
    def _forget(self, login: GuidedLogin) -> None:
        """Drop a login page that closed, so nothing is kept about it."""
        self._logins.pop(login.token, None)

    def pop(self, token: str) -> GuidedLogin | None:
        """Return the login of a one-time token, and forget it."""
        return self._logins.pop(token, None)

    def all(self) -> Iterable[GuidedLogin]:
        """Return the pending logins."""
        return self._logins.values()
