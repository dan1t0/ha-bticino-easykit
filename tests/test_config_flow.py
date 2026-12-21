"""Config flow and options flow."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import json
from pathlib import Path
import re
import socket
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from homeassistant import config_entries, setup
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_easykit.const import (
    CONF_CAMERA_ID,
    CONF_CLIENT_CERTIFICATE,
    CONF_LOCKS,
    CONF_LOGIN_PORT,
    CONF_PLANT,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    CONF_PRIVATE_KEY,
    CONF_REDIRECT_URL,
    CONF_SIP_ACCOUNT,
    CONF_SIP_CLIENT_ID,
    CONF_SIP_PASSWORD,
    CONF_SIP_URI,
    CONF_TOKEN,
    DOMAIN,
    LOGIN_METHOD_GUIDED,
    LOGIN_METHOD_MANUAL,
)
from custom_components.bticino_easykit.login import (
    DATA_GUIDED_LOGIN,
    GuidedLoginManager,
)
from custom_components.bticino_easykit.protocol import BticinoApiClient, build_csr_der
from custom_components.bticino_easykit.protocol.auth import TOKEN_URL
from custom_components.bticino_easykit.protocol.const import API_BASE_URL
from tests.conftest import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CAMERA_ID,
    CLIENT_ID,
    GATEWAY_ID,
    LOCK_DOOR_ID,
    LOCK_GATE_ID,
    NEW_ACCESS_TOKEN,
    OWNER_EMAIL,
    OWNER_ID,
    PLANT_ID,
    PLANT_NAME,
    REFRESH_TOKEN,
    SIP_DOMAIN,
    SIP_PASSWORD,
    SIP_URI,
    add_entry,
    eventually,
    make_certificate,
    plant_modules,
)

PLANT_2_ID = "22222222-3333-4444-8555-666666666666"
PLANT_2_GATEWAY = "33333333-4444-4555-8666-777777777777"
PLANT_2_PANEL = "44444444-5555-4666-8777-888888888888"
ENGLISH: Final[dict[str, Any]] = json.loads(
    (
        Path(__file__).parent.parent
        / "custom_components/bticino_easykit/translations/en.json"
    ).read_text()
)["config"]
PLANT_2_NAME = "Holiday house"
TOKENS = {
    "access_token": ACCESS_TOKEN,
    "refresh_token": REFRESH_TOKEN,
    "expires_in": 3600,
}
SIP_ACCOUNT = {
    "sipId": "sip-1",
    "sipUri": SIP_URI,
    "clientId": "1234567890123456789012",
    "clientName": "Home Assistant",
    "username": OWNER_ID,
    "userOid": OWNER_ID,
    "sipPassword": SIP_PASSWORD,
    "appId": CLIENT_ID,
}
API = API_BASE_URL
PLANTS = f"{API}/servicecatalog/api/v3.0/plants"
MODULES = f"{API}/servicecatalog/api/v3.0/modules"
SIP_ACCOUNTS = f"{API}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccounts"
SIP_ACCOUNT_URL = f"{API}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccount"
CERTS = f"{API}/certificate/api/v1.0/ca/information/clientCerts"


def _cert_b64(pem: str) -> str:
    der = x509.load_pem_x509_certificate(pem.encode()).public_bytes(
        serialization.Encoding.DER
    )
    return base64.b64encode(der).decode()


class FakeBticino:
    """Answers of the BTicino service during a config flow."""

    def __init__(self, aioclient_mock, monkeypatch) -> None:
        self.mock = aioclient_mock
        self.cert_pem, self.key_pem = make_certificate(days=365)
        # The service "signs" exactly the key the flow generates.
        monkeypatch.setattr(
            "custom_components.bticino_easykit.config_flow.generate_key_and_csr",
            lambda **kwargs: (
                self.key_pem,
                build_csr_der(self.key_pem, **kwargs),
            ),
        )
        # What was sent to the service, by path (the HTTP mock keeps only data=).
        self.bodies: dict[str, list[dict[str, Any]]] = {}
        original_post = BticinoApiClient._post

        async def spy_post(client, path, json_body):
            self.bodies.setdefault(path, []).append(json_body)
            return await original_post(client, path, json_body)

        monkeypatch.setattr(BticinoApiClient, "_post", spy_post)
        self.plants: list[dict[str, Any]] = [{"id": PLANT_ID, "name": PLANT_NAME}]
        self.modules: list[dict[str, Any]] = plant_modules()
        self.sip_accounts: list[dict[str, Any]] = []
        self.answer()

    def answer(
        self,
        *,
        token_status: int = 200,
        token_error: Exception | None = None,
        sip_status: int = 200,
        cert_status: int = 200,
        plant_status: int = 200,
    ) -> None:
        """Register every endpoint with the current behavior."""
        self.mock.clear_requests()
        self.mock.post(TOKEN_URL, json=TOKENS, status=token_status, exc=token_error)
        self.mock.get(PLANTS, json=self.plants)
        self.mock.get(MODULES, json=self.modules)
        gateways = {
            module["id"] for module in self.modules if module.get("device") == "gateway"
        }
        for gateway in gateways:
            self.mock.get(
                f"{API}/vde/sip/v1.0/devices/{gateway}/sipaccounts",
                json=self.sip_accounts,
            )
            self.mock.post(
                f"{API}/vde/sip/v1.0/devices/{gateway}/sipaccount",
                json=SIP_ACCOUNT,
                status=sip_status,
            )
        self.mock.post(
            CERTS,
            json={"receiver": "x", "cert": _cert_b64(self.cert_pem)},
            status=cert_status,
        )
        for plant in self.plants:
            self.mock.get(
                f"{PLANTS}/{plant['id']}",
                json={
                    "plant": {
                        "id": plant["id"],
                        "name": plant["name"],
                        "ownerId": OWNER_ID,
                        "ownerEmail": OWNER_EMAIL,
                        "type": "plantType",
                        "country": "IT",
                    }
                },
                status=plant_status,
            )

    def urls(self, method: str) -> list[str]:
        """The URLs asked with that method."""
        return [
            str(url)
            for asked, url, _data, _headers in self.mock.mock_calls
            if asked == method
        ]


@pytest.fixture
def fake_bticino(aioclient_mock, monkeypatch, socket_enabled: None) -> FakeBticino:
    """Answer like the BTicino service, without any network."""
    return FakeBticino(aioclient_mock, monkeypatch)


async def start_flow(hass: HomeAssistant, **kwargs: Any) -> FlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, **kwargs
    )


async def choose(hass: HomeAssistant, flow_id: str, method: str) -> FlowResult:
    """Pick a login method in the menu."""
    return await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": method}
    )


def state_of(login_url: str) -> str:
    return parse_qs(urlsplit(login_url).query)["state"][0]


def redirect_after_login(
    login_url: str, *, code: str = AUTH_CODE, state: str | None = None
) -> str:
    """What the browser shows after the login on the BTicino page."""
    return (
        f"com.legrandgroup.diy://oauth2redirect?code={code}"
        f"&state={state if state is not None else state_of(login_url)}"
    )


async def finish_registration(hass: HomeAssistant, flow_id: str) -> FlowResult:
    """Wait for the registration task and continue."""
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    return await hass.config_entries.flow.async_configure(flow_id)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# --- The menu ------------------------------------------------------------------------


async def test_user_step_is_a_menu(hass: HomeAssistant) -> None:
    result = await start_flow(hass)
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == [LOGIN_METHOD_MANUAL, LOGIN_METHOD_GUIDED]
    hass.config_entries.flow.async_abort(result["flow_id"])


# --- Manual login ----------------------------------------------------------------------


async def test_manual_login_and_registration(hass: HomeAssistant, fake_bticino) -> None:
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "manual"
    login_url = result["description_placeholders"]["login_url"]
    # The link is the official login page, with the state of this flow.
    assert login_url.startswith(
        "https://eliotclouduamprd.b2clogin.com/EliotClouduamprd.onmicrosoft.com/oauth2/v2.0/authorize?"
    )
    assert f"client_id={CLIENT_ID}" in login_url
    assert "redirect_uri=com.legrandgroup.diy%3A%2F%2Foauth2redirect" in login_url
    assert "p=B2C_1_DoorEliot-DIY-SignUporSignIn" in login_url
    assert set(result["data_schema"].schema) == {CONF_REDIRECT_URL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REDIRECT_URL: redirect_after_login(login_url)}
    )
    # Home Assistant registers itself on the plant: a progress step.
    assert result["type"] == FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "register"
    result = await finish_registration(hass, result["flow_id"])

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == PLANT_NAME
    data = result["data"]
    assert result["result"].unique_id == PLANT_ID
    assert data[CONF_PLANT_ID] == PLANT_ID
    assert data[CONF_PLANT_NAME] == PLANT_NAME
    assert data[CONF_CAMERA_ID] == CAMERA_ID  # not the indoor monitor
    assert data[CONF_LOCKS] == [
        {"id": LOCK_GATE_ID, "name": "Cancello"},
        {"id": LOCK_DOOR_ID, "name": "Porta"},
    ]
    # A new numeric SIP client id was generated for this Home Assistant.
    assert data[CONF_SIP_CLIENT_ID].isdigit()
    assert len(data[CONF_SIP_CLIENT_ID]) in (21, 22, 23)
    assert data[CONF_SIP_ACCOUNT] == {
        CONF_SIP_URI: SIP_URI,
        CONF_SIP_PASSWORD: SIP_PASSWORD,
    }
    assert data[CONF_TOKEN] == {
        "access_token": ACCESS_TOKEN,
        "refresh_token": REFRESH_TOKEN,
        "expires_at": data[CONF_TOKEN]["expires_at"],
        "token_type": "Bearer",
    }
    assert data[CONF_CLIENT_CERTIFICATE] == fake_bticino.cert_pem
    assert data[CONF_PRIVATE_KEY] == fake_bticino.key_pem

    # What went over the wire: the login, the discovery, one SIP account,
    # the plant, and one certificate request.
    assert fake_bticino.urls("POST") == [TOKEN_URL, SIP_ACCOUNT_URL, CERTS]
    sip_body = fake_bticino.bodies[f"/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccount"][0]
    assert sip_body == {
        "clientId": data[CONF_SIP_CLIENT_ID],
        "clientName": "Home Assistant",
        "sipUri": f"{OWNER_ID}_{data[CONF_SIP_CLIENT_ID]}@{SIP_DOMAIN}",
    }
    cert_body = fake_bticino.bodies["/certificate/api/v1.0/ca/information/clientCerts"][
        0
    ]
    assert cert_body["template"] == "sipuser-DIY"
    assert cert_body["sender"] == {
        "addressType": "addressLocation",
        "plant": {
            "_gatewayDbIdx": -1,
            "country": "IT",
            "dbIdx": -1,
            "id": PLANT_ID,
            "name": PLANT_NAME,
            "ownerEmail": OWNER_EMAIL,
            "ownerId": OWNER_ID,
            "type": "plantType",
        },
        "system": "information",
    }
    assert base64.b64decode(cert_body["csr"])[:2] == b"0\x82"  # a DER CSR


async def test_only_one_config_entry_per_plant(
    hass: HomeAssistant, fake_bticino
) -> None:
    entry = add_entry(hass)
    result = await start_flow(hass)
    result = await choose(hass, result["flow_id"], LOGIN_METHOD_MANUAL)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


def login_url_of(result: FlowResult) -> str:
    return result["description_placeholders"]["login_url"]


async def test_several_door_entry_systems_ask_which_one(
    hass: HomeAssistant, fake_bticino
) -> None:
    fake_bticino.plants.append({"id": PLANT_2_ID, "name": PLANT_2_NAME})
    fake_bticino.modules += [
        {"id": PLANT_2_ID, "plantId": PLANT_2_ID, "device": "plant"},
        {
            "id": "33333333-4444-4555-8666-777777777777",
            "plantId": PLANT_2_ID,
            "device": "gateway",
        },
        {
            "id": "44444444-5555-4666-8777-888888888888",
            "plantId": PLANT_2_ID,
            "device": "audioVideoTerminal",
            "deviceType": "EU",
        },
    ]
    fake_bticino.answer()
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "plant"
    selector = result["data_schema"].schema[CONF_PLANT]
    assert [option["value"] for option in selector.config["options"]] == [
        PLANT_ID,
        PLANT_2_ID,
    ]
    # The user picks the second one.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PLANT: PLANT_2_ID}
    )
    assert result["type"] == FlowResultType.SHOW_PROGRESS
    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == PLANT_2_NAME
    assert result["data"][CONF_PLANT_ID] == PLANT_2_ID


async def test_account_without_door_entry_system(
    hass: HomeAssistant, fake_bticino
) -> None:
    fake_bticino.modules = [
        {"id": PLANT_ID, "plantId": PLANT_ID, "device": "plant"},
        {"id": GATEWAY_ID, "plantId": PLANT_ID, "device": "gateway"},  # no panel
    ]
    fake_bticino.answer()
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "no_plants"
    assert not fake_bticino.urls("POST")[1:]  # nothing was registered


async def test_an_existing_home_assistant_sip_account_is_reused(
    hass: HomeAssistant, fake_bticino
) -> None:
    """A second set-up does not add a second "Home Assistant" in the app."""
    fake_bticino.sip_accounts = [
        {
            **SIP_ACCOUNT,
            "sipUri": SIP_URI + "?old",
            "clientId": "9999999999999999999999",
            "sipPassword": "the-old-one",
        }
    ]
    fake_bticino.answer()
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SIP_CLIENT_ID] == "9999999999999999999999"
    assert result["data"][CONF_SIP_ACCOUNT]["sip_password"] == "the-old-one"
    assert fake_bticino.urls("POST") == [TOKEN_URL, CERTS]  # no new SIP account


@pytest.mark.parametrize(
    ("pasted", "error"),
    [
        ("", "invalid_redirect_url"),
        ("this is not an address", "invalid_redirect_url"),
        ("https://eliotclouduamprd.b2clogin.com/login", "invalid_redirect_url"),
        # BTicino refused the login.
        (
            "com.legrandgroup.diy://oauth2redirect?error=access_denied&state=x",
            "login_rejected",
        ),
    ],
)
async def test_wrong_address_after_login_shows_the_form_again(
    hass: HomeAssistant, fake_bticino, pasted: str, error: str
) -> None:
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REDIRECT_URL: pasted}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert not fake_bticino.urls("POST")


async def test_address_of_another_login_attempt_is_refused(
    hass: HomeAssistant, fake_bticino
) -> None:
    """A code that did not come from this dialog's link is not accepted."""
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_REDIRECT_URL: redirect_after_login(
                login_url_of(result), state="00000000000000000000000000000000"
            )
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "state_mismatch"}
    assert not fake_bticino.urls("POST")


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"token_status": 400}, "invalid_auth"),
        ({"token_status": 503}, "cannot_connect"),
        ({"token_status": 429}, "cannot_connect"),
        ({"token_error": aiohttp.ClientConnectionError("offline")}, "cannot_connect"),
        ({"token_error": TimeoutError()}, "cannot_connect"),
    ],
)
async def test_login_service_problems(
    hass: HomeAssistant, fake_bticino, kwargs: dict[str, Any], error: str
) -> None:
    fake_bticino.answer(**kwargs)
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_registration_failure_is_explained(
    hass: HomeAssistant, fake_bticino
) -> None:
    fake_bticino.answer(cert_status=500)
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "registration_failed"
    assert "500" in result["description_placeholders"]["error"]
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_nothing_is_registered_before_the_login(
    hass: HomeAssistant, fake_bticino
) -> None:
    await start_flow(hass)
    await choose(hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL)
    assert not fake_bticino.mock.mock_calls


