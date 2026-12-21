"""Config flow: log in, pick the plant, register Home Assistant on it.

The registration sequence is the one of the add-on's ``setup.js`` and of the
library's ``BticinoRegisterDevice`` (MIT, Simone Di Maio / Gapman1980):

1. Log in on the official BTicino (Azure AD B2C) page and get a token.
2. List the plants and keep those with a gateway and an entrance panel.
3. Register (or reuse) a SIP account named "Home Assistant" on the gateway.
4. Have a client certificate signed for it, used for SIP over TLS.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any

from cryptography import x509
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import probatio

from .const import (
    B2C_LOGIN_VALID_MINUTES,
    CONF_CAMERA_ID,
    CONF_CAMERA_INDEX,
    CONF_CLIENT_CERTIFICATE,
    CONF_GATEWAY_ID,
    CONF_LOCK_ID,
    CONF_LOCK_NAME,
    CONF_LOCKS,
    CONF_LOGIN_PORT,
    CONF_PLANT,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    CONF_PRIVATE_KEY,
    CONF_REDIRECT_URL,
    CONF_RING_PREVIEW,
    CONF_SIP_ACCOUNT,
    CONF_SIP_CA_CERTIFICATE,
    CONF_SIP_CLIENT_ID,
    CONF_SIP_PASSWORD,
    CONF_SIP_URI,
    CONF_SNAPSHOT_ON_RING,
    CONF_TOKEN,
    DEFAULT_CAMERA_INDEX,
    DEFAULT_LOGIN_PORT,
    DEFAULT_RING_PREVIEW,
    DEFAULT_SNAPSHOT_ON_RING,
    DOMAIN,
    LOGGER,
    LOGIN_METHOD_GUIDED,
    LOGIN_METHOD_MANUAL,
)
from .login import GuidedLogin, GuidedLoginError, GuidedLoginManager
from .protocol import (
    BticinoApiClient,
    BticinoAuth,
    BticinoError,
    Token,
    build_provision_payload,
    certificate_matches_key,
    certificate_pem,
    generate_key_and_csr,
)
from .protocol.api import check_id, generate_sip_client_id
from .protocol.auth import (
    build_authorize_url,
    generate_state,
    parse_redirect,
    redirect_error,
)
from .protocol.const import SIP_CLIENT_NAME
from .protocol.exceptions import BticinoApiError, BticinoAuthError

DEVICE_GATEWAY = "gateway"
DEVICE_PANEL = "audioVideoTerminal"
DEVICE_LOCK = "lock"
# The indoor monitor is an audio/video terminal too, but it has no camera.
PANEL_INDOOR_UNIT = "IU"

STEP_MANUAL_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_REDIRECT_URL): selector.TextSelector()}
)
STEP_GUIDED_SCHEMA = probatio.Schema(
    {
        probatio.Optional(
            CONF_LOGIN_PORT, default=DEFAULT_LOGIN_PORT
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=1024, max=65535, step=1)
        )
    }
)
OPTION_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            CONF_CAMERA_INDEX, default=DEFAULT_CAMERA_INDEX
        ): selector.NumberSelector(selector.NumberSelectorConfig(min=1, max=4, step=1)),
        probatio.Required(
            CONF_SNAPSHOT_ON_RING, default=DEFAULT_SNAPSHOT_ON_RING
        ): selector.BooleanSelector(),
        probatio.Required(
            CONF_RING_PREVIEW, default=DEFAULT_RING_PREVIEW
        ): selector.BooleanSelector(),
        probatio.Optional(CONF_SIP_CA_CERTIFICATE): selector.TextSelector(
            selector.TextSelectorConfig(multiline=True)
        ),
    }
)


def _is_valid_certificate(pem: str) -> bool:
    """Return whether the text is one or more PEM certificates."""
    try:
        x509.load_pem_x509_certificates(pem.encode())
    except ValueError:
        return False
    return True


def _safe_error(error: Exception) -> str:
    """Describe an error for the user without any credential in it."""
    return f"{type(error).__name__}: {error}"[:200]


class BticinoOptionsFlow(OptionsFlowWithReload):
    """Settings the user can change after set-up."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            extra_ca = (user_input.get(CONF_SIP_CA_CERTIFICATE) or "").strip() or None
            if extra_ca is not None and not await self.hass.async_add_executor_job(
                _is_valid_certificate, extra_ca
            ):
                errors["base"] = "invalid_certificate"
            else:
                data: dict[str, Any] = {
                    CONF_CAMERA_INDEX: int(user_input[CONF_CAMERA_INDEX]),
                    CONF_SNAPSHOT_ON_RING: bool(user_input[CONF_SNAPSHOT_ON_RING]),
                    CONF_RING_PREVIEW: bool(user_input[CONF_RING_PREVIEW]),
                }
                if extra_ca is not None:
                    data[CONF_SIP_CA_CERTIFICATE] = extra_ca
                return self.async_create_entry(title="", data=data)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTION_SCHEMA, self.config_entry.options
            ),
            errors=errors,
        )


class BticinoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the set-up and the reauthentication of a BTicino EASYKIT plant."""

    VERSION = 1

    def __init__(self) -> None:
        """Start a fresh flow with its own login state."""
        self._state = generate_state()
        self._token: Token | None = None
        self._plants: list[dict[str, Any]] = []
        self._plant: dict[str, Any] | None = None
        self._modules: list[dict[str, Any]] = []
        self._candidates: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        self._login: GuidedLogin | None = None
        self._registration: dict[str, Any] | None = None
        self._registration_error: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> BticinoOptionsFlow:
        """Create the options flow."""
        return BticinoOptionsFlow()

    @property
    def _is_reauth(self) -> bool:
        return self.source == SOURCE_REAUTH

    def _step_id(self, step: str) -> str:
        """Steps of the reauthentication flow are named after their source."""
        return f"reauth_{step}" if self._is_reauth else step

    async def _async_stop_login(self) -> None:
        login, self._login = self._login, None
        if login is not None:
            await login.async_stop()

    # --- Step 1: how to log in ------------------------------------------------

    @callback
    def async_remove(self) -> None:
        """Close the temporary login page when the flow ends, however it ends."""
        if self._login is not None and not self.hass.is_stopping:
            self.hass.async_create_task(self._async_stop_login(), eager_start=True)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to reach the BTicino login page."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[LOGIN_METHOD_MANUAL, LOGIN_METHOD_GUIDED],
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The login is no longer valid: log in again."""
        return self.async_show_menu(
            step_id="reauth",
            menu_options=[LOGIN_METHOD_MANUAL, LOGIN_METHOD_GUIDED],
        )

    async def async_step_reauth_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reauthenticate with the manual login."""
        return await self.async_step_manual(user_input)

    async def async_step_reauth_guided(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reauthenticate with the guided login."""
        return await self.async_step_guided(user_input)

    # --- Step 2: the login ----------------------------------------------------

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in on the official BTicino page and paste back the final address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            text = str(user_input.get(CONF_REDIRECT_URL, ""))
            result = parse_redirect(text)
            if result is None:
                errors["base"] = (
                    "login_rejected" if redirect_error(text) else "invalid_redirect_url"
                )
            elif result.state != self._state:
                errors["base"] = "state_mismatch"
            else:
                failed = await self._async_exchange_code(result.code)
                if failed is None:
                    return await self._async_after_login()
                errors["base"] = failed

        return self.async_show_form(
            step_id=self._step_id("manual"),
            data_schema=STEP_MANUAL_SCHEMA,
            errors=errors,
            description_placeholders={"login_url": build_authorize_url(self._state)},
        )

    async def async_step_guided(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in through a page served by Home Assistant on the local network."""
        errors: dict[str, str] = {}
        port = DEFAULT_LOGIN_PORT
        if user_input is not None:
            try:
                port = int(user_input.get(CONF_LOGIN_PORT) or DEFAULT_LOGIN_PORT)
            except (TypeError, ValueError):
                port = DEFAULT_LOGIN_PORT

        login = self._login
        # The page starts with the first display, and again when the port changes
        # or the link is no longer usable: the form then shows the new link.
        restarting = login is None or login.port != port
        if login is not None and user_input is not None and not restarting:
            dead_link = False
            if login.error:
                # BTicino did not come back to this page with the result.
                failed = "login_rejected"
                dead_link = True
            elif login.code is not None:
                failed = await self._async_exchange_code(login.code)
                if failed is None:
                    return await self._async_after_login()
                # A code can be used once: if it was refused, log in again.
                dead_link = failed == "invalid_auth"
            elif not login.running:
                # The page closed by itself: the ten minutes are over.
                failed = "login_expired"
                dead_link = True
            else:
                failed = "login_not_completed"
            restarting = dead_link
            errors["base"] = failed

        if restarting:
            await self._async_stop_login()
            try:
                login = self._login = await GuidedLoginManager.async_get(
                    self.hass
                ).async_start(flow_id=self.flow_id, port=port)
            except GuidedLoginError:
                errors["base"] = "port_in_use"
                login = None

        return self.async_show_form(
            step_id=self._step_id("guided"),
            data_schema=self.add_suggested_values_to_schema(
                STEP_GUIDED_SCHEMA, {CONF_LOGIN_PORT: login.port if login else port}
            ),
            errors=errors,
            description_placeholders={
                "login_url": login.url if login else "",
                "valid_minutes": str(B2C_LOGIN_VALID_MINUTES),
            },
        )

    async def _async_exchange_code(self, code: str) -> str | None:
        """Swap the authorization code for tokens; return an error key or None."""
        try:
            self._token = await BticinoAuth(
                async_get_clientsession(self.hass)
            ).exchange_code(code)
        except BticinoAuthError as err:
            LOGGER.warning("BTicino token exchange failed: %s", err)
            return "invalid_auth"
        except BticinoError as err:
            LOGGER.debug("Cannot reach the BTicino login service: %s", err)
            return "cannot_connect"
        return None

    async def _async_token_provider(self) -> str:
        return str(self._token.access_token if self._token else "")

    # --- Step 3: the plant ----------------------------------------------------

    async def _async_after_login(self) -> ConfigFlowResult:
        await self._async_stop_login()
        api = BticinoApiClient(
            async_get_clientsession(self.hass), self._async_token_provider
        )
        try:
            self._plants = [
                plant
                for plant in await api.async_get_plants()
                if isinstance(plant.get("id"), str) and plant["id"]
            ]
        except BticinoAuthError:
            return self.async_abort(reason="invalid_auth")
        except BticinoError as err:
            LOGGER.debug("Cannot reach the BTicino service: %s", err)
            return self.async_abort(reason="cannot_connect")

        if self._is_reauth:
            return await self._async_reauth_result()

        try:
            candidates = await self._async_find_candidates(api)
        except BticinoAuthError:
            return self.async_abort(reason="invalid_auth")
        except BticinoError as err:
            LOGGER.debug("Cannot list the BTicino plants: %s", err)
            return self.async_abort(reason="cannot_connect")
        if not candidates:
            return self.async_abort(reason="no_plants")
        if len(candidates) == 1:
            self._plant, self._modules = candidates[0]
            return await self.async_step_register()
        self._candidates = candidates
        return self.async_show_form(
            step_id="plant", data_schema=_plant_schema(candidates)
        )

    async def _async_reauth_result(self) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        plant_id = entry.data.get(CONF_PLANT_ID)
        if not any(plant.get("id") == plant_id for plant in self._plants):
            return self.async_abort(reason="plant_not_accessible")
        await self.async_set_unique_id(str(plant_id))
        self._abort_if_unique_id_mismatch()
        if self._token is None:  # guarded by the caller
            return self.async_abort(reason="invalid_auth")
        return self.async_update_reload_and_abort(
            entry, data_updates={CONF_TOKEN: self._token.to_dict()}
        )

    async def _async_find_candidates(
        self, api: BticinoApiClient
    ) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """Return the plants that have a gateway and an entrance panel."""
        modules = await api.async_get_modules()
        candidates: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for plant in self._plants:
            plant_modules = [
                module
                for module in modules
                if module.get("plantId") == plant["id"]
                or module.get("plant_id") == plant["id"]
            ]
            if _has_device(plant_modules, DEVICE_GATEWAY) and _has_device(
                plant_modules, DEVICE_PANEL
            ):
                candidates.append((plant, plant_modules))
        return candidates

    async def async_step_plant(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the plant when the account has several door entry systems."""
        candidates: list[tuple[dict[str, Any], list[dict[str, Any]]]] = self._candidates
        if user_input is not None and CONF_PLANT in user_input:
            chosen = next(
                (
                    item
                    for item in candidates
                    if item[0].get("id") == user_input[CONF_PLANT]
                ),
                None,
            )
            if chosen is not None:
                self._plant, self._modules = chosen
                return await self.async_step_register()
        return self.async_show_form(
            step_id="plant", data_schema=_plant_schema(candidates)
        )

    # --- Step 4: registration -------------------------------------------------

    async def async_step_register(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Register Home Assistant as a device of the plant."""
        if self._registration is None and self._registration_error is None:
            return self.async_show_progress(
                step_id="register",
                progress_action="register",
                progress_task=self.hass.async_create_task(
                    self._async_register(), eager_start=True
                ),
            )
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the entry once Home Assistant is registered."""
        if self._registration_error is not None or self._registration is None:
            return self.async_abort(
                reason="registration_failed",
                description_placeholders={
                    "error": self._registration_error or "unknown error"
                },
            )
        data = self._registration
        await self.async_set_unique_id(data[CONF_PLANT_ID])
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": data[CONF_PLANT_NAME]}
        return self.async_create_entry(title=data[CONF_PLANT_NAME], data=data)

    async def _async_register(self) -> None:
        try:
            self._registration = await self._async_register_device()
        except BticinoError as err:
            LOGGER.warning(
                "Could not register on the BTicino plant: %s", _safe_error(err)
            )
            self._registration_error = _safe_error(err)
        except (ValueError, TypeError, KeyError) as err:
            LOGGER.warning("Unexpected answer from the BTicino service: %s", err)
            self._registration_error = "Unexpected answer from the BTicino service"

    async def _async_register_device(self) -> dict[str, Any]:
        """Register the SIP account and the certificate, as the app does."""
        if self._plant is None or self._token is None:
            raise BticinoApiError("Nothing selected")
        api = BticinoApiClient(
            async_get_clientsession(self.hass), self._async_token_provider
        )
        plant = self._plant
        plant_id = check_id(str(plant["id"]), "plant id")
        gateway = _first_device(self._modules, DEVICE_GATEWAY)
        if gateway is None or not gateway.get("id"):
            raise BticinoApiError("The plant has no gateway")
        gateway_id = check_id(str(gateway["id"]), "gateway id")

        sip_client_id = generate_sip_client_id()
        try:
            accounts = await api.async_get_sip_accounts(gateway_id)
        except BticinoError:
            accounts = []
        existing = next(
            (
                account
                for account in accounts
                if str(account.get("clientId")) == sip_client_id
                or account.get("clientName") == SIP_CLIENT_NAME
            ),
            None,
        )
        if existing is not None:
            # A "Home Assistant" device is already registered on this gateway.
            sip_account = existing
            if existing.get("clientId"):
                sip_client_id = str(existing["clientId"])
        else:
            sip_account = await api.async_register_sip_account(
                gateway_id, client_id=sip_client_id
            )
        sip_uri = sip_account.get("sipUri")
        sip_password = sip_account.get("sipPassword")
        if not isinstance(sip_uri, str) or not sip_uri:
            raise BticinoApiError("The SIP account has no address")
        if not isinstance(sip_password, str) or not sip_password:
            raise BticinoApiError("The SIP account has no password")

        try:
            plant_info = await api.async_get_plant(plant_id)
        except BticinoError:
            plant_info = {}
        owner_id = plant_info.get("ownerId")
        if not isinstance(owner_id, str) or not owner_id:
            raise BticinoApiError("The plant has no owner id")

        key_pem, csr = await self.hass.async_add_executor_job(
            partial(
                generate_key_and_csr,
                device_id=sip_client_id,
                owner_email=str(plant_info.get("ownerEmail") or ""),
                sip_uri=f"sip:{owner_id}_{sip_client_id}@{gateway_id}.bs.iotleg.com",
            )
        )
        cert_pem = certificate_pem(
            await api.async_provision_certificate(
                build_provision_payload(
                    csr,
                    plant_id=plant_id,
                    plant_name=plant.get("name"),
                    owner_id=owner_id,
                    owner_email=plant_info.get("ownerEmail"),
                    plant_type=plant_info.get("type"),
                    country=plant_info.get("country"),
                )
            )
        )
        if not await self.hass.async_add_executor_job(
            certificate_matches_key, cert_pem, key_pem
        ):
            raise BticinoApiError("The issued certificate does not match the key")

        panel = next(
            (
                module
                for module in self._modules
                if module.get("device") == DEVICE_PANEL
                and module.get("deviceType") != PANEL_INDOOR_UNIT
                and module.get("id")
            ),
            None,
        )
        locks = [
            {
                CONF_LOCK_ID: check_id(str(module["id"]), "lock id"),
                CONF_LOCK_NAME: str(module.get("name") or "Lock"),
            }
            for module in self._modules
            if module.get("device") == DEVICE_LOCK and module.get("id")
        ]
        return {
            CONF_PLANT_ID: plant_id,
            CONF_PLANT_NAME: str(plant.get("name") or "BTicino EASYKIT"),
            CONF_GATEWAY_ID: gateway_id,
            CONF_CAMERA_ID: (
                check_id(str(panel["id"]), "camera id") if panel is not None else None
            ),
            CONF_LOCKS: locks,
            CONF_SIP_CLIENT_ID: sip_client_id,
            CONF_TOKEN: self._token.to_dict(),
            CONF_SIP_ACCOUNT: {
                CONF_SIP_URI: sip_uri,
                CONF_SIP_PASSWORD: sip_password,
            },
            CONF_CLIENT_CERTIFICATE: cert_pem,
            CONF_PRIVATE_KEY: key_pem,
        }


def _has_device(modules: list[dict[str, Any]], device: str) -> bool:
    return any(module.get("device") == device for module in modules)


def _first_device(modules: list[dict[str, Any]], device: str) -> dict[str, Any] | None:
    return next((module for module in modules if module.get("device") == device), None)


def _plant_schema(
    candidates: list[tuple[dict[str, Any], list[dict[str, Any]]]],
) -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(CONF_PLANT): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=str(plant["id"]),
                            label=str(plant.get("name") or plant["id"]),
                        )
                        for plant, _modules in candidates
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        }
    )
