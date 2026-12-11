"""REST client of the Legrand developer API."""

from __future__ import annotations

from typing import Any

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest

from custom_components.bticino_easykit.protocol import BticinoApiClient
from custom_components.bticino_easykit.protocol.api import (
    check_id,
    generate_sip_client_id,
)
from custom_components.bticino_easykit.protocol.const import (
    API_BASE_URL,
    API_SUBSCRIPTION_KEY,
)
from custom_components.bticino_easykit.protocol.exceptions import (
    BticinoApiError,
    BticinoAuthError,
    BticinoConnectionError,
    BticinoTimeoutError,
)
from tests.conftest import (
    ACCESS_TOKEN,
    CAMERA_ID,
    GATEWAY_ID,
    OWNER_ID,
    PLANT_ID,
    plant_modules,
)


async def make_client(hass, calls: list[str]) -> BticinoApiClient:
    async def token_provider() -> str:
        calls.append("token")
        return ACCESS_TOKEN

    return BticinoApiClient(async_get_clientsession(hass), token_provider)


async def test_get_plants_and_modules(hass, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants",
        json=[{"id": PLANT_ID, "name": "Home"}, "not-a-plant"],
    )
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/modules", json=plant_modules()
    )
    client = await make_client(hass, [])
    plants = await client.async_get_plants()
    assert plants == [{"id": PLANT_ID, "name": "Home"}]
    modules = await client.async_get_plant_modules(PLANT_ID)
    assert {module["device"] for module in modules} == {
        "plant",
        "gateway",
        "audioVideoTerminal",
        "lock",
    }
    assert all(module["plantId"] == PLANT_ID for module in modules)
    # Every request carries the app credentials, and nothing else.
    for _method, _url, _data, headers in aioclient_mock.mock_calls:
        assert headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        assert headers["UserToken"] == ACCESS_TOKEN
        assert headers["Ocp-Apim-Subscription-Key"] == API_SUBSCRIPTION_KEY


async def test_plants_wrapped_in_an_object(hass, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants",
        json={"plants": [{"id": PLANT_ID}]},
    )
    client = await make_client(hass, [])
    assert await client.async_get_plants() == [{"id": PLANT_ID}]
    assert len(aioclient_mock.mock_calls) == 1


async def test_plant_details_are_unwrapped(hass, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants/{PLANT_ID}",
        json={"plant": {"id": PLANT_ID, "ownerId": OWNER_ID, "ownerEmail": "o@e.test"}},
    )
    client = await make_client(hass, [])
    plant = await client.async_get_plant(PLANT_ID)
    assert plant["ownerId"] == OWNER_ID


async def test_sip_accounts_and_registration(hass, aioclient_mock) -> None:
    account = {"sipUri": "sip", "sipPassword": "pw", "clientId": "1", "clientName": "x"}
    aioclient_mock.get(
        f"{API_BASE_URL}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccounts",
        json=[account, "junk"],
    )
    aioclient_mock.post(
        f"{API_BASE_URL}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccount", json=account
    )
    client = await make_client(hass, [])
    assert await client.async_get_sip_accounts(GATEWAY_ID) == [account]
    created = await client.async_register_sip_account(GATEWAY_ID, client_id="12345")
    assert created == account
    body = aioclient_mock.mock_calls[-1][2]
    assert body == {
        "clientId": "12345",
        "clientName": "Home Assistant",
        "sipUri": f"{OWNER_ID}_12345@{GATEWAY_ID}.bs.iotleg.com",
    }


async def test_provision_certificate(hass, aioclient_mock) -> None:
    aioclient_mock.post(
        f"{API_BASE_URL}/certificate/api/v1.0/ca/information/clientCerts",
        json={"receiver": "x", "cert": "QUJD"},
    )
    client = await make_client(hass, [])
    assert await client.async_provision_certificate({"csr": "x"}) == "QUJD"
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        f"{API_BASE_URL}/certificate/api/v1.0/ca/information/clientCerts",
        json={"cert": ""},
    )
    with pytest.raises(BticinoApiError, match="no certificate"):
        await client.async_provision_certificate({})


async def test_expired_token_is_refreshed_by_the_provider(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", json=[])
    calls: list[str] = []
    client = await make_client(hass, calls)
    await client.async_get_plants()
    assert calls == ["token"]


async def test_rejected_login(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", status=401)
    aioclient_mock.get(f"{API_BASE_URL}/servicecatalog/api/v3.0/modules", status=403)
    client = await make_client(hass, [])
    with pytest.raises(BticinoAuthError):
        await client.async_get_plants()
    with pytest.raises(BticinoAuthError):
        await client.async_get_modules()


async def test_server_errors_do_not_leak_the_body(hass, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants/{PLANT_ID}",
        status=500,
        text="ownerEmail=private@example.test token=secret",
    )
    client = await make_client(hass, [])
    with pytest.raises(BticinoApiError) as info:
        await client.async_get_plant(PLANT_ID)
    assert info.value.status == 500
    assert "private@example.test" not in str(info.value)
    assert "secret" not in str(info.value)


async def test_invalid_json_and_empty_answers(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", text="<html>")
    client = await make_client(hass, [])
    with pytest.raises(BticinoApiError, match="JSON"):
        await client.async_get_plants()
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", status=204)
    assert await client.async_get_plants() == []


async def test_network_errors(hass, aioclient_mock) -> None:
    client = await make_client(hass, [])
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", exc=aiohttp.ClientError("x")
    )
    with pytest.raises(BticinoConnectionError):
        await client.async_get_plants()
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE_URL}/servicecatalog/api/v3.0/plants", exc=TimeoutError()
    )
    with pytest.raises(BticinoTimeoutError):
        await client.async_get_plants()


@pytest.mark.parametrize(
    "value",
    ["../sipaccounts", "x/y", "a b", "", "a?b=1", "a#b", "x" * 65, "a\nb", 5, None],  # type: ignore[arg-type]
)
async def test_ids_cannot_inject_a_path(hass, aioclient_mock, value: Any) -> None:
    client = await make_client(hass, [])
    with pytest.raises(BticinoApiError, match="Invalid"):
        await client.async_get_plant(value)
    with pytest.raises(BticinoApiError):
        await client.async_get_sip_accounts(value)
    with pytest.raises(BticinoApiError):
        await client.async_register_sip_account(value, client_id="1")
    assert not aioclient_mock.mock_calls
    assert check_id(CAMERA_ID, "camera id") == CAMERA_ID


def test_sip_client_id_looks_like_the_app_one() -> None:
    for _ in range(200):
        client_id = generate_sip_client_id()
        assert 21 <= len(client_id) <= 23
        assert client_id.isdigit() and not client_id.startswith("0")