# --- Guided login ------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def login_port(monkeypatch, socket_enabled: None) -> int:
    """A free port for the guided login page, used as the default.

    The real default (8099) may be in use on the machine that runs the tests.
    """
    port = free_port()
    monkeypatch.setattr(
        "custom_components.bticino_easykit.config_flow.DEFAULT_LOGIN_PORT", port
    )
    return port


async def start_guided(hass: HomeAssistant) -> tuple[FlowResult, GuidedLoginManager]:
    """Choose the guided login: a page is being served and the form shows its link."""
    assert await setup.async_setup_component(hass, "http", {})
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_GUIDED
    )
    manager: GuidedLoginManager = hass.data[DATA_GUIDED_LOGIN]
    [page] = list(manager.all())
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "guided"
    assert login_url_of(result) == page.url and page.running
    return result, manager


def submit(hass: HomeAssistant, result: FlowResult, page) -> FlowResult:
    """Press "Next" in the dialog while the page is the one of ``page``."""
    return hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LOGIN_PORT: page.port}
    )


async def test_guided_login_completes_by_itself(
    hass: HomeAssistant,
    fake_bticino,
    aiohttp_client,
    socket_enabled: None,
    login_port: int,
) -> None:
    result, manager = await start_guided(hass)
    login_url = login_url_of(result)
    assert login_url.startswith(
        f"http://127.0.0.1:{login_port}/EliotClouduamprd.onmicrosoft.com/"
        "oauth2/v2.0/authorize?"
    )
    assert f"state={state_of(login_url)}" in login_url
    assert result["description_placeholders"]["valid_minutes"] == "10"
    [page] = list(manager.all())
    token = page.token

    # Nothing happened yet: Home Assistant waits for the user.
    result = await submit(hass, result, page)
    assert result["errors"] == {"base": "login_not_completed"}
    assert login_url_of(result) == login_url  # the link stays the same

    # The user logs in on the local page, which catches the redirect...
    page.code = AUTH_CODE
    # ... and sends the browser back to Home Assistant.
    client = await aiohttp_client(hass.http.app)
    response = await client.get(f"/api/bticino_easykit/login/callback?token={token}")
    assert response.status == 200
    assert "Login complete" in await response.text()
    await hass.async_block_till_done()
    # The page is closed, and the token works only once.
    assert not page.running
    response = await client.get(f"/api/bticino_easykit/login/callback?token={token}")
    assert "no longer valid" in await response.text()

    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN]["access_token"] == ACCESS_TOKEN
    assert fake_bticino.urls("POST")[0] == TOKEN_URL
    assert list(manager.all()) == []


async def test_guided_login_refused_by_bticino_gives_a_new_link(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    result, manager = await start_guided(hass)
    [page] = list(manager.all())
    # The login site came back to the page without a code: the page shows
    # "Login not completed" and keeps the reason.
    page.error = "login_rejected"

    # The dialog says the login was refused, and offers a new link: the old one
    # cannot be used anymore.
    result = await submit(hass, result, page)
    assert result["errors"] == {"base": "login_rejected"}
    assert not fake_bticino.urls("POST")  # no code, nothing to exchange
    assert not page.running
    [new_page] = list(manager.all())
    assert new_page is not page and new_page.running
    assert login_url_of(result) == new_page.url
    assert state_of(new_page.url) != page.state
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert list(manager.all()) == []


async def test_the_callback_page_of_a_login_without_result_says_so(
    hass: HomeAssistant, fake_bticino, aiohttp_client, socket_enabled: None
) -> None:
    """Whoever reaches the callback page of a login that has no result is told."""
    result, manager = await start_guided(hass)
    [page] = list(manager.all())
    client = await aiohttp_client(hass.http.app)
    response = await client.get(
        f"/api/bticino_easykit/login/callback?token={page.token}"
    )
    assert response.status == 200
    assert "Login not completed" in await response.text()
    await hass.async_block_till_done()
    assert not page.running
    assert list(manager.all()) == []
    assert not fake_bticino.urls("POST")
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_an_expired_link_is_replaced(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    result, manager = await start_guided(hass)
    [page] = list(manager.all())
    page._async_expired(None)  # ten minutes passed
    await hass.async_block_till_done()

    result = await submit(hass, result, page)
    assert result["errors"] == {"base": "login_expired"}
    [new_page] = list(manager.all())
    assert new_page.running and login_url_of(result) == new_page.url
    assert not fake_bticino.urls("POST")
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert list(manager.all()) == []


async def test_a_code_that_bticino_refuses_means_a_new_login(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    """A code is used once: if it is refused, the same page cannot help anymore."""
    result, manager = await start_guided(hass)
    [page] = list(manager.all())
    page.code = AUTH_CODE
    fake_bticino.answer(token_status=400)

    result = await submit(hass, result, page)
    assert result["errors"] == {"base": "invalid_auth"}
    [new_page] = list(manager.all())
    assert new_page is not page and new_page.running
    assert new_page.code is None
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert list(manager.all()) == []


async def test_a_network_problem_lets_the_same_login_be_retried(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    """The code was not consumed: it is kept until Home Assistant is back online."""
    result, manager = await start_guided(hass)
    [page] = list(manager.all())
    page.code = AUTH_CODE
    fake_bticino.answer(token_error=aiohttp.ClientConnectionError("offline"))

    result = await submit(hass, result, page)
    assert result["errors"] == {"base": "cannot_connect"}
    assert [listed for listed in manager.all()] == [page]  # nothing was replaced
    assert page.code == AUTH_CODE

    fake_bticino.answer()
    result = await submit(hass, result, page)
    assert result["type"] == FlowResultType.SHOW_PROGRESS
    assert fake_bticino.urls("POST")[0] == TOKEN_URL
    result = await finish_registration(hass, result["flow_id"])
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert list(manager.all()) == []


async def test_closing_the_dialog_closes_the_login_page(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    """The page is not left open on the network until the user is back."""
    result, manager = await start_guided(hass)
    [page] = list(manager.all())

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert not page.running
    assert list(manager.all()) == []
    # The port is free again.
    again = await manager.async_start(flow_id="other", port=page.port)
    assert again.running
    await again.async_stop()


async def test_guided_login_port_in_use(
    hass: HomeAssistant, fake_bticino, socket_enabled: None, login_port: int
) -> None:
    result, manager = await start_guided(hass)
    taken = socket.socket()
    taken.bind(("0.0.0.0", 0))  # noqa: S104 - what the login page binds
    taken.listen(1)
    port = taken.getsockname()[1]
    try:
        # The default port is free; ask for the one that is taken.
        assert result["errors"] == {}
        assert login_port_of(result) == login_port
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOGIN_PORT: port}
        )
        assert result["type"] == FlowResultType.FORM
        assert result["errors"] == {"base": "port_in_use"}
        assert login_url_of(result) == ""
        assert list(manager.all()) == []  # the page of the other port was closed
        # Another port works, and the link changes with it.
        free = free_port()
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOGIN_PORT: free}
        )
        assert result["errors"] == {}
        assert login_port_of(result) == free
        hass.config_entries.flow.async_abort(result["flow_id"])
        await hass.async_block_till_done()
        assert list(manager.all()) == []
    finally:
        taken.close()


def login_port_of(result: FlowResult) -> int:
    return int(urlsplit(login_url_of(result)).port or 80)


async def test_callback_without_a_login_is_rejected(
    hass: HomeAssistant, aiohttp_client, socket_enabled: None
) -> None:
    assert await setup.async_setup_component(hass, "http", {})
    GuidedLoginManager.async_get(hass)  # registers the callback page
    client = await aiohttp_client(hass.http.app)
    response = await client.get("/api/bticino_easykit/login/callback?token=whatever")
    assert response.status == 200
    assert "no longer valid" in await response.text()
    response = await client.get("/api/bticino_easykit/login/callback")
    assert response.status == 200
    assert "no longer valid" in await response.text()


# --- Reauthentication -----------------------------------------------------------------------


async def start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> FlowResult:
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    return flows[0]


async def test_reauth_renews_the_login(
    hass: HomeAssistant, fake_bticino, sip_patch
) -> None:
    entry = add_entry(hass)
    fake_bticino.mock.clear_requests()
    fake_bticino.mock.post(TOKEN_URL, json={**TOKENS, "access_token": NEW_ACCESS_TOKEN})
    fake_bticino.mock.get(PLANTS, json=fake_bticino.plants)
    flow = await start_reauth(hass, entry)
    assert flow["step_id"] == "reauth" and flow["context"]["source"] == "reauth"
    result = await choose(hass, flow["flow_id"], LOGIN_METHOD_MANUAL)
    assert result["step_id"] == "reauth_manual"
    old_sip = entry.data[CONF_SIP_ACCOUNT]
    old_cert = entry.data[CONF_CLIENT_CERTIFICATE]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN]["access_token"] == NEW_ACCESS_TOKEN
    # Devices, the SIP account and the certificate are kept.
    assert entry.data[CONF_SIP_ACCOUNT] == old_sip
    assert entry.data[CONF_CLIENT_CERTIFICATE] == old_cert
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    # Nothing else was asked: only the login.
    assert fake_bticino.urls("POST") == [TOKEN_URL]
    # The entry was reloaded and works with the renewed login.
    await asyncio.wait_for(sip_patch.registered.wait(), 10)
    await eventually(lambda: entry.state is ConfigEntryState.LOADED)
    assert entry.runtime_data.connected
    assert await hass.config_entries.async_unload(entry.entry_id)
    # Let Home Assistant flush what it writes after an entry changes.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()


async def test_reauth_with_an_account_that_does_not_own_the_plant(
    hass: HomeAssistant, fake_bticino, sip_patch
) -> None:
    entry = add_entry(hass)
    # The account used this time has another door entry system.
    fake_bticino.plants = [{"id": PLANT_2_ID, "name": PLANT_2_NAME}]
    fake_bticino.answer()
    flow = await start_reauth(hass, entry)
    result = await choose(hass, flow["flow_id"], LOGIN_METHOD_MANUAL)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "plant_not_accessible"
    assert entry.data[CONF_TOKEN]["access_token"] == ACCESS_TOKEN  # unchanged


# --- Options flow ------------------------------------------------------------------------------


async def test_options_flow(hass: HomeAssistant, started_entry) -> None:
    entry = started_entry[0]
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"
    schema = result["data_schema"].schema
    assert set(schema) == {
        "camera_index",
        "snapshot_on_ring",
        "ring_preview",
        "sip_ca_certificate",
    }
    assert schema["camera_index"].config["min"] == 1
    assert schema["camera_index"].config["max"] == 4
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"camera_index": 2, "snapshot_on_ring": False, "ring_preview": True},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "camera_index": 2,
        "snapshot_on_ring": False,
        "ring_preview": True,
    }
    # The entry was reloaded with the new options.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.camera_index == 2
    assert entry.runtime_data.snapshot_on_ring is False


async def test_options_reject_an_invalid_certificate(
    hass: HomeAssistant, started_entry
) -> None:
    entry = started_entry[0]
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "camera_index": 1,
            "snapshot_on_ring": True,
            "ring_preview": True,
            "sip_ca_certificate": "not a certificate",
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_certificate"}


async def test_options_accept_an_extra_ca(hass: HomeAssistant, started_entry) -> None:
    entry = started_entry[0]
    extra_ca, _key = make_certificate()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "camera_index": 1,
            "snapshot_on_ring": True,
            "ring_preview": True,
            "sip_ca_certificate": extra_ca,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["sip_ca_certificate"] == extra_ca.strip()
    await hass.async_block_till_done()
    assert entry.runtime_data.connected  # reloaded, and still registered


# --- The texts of the dialog --------------------------------------------------------------


def placeholders_used(step_id: str, kind: str = "step") -> set[str]:
    """The placeholders that the English text of a step, an abort or an error
    of a config flow uses."""
    node = ENGLISH[kind][step_id]
    # A step is a mapping (title, description); an abort or an error is a text.
    parts = (
        [node]
        if isinstance(node, str)
        else [node.get("title", ""), node.get("description", "")]
    )
    text = " ".join(part for part in parts if isinstance(part, str))
    return set(re.findall(r"\{(\w+)\}", text))


def check_text(
    hass: HomeAssistant, result: FlowResult, step_id: str, kind: str = "step"
) -> None:
    """The dialog gives its text exactly the placeholders the text uses."""
    if kind == "step":
        # A form or a menu; the list of flows in progress has no "type".
        assert result.get("type", FlowResultType.FORM) != FlowResultType.ABORT
        assert result["step_id"] == step_id
    else:
        assert result["type"] == FlowResultType.ABORT and result["reason"] == step_id
    given = set(result.get("description_placeholders") or {})
    # The name in the title of a reauthentication comes from Home Assistant
    # (the "title_placeholders" of the flow), not from the text of the step.
    if kind == "step":  # an aborted flow is gone
        context = hass.config_entries.flow.async_get(result["flow_id"])["context"]
        given -= set(context.get("title_placeholders") or {})
    assert placeholders_used(step_id, kind) == given, (step_id, given)


async def test_every_dialog_gives_its_text_the_placeholders_it_uses(
    hass: HomeAssistant, fake_bticino, socket_enabled: None
) -> None:
    """A text with "{login_url}" and no address shows the braces to the user."""
    # The menu, the manual login, and a registration that fails.
    result = await start_flow(hass)
    check_text(hass, result, "user")
    result = await choose(hass, result["flow_id"], LOGIN_METHOD_MANUAL)
    check_text(hass, result, "manual")
    fake_bticino.answer(cert_status=500)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    check_text(
        hass,
        await finish_registration(hass, result["flow_id"]),
        "registration_failed",
        "abort",
    )

    # The guided page: with its link, and without it when the port is taken.
    result, _manager = await start_guided(hass)
    check_text(hass, result, "guided")
    taken = socket.socket()
    taken.bind(("0.0.0.0", 0))  # noqa: S104 - what the login page binds
    taken.listen(1)
    try:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOGIN_PORT: taken.getsockname()[1]}
        )
        check_text(hass, result, "guided")
        assert login_url_of(result) == ""
    finally:
        taken.close()
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    # The choice between several door entry systems.
    fake_bticino.plants.append({"id": PLANT_2_ID, "name": PLANT_2_NAME})
    fake_bticino.modules += [
        {"id": PLANT_2_ID, "plantId": PLANT_2_ID, "device": "plant"},
        {
            "id": "33333333-4444-4555-8666-777777777777",
            "plantId": PLANT_2_ID,
            "device": "gateway",
        },
        {
            "id": "44444444-5555-4666-8777-888888888888",
            "plantId": PLANT_2_ID,
            "device": "audioVideoTerminal",
            "deviceType": "EU",
        },
    ]
    fake_bticino.answer()
    result = await choose(
        hass, (await start_flow(hass))["flow_id"], LOGIN_METHOD_MANUAL
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REDIRECT_URL: redirect_after_login(login_url_of(result))},
    )
    check_text(hass, result, "plant")
    hass.config_entries.flow.async_abort(result["flow_id"])

    # The reauthentication: its menu and its manual step.
    entry = add_entry(hass)
    flow = await start_reauth(hass, entry)
    check_text(hass, flow, "reauth")
    result = await choose(hass, flow["flow_id"], LOGIN_METHOD_MANUAL)
    check_text(hass, result, "reauth_manual")
    hass.config_entries.flow.async_abort(result["flow_id"])


def test_every_error_is_a_text_that_uses_no_placeholder() -> None:
    """The errors of a form are keys: Home Assistant shows their text as it is."""
    assert set(ENGLISH["error"]) == {
        "invalid_redirect_url",
        "login_rejected",
        "state_mismatch",
        "invalid_auth",
        "cannot_connect",
        "login_not_completed",
        "login_expired",
        "port_in_use",
    }
    for key, text in ENGLISH["error"].items():
        assert isinstance(text, str) and "{" not in text, key
