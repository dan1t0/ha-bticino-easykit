"""Runtime of one configured plant: calls, video, snapshots, history, maintenance.

The mapping of SIP events onto the states of the integration is the one of the
add-on (``addon-reference/bticino_easykit/app/index.js``, MIT, Copyright (c)
2026 Gapman1980), moved from MQTT into native entities.

The hub is a ``DataUpdateCoordinator`` whose periodic update is the maintenance
of the login (token and certificate). Everything else is push: the SIP listener
reports rings and the hub tells the entities through ``async_add_listener``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ANSWERED_ELSEWHERE_MAX_SECONDS,
    ATTR_LOCK_ID,
    ATTR_LOCK_NAME,
    CALL_IN_PROGRESS_AUTO_OFF_SECONDS,
    CALL_PHOTO_MAX_AGE_SECONDS,
    CERTIFICATE_RECHECK_INTERVAL,
    CERTIFICATE_RENEW_BEFORE,
    CONF_CAMERA_ID,
    CONF_CAMERA_INDEX,
    CONF_CLIENT_CERTIFICATE,
    CONF_GATEWAY_ID,
    CONF_LOCKS,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    CONF_PRIVATE_KEY,
    CONF_RING_PREVIEW,
    CONF_SIP_ACCOUNT,
    CONF_SIP_CA_CERTIFICATE,
    CONF_SIP_CLIENT_ID,
    CONF_SIP_PASSWORD,
    CONF_SIP_URI,
    CONF_SNAPSHOT_ON_RING,
    CONF_TOKEN,
    CONNECTIVITY_ISSUE_AFTER_SECONDS,
    DEFAULT_CAMERA_INDEX,
    DEFAULT_RING_PREVIEW,
    DEFAULT_SNAPSHOT_ON_RING,
    DOMAIN,
    EVENT_ANSWERED_ELSEWHERE,
    EVENT_CALL,
    EVENT_LOCK_OPENED,
    EVENT_MISSED_CALL,
    EVENT_RING,
    HISTORY_SIZE,
    LOGGER,
    MANUFACTURER,
    MODEL,
    OPEN_LOCK_MIN_INTERVAL_SECONDS,
    OUTCOME_ANSWERED,
    OUTCOME_MISSED,
    OUTCOME_RINGING,
    PHOTO_RETRY_DELAY_SECONDS,
    PHOTO_WAIT_FOR_FREE_PANEL_SECONDS,
    PREVIEW_PHOTO_ATTEMPTS,
    PREVIEW_PHOTO_DELAY_SECONDS,
    PREVIEW_PHOTO_RETRY_SECONDS,
    RING_AUTO_OFF_SECONDS,
    RING_PHOTO_DELAY_SECONDS,
    SNAPSHOT_TIMEOUT_SECONDS,
    VERSION,
    lock_button_suffix,
)
from .protocol import (
    BticinoApiClient,
    BticinoAuth,
    BticinoError,
    IncomingCall,
    SipAccount,
    SipControls,
    SipListener,
    SipListenerCallbacks,
    Token,
    VideoController,
    build_provision_payload,
    certificate_expiry,
    certificate_matches_key,
    certificate_pem,
    const as protocol_const,
    generate_key_and_csr,
    pyav_available,
)
from .protocol.auth import REFRESH_SKEW
from .protocol.exceptions import BticinoApiError, BticinoAuthError

STORAGE_VERSION = 1
MAINTENANCE_INTERVAL = timedelta(hours=1)
# How long set-up waits for the first SIP registration.
REGISTRATION_WAIT_SECONDS = 20.0
TOKEN_RETRY_SECONDS = 300.0

type BticinoEntry = ConfigEntry["BticinoHub"]


@dataclass(slots=True)
class CallRecord:
    """One call (ring) kept in the history."""

    call_id: str
    time: datetime
    outcome: str = OUTCOME_RINGING
    unseen: bool = True
    photo: bytes | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the record as stored, with the photo in base64."""
        return {
            "call_id": self.call_id,
            "time": self.time.isoformat(),
            "outcome": self.outcome,
            "unseen": self.unseen,
            "photo": base64.b64encode(self.photo).decode("ascii")
            if self.photo
            else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CallRecord:
        """Build a record from stored data; anything malformed is dropped."""
        call_id = str(data.get("call_id") or "")
        moment = dt_util.parse_datetime(str(data.get("time") or ""))
        if not call_id or moment is None:
            raise ValueError("Invalid call record")
        photo = data.get("photo")
        return cls(
            call_id=call_id,
            time=moment,
            outcome=str(data.get("outcome") or OUTCOME_RINGING),
            unseen=bool(data.get("unseen", True)),
            photo=base64.b64decode(photo) if isinstance(photo, str) and photo else None,
        )


class BticinoHub(DataUpdateCoordinator[dict[str, Any]]):
    """Owns the connection to the BTicino service for one plant."""

    def __init__(self, hass: HomeAssistant, entry: BticinoEntry) -> None:
        """Create the hub from the stored credentials."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=MAINTENANCE_INTERVAL,
        )
        self.entry = entry
        data = entry.data
        sip = data.get(CONF_SIP_ACCOUNT) or {}
        self.account = SipAccount(
            sip_uri=str(sip.get(CONF_SIP_URI) or ""),
            sip_password=str(sip.get(CONF_SIP_PASSWORD) or ""),
        )
        self.plant_id = str(data.get(CONF_PLANT_ID) or "")
        self.plant_name = str(data.get(CONF_PLANT_NAME) or "BTicino EASYKIT")
        self.gateway_id = str(data.get(CONF_GATEWAY_ID) or "")
        self.camera_id: str | None = data.get(CONF_CAMERA_ID)
        self.sip_client_id = str(data.get(CONF_SIP_CLIENT_ID) or "")
        self.cert_pem = str(data.get(CONF_CLIENT_CERTIFICATE) or "")
        self.key_pem = str(data.get(CONF_PRIVATE_KEY) or "")
        self.locks: list[dict[str, str]] = [
            {"id": str(lock.get("id") or ""), "name": str(lock.get("name") or "")}
            for lock in data.get(CONF_LOCKS) or []
            if isinstance(lock, dict) and lock.get("id")
        ]
        self._extra_ca_pem: str | None = entry.options.get(CONF_SIP_CA_CERTIFICATE)

        session = async_get_clientsession(hass)
        self.auth = BticinoAuth(session)
        self.api = BticinoApiClient(session, self.async_access_token)
        server, port = protocol_const.SIP_SERVER, protocol_const.SIP_PORT
        self.controls = SipControls(
            account=self.account,
            cert_pem=self.cert_pem,
            key_pem=self.key_pem,
            server=server,
            port=port,
            extra_ca_pem=self._extra_ca_pem,
        )
        self.video = VideoController(
            account=self.account,
            cert_pem=self.cert_pem,
            key_pem=self.key_pem,
            server=server,
            port=port,
            extra_ca_pem=self._extra_ca_pem,
        )
        self.video.camera_id = self.camera_id
        self.video.camera_index = self.camera_index
        self.video.on_preview_ended = self._async_preview_ended
        self.video.on_stopped = self._async_notify
        self.listener = SipListener(
            account=self.account,
            cert_pem=self.cert_pem,
            key_pem=self.key_pem,
            server=server,
            port=port,
            extra_ca_pem=self._extra_ca_pem,
            callbacks=SipListenerCallbacks(
                on_registered=self._async_registered,
                on_disconnected=self._async_disconnected,
                on_invite=self._async_invite,
                on_call_answered=self._async_call_answered,
                on_call_missed=self._async_call_missed,
                on_call_ended=self._async_call_ended,
            ),
        )

        # State of the door entry, read by the entities.
        self.ringing = False
        self.call_in_progress = False
        self.last_call_at: datetime | None = None
        self.last_snapshot_at: datetime | None = None
        self.last_photo: bytes | None = None
        self.calls: list[CallRecord] = []
        self.selected_call_id: str | None = None
        self.last_event: tuple[str, datetime] | None = None
        self.event_sequence = 0

        self._maintenance_tasks: set[asyncio.Task[None]] = set()
        self._lock_names: dict[str, str] = {
            lock["id"]: lock["name"] or "Lock" for lock in self.locks
        }
        self._lock_opened_at: dict[str, float] = {}
        self._ring_started_at: datetime | None = None
        self._last_call_id: str | None = None
        self._photo_pending = False
        self._photo_task: asyncio.Task[None] | None = None
        self._preview_photo_task: asyncio.Task[None] | None = None
        self._refresh_lock = asyncio.Lock()
        # "private": the file keeps the photos of visitors, so only the user that
        # runs Home Assistant may read it.
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_history_{entry.entry_id}", private=True
        )
        self._save_handle: asyncio.Task[None] | None = None
        self._closed = False
        self._issue_id = f"cannot_connect_{entry.entry_id}"
        self._video_issue_id = f"video_unavailable_{entry.entry_id}"
        # Timer handles
        self._ring_off_cancel: Callable[[], None] | None = None
        self._call_progress_cancel: Callable[[], None] | None = None
        self._photo_later_cancel: Callable[[], None] | None = None
        self._photo_delay_cancel: Callable[[], None] | None = None
        self._preview_photo_cancel: Callable[[], None] | None = None
        self._connectivity_issue_cancel: Callable[[], None] | None = None
        self._token_refresh_cancel: Callable[[], None] | None = None
        self._cert_renew_cancel: Callable[[], None] | None = None
        self._save_cancel: Callable[[], None] | None = None

    # --- Settings and derived state -------------------------------------------

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device the entities belong to."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.plant_id)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=self.plant_name,
            sw_version=VERSION,
        )

    @property
    def camera_index(self) -> int:
        """Return the camera channel selected in the options."""
        try:
            value = int(self.entry.options.get(CONF_CAMERA_INDEX, DEFAULT_CAMERA_INDEX))
        except (TypeError, ValueError):
            value = DEFAULT_CAMERA_INDEX
        return min(max(value, 1), 4)

    @property
    def snapshot_on_ring(self) -> bool:
        """Return whether a photo is taken when somebody rings."""
        return bool(
            self.entry.options.get(CONF_SNAPSHOT_ON_RING, DEFAULT_SNAPSHOT_ON_RING)
        )

    @property
    def ring_preview(self) -> bool:
        """Return whether video is requested while the panel rings."""
        return bool(self.entry.options.get(CONF_RING_PREVIEW, DEFAULT_RING_PREVIEW))

    @property
    def connected(self) -> bool:
        """Return whether the SIP registration is active."""
        return self.listener.registered

    @property
    def token(self) -> Token:
        """Return the stored login token."""
        return Token.from_dict(self.entry.data.get(CONF_TOKEN) or {})

    @property
    def token_expires_at(self) -> datetime:
        """Return when the login token expires."""
        return dt_util.utc_from_timestamp(self.token.expires_at)

    @property
    def certificate_expires_at(self) -> datetime:
        """Return when the client certificate expires."""
        return certificate_expiry(self.cert_pem).replace(tzinfo=UTC)

    @property
    def unseen_calls(self) -> int:
        """Return how many calls were not looked at yet."""
        return sum(1 for call in self.calls if call.unseen)

    @property
    def selected_call(self) -> CallRecord | None:
        """Return the call whose photo is shown by the history camera."""
        if self.selected_call_id is None:
            return self.calls[0] if self.calls else None
        return next(
            (call for call in self.calls if call.call_id == self.selected_call_id), None
        )

    def has_stored_credentials(self) -> bool:
        """Return whether everything needed to connect is there."""
        try:
            token = self.token
            self.certificate_expires_at  # noqa: B018
        except (BticinoError, ValueError, TypeError):
            return False
        return bool(
            token.access_token
            and self.account.sip_uri
            and self.account.sip_password
            and self.plant_id
            and self.gateway_id
            and self.sip_client_id
        )

    @callback
    def _async_notify(self, *_: Any) -> None:
        if not self._closed:
            self.async_update_listeners()

    @staticmethod
    def _cancel(handle: Callable[[], None] | None) -> None:
        if handle is not None:
            handle()

    # --- Lifecycle ------------------------------------------------------------

    async def async_start(self) -> None:
        """Connect to the service. Raises when set-up cannot work."""
        if not self.has_stored_credentials():
            raise ConfigEntryAuthFailed("The BTicino login is incomplete")
        await self._async_load_history()
        self.video.call_in_progress = self.call_in_progress

        await self.listener.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REGISTRATION_WAIT_SECONDS
        while not self.listener.registered:
            if self.listener.last_error is not None or loop.time() >= deadline:
                error = self.listener.last_error or "the service did not answer"
                await self.async_close()
                raise ConfigEntryNotReady(
                    f"Cannot connect to the BTicino service: {error}"
                )
            await asyncio.sleep(0.25)

        self._async_schedule_token_refresh()
        self._schedule_certificate_renewal()
        self._async_check_video_support()
        self.async_set_updated_data(self._maintenance_data())

    @callback
    def _async_check_video_support(self) -> None:
        """Without PyAV there is no video and no photo: say so, once."""
        async_delete_issue(self.hass, DOMAIN, self._video_issue_id)
        if not pyav_available():
            async_create_issue(
                self.hass,
                DOMAIN,
                self._video_issue_id,
                config_entry_id=self.entry.entry_id,
                is_fixable=False,
                issue_domain=DOMAIN,
                severity=IssueSeverity.WARNING,
                translation_key="video_unavailable",
            )

    async def async_close(self) -> None:
        """Disconnect and cancel everything."""
        self._closed = True
        await self.async_shutdown()
        for handle in (
            self._ring_off_cancel,
            self._call_progress_cancel,
            self._photo_later_cancel,
            self._photo_delay_cancel,
            self._preview_photo_cancel,
            self._connectivity_issue_cancel,
            self._token_refresh_cancel,
            self._cert_renew_cancel,
            self._save_cancel,
        ):
            self._cancel(handle)
        self._token_refresh_cancel = None
        self._cert_renew_cancel = None
        tasks = tuple(self._maintenance_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in (self._photo_task, self._preview_photo_task):
            if task is not None:
                task.cancel()
        if self._save_handle is not None:
            self._save_handle.cancel()
        await self._store.async_save(self._stored_data())
        await self.video.async_close()
        await self.listener.stop()

    async def _async_load_history(self) -> None:
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        records: list[CallRecord] = []
        for item in stored.get("calls") or []:
            if len(records) == HISTORY_SIZE:
                break
            try:
                records.append(CallRecord.from_dict(item))
            except (ValueError, TypeError, KeyError, binascii.Error):
                LOGGER.debug("Dropped an unreadable call from the history")
        self.calls = records
        selected = stored.get("selected_call_id")
        self.selected_call_id = selected if isinstance(selected, str) else None

    def _stored_data(self) -> dict[str, Any]:
        return {
            "calls": [call.to_dict() for call in self.calls],
            "selected_call_id": self.selected_call_id,
        }

    def _async_schedule_save(self) -> None:
        """Write the history shortly after it changed, so bursts cost one write."""
        if self._closed:
            return  # the history was written by async_close, or deleted with the entry
        self._cancel(self._save_cancel)
        self._save_cancel = async_call_later(self.hass, 0.5, self._async_save)

    async def _async_save(self, _now: datetime) -> None:
        self._cancel(self._save_cancel)
        self._save_cancel = None
        if self._closed:
            return
        self._save_handle = self.hass.async_create_task(
            self._store.async_save(self._stored_data())
        )

    # --- Maintenance ----------------------------------------------------------

    def _maintenance_data(self) -> dict[str, Any]:
        return {
            "token_expires_at": self.token_expires_at,
            "certificate_expires_at": self.certificate_expires_at,
            "connected": self.connected,
        }

    async def _async_update_data(self) -> dict[str, Any]:
        """Periodic maintenance: make sure the login stays valid."""
        if not self._closed and self.token.is_expired:
            try:
                await self.async_refresh_token()
            except BticinoError as err:
                raise UpdateFailed(
                    "BTicino credential maintenance unavailable"
                ) from err
        return self._maintenance_data()

    async def async_access_token(self) -> str:
        """Return a valid access token for the REST API."""
        token = self.token
        if token.is_expired:
            await self.async_refresh_token()
            token = self.token
        return token.access_token

    async def async_refresh_token(self, *, due: bool = False) -> None:
        """Get a new access token before the current one expires.

        ``due`` is set by the timer that was planned for the expiry: when it
        fires, the token is renewed without looking at the clock again.
        """
        async with self._refresh_lock:
            if self._closed:
                return
            token = self.token
            if not due and not token.is_expired:
                return
            try:
                refreshed = await self.auth.refresh(token.refresh_token)
            except BticinoAuthError as err:
                if self._closed:
                    return
                # The refresh token was revoked or expired: log in again.
                self.entry.async_start_reauth(self.hass)
                raise ConfigEntryAuthFailed("The BTicino login expired") from err
            except BticinoError as err:
                if self._closed:
                    return
                LOGGER.warning(
                    "Could not refresh the BTicino login token, "
                    "retrying in %s minutes: %s",
                    TOKEN_RETRY_SECONDS // 60,
                    err,
                )
                self._async_schedule_token_refresh(TOKEN_RETRY_SECONDS)
                raise
            if self._closed:
                return
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_TOKEN: refreshed.to_dict()}
            )
            self._async_schedule_token_refresh()

    def _async_schedule_token_refresh(self, delay: float | None = None) -> None:
        if self._closed:
            return
        self._cancel(self._token_refresh_cancel)
        if delay is None:
            delay = max(5.0, self.token.expires_at - REFRESH_SKEW - time.time())
        self._token_refresh_cancel = async_call_later(
            self.hass, delay, self._async_refresh_token_later
        )

    @callback
    def _async_refresh_token_later(self, _now: datetime) -> None:
        self._cancel(self._token_refresh_cancel)
        self._token_refresh_cancel = None
        if self._closed:
            return
        task = self.entry.async_create_background_task(
            self.hass, self._async_scheduled_refresh(), "BTicino token refresh"
        )
        self._maintenance_tasks.add(task)
        task.add_done_callback(self._maintenance_tasks.discard)

    async def _async_scheduled_refresh(self) -> None:
        # A failed login starts the reauthentication flow; nothing else to do.
        with suppress(ConfigEntryAuthFailed), suppress(BticinoError):
            await self.async_refresh_token(due=True)

    def _schedule_certificate_renewal(self, when: datetime | None = None) -> None:
        if self._closed:
            return
        self._cancel(self._cert_renew_cancel)
        now = dt_util.utcnow()
        if when is None:
            when = self.certificate_expires_at - CERTIFICATE_RENEW_BEFORE
        if when <= now:
            when = now + timedelta(seconds=5)
        self._cert_renew_cancel = async_track_point_in_utc_time(
            self.hass, self._async_certificate_due, when
        )

    @callback
    def _async_certificate_due(self, _now: datetime) -> None:
        self._cancel(self._cert_renew_cancel)
        self._cert_renew_cancel = None
        if self._closed:
            return
        task = self.entry.async_create_background_task(
            self.hass, self._async_scheduled_renewal(), "BTicino certificate renewal"
        )
        self._maintenance_tasks.add(task)
        task.add_done_callback(self._maintenance_tasks.discard)

    async def _async_scheduled_renewal(self) -> None:
        # A failed login starts the reauthentication flow; nothing else to do.
        with suppress(ConfigEntryAuthFailed):
            await self.async_renew_certificate()

    async def async_renew_certificate(self) -> None:
        """Ask BTicino for a new client certificate and reconnect with it."""
        if self._closed:
            return
        try:
            new_cert, new_key = await self._async_provision_certificate()
        except BticinoAuthError as err:
            if self._closed:
                return
            self.entry.async_start_reauth(self.hass)
            self._schedule_certificate_renewal(dt_util.utcnow() + timedelta(days=1))
            raise ConfigEntryAuthFailed(
                "Cannot renew the certificate: login expired"
            ) from err
        except BticinoError as err:
            if self._closed:
                return
            LOGGER.warning(
                "Could not renew the BTicino certificate, retrying in %s days: %s",
                CERTIFICATE_RECHECK_INTERVAL.days,
                err,
            )
            self._schedule_certificate_renewal(
                dt_util.utcnow() + CERTIFICATE_RECHECK_INTERVAL
            )
            return

        if self._closed:
            return
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_CLIENT_CERTIFICATE: new_cert,
                CONF_PRIVATE_KEY: new_key,
            },
        )
        self.cert_pem, self.key_pem = new_cert, new_key
        self.listener.update_certificates(new_cert, new_key)
        self.controls.update_certificates(new_cert, new_key)
        self.video.update_certificates(new_cert, new_key)
        await self.video.async_close()
        if self._closed:
            return
        await self.listener.stop()
        if self._closed:
            return
        await self.listener.start()
        if self._closed:
            await self.listener.stop()
            return
        self._schedule_certificate_renewal()
        self.async_set_updated_data(self._maintenance_data())

    async def _async_provision_certificate(self) -> tuple[str, str]:
        """Generate a key and a CSR, have it signed, and check what comes back."""
        plant = await self.api.async_get_plant(self.plant_id)
        owner_id = plant.get("ownerId")
        owner_email = plant.get("ownerEmail")
        if not isinstance(owner_id, str) or not owner_id:
            raise BticinoApiError("The plant has no owner id")
        sip_uri = f"sip:{owner_id}_{self.sip_client_id}@{self.gateway_id}.bs.iotleg.com"
        key_pem, csr = await self.hass.async_add_executor_job(
            partial(
                generate_key_and_csr,
                device_id=self.sip_client_id,
                owner_email=str(owner_email or ""),
                sip_uri=sip_uri,
            )
        )
        payload = build_provision_payload(
            csr,
            plant_id=self.plant_id,
            plant_name=plant.get("name"),
            owner_id=owner_id,
            owner_email=owner_email,
            plant_type=plant.get("type"),
            country=plant.get("country"),
        )
        cert_pem = certificate_pem(await self.api.async_provision_certificate(payload))
        if not await self.hass.async_add_executor_job(
            certificate_matches_key, cert_pem, key_pem
        ):
            raise BticinoApiError("The issued certificate does not match the new key")
        return cert_pem, key_pem

    # --- Connectivity repairs -------------------------------------------------

    async def _async_registered(self) -> None:
        async_delete_issue(self.hass, DOMAIN, self._issue_id)
        self._cancel(self._connectivity_issue_cancel)
        self._connectivity_issue_cancel = None
        self._async_notify()

    async def _async_disconnected(self) -> None:
        if self._closed:
            return
        self._async_set_ringing(False)
        await self._async_stop_preview()
        if self._closed:
            return
        if self._connectivity_issue_cancel is None:
            self._connectivity_issue_cancel = async_call_later(
                self.hass,
                CONNECTIVITY_ISSUE_AFTER_SECONDS,
                self._async_create_connectivity_issue,
            )
        self._async_notify()

    @callback
    def _async_create_connectivity_issue(self, _now: datetime) -> None:
        self._cancel(self._connectivity_issue_cancel)
        self._connectivity_issue_cancel = None
        if self._closed or self.connected:
            return
        async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=True,
            issue_domain=DOMAIN,
            severity=IssueSeverity.ERROR,
            translation_key="cannot_connect",
            translation_placeholders={
                "error": self.listener.last_error or "unknown error"
            },
        )

    # --- Calls (SIP events) ----------------------------------------------------

    async def _async_invite(self, call: IncomingCall) -> None:
        now = dt_util.utcnow()
        if (
            call.call_id == self._last_call_id
            and self._ring_started_at is not None
            and (now - self._ring_started_at).total_seconds() < RING_AUTO_OFF_SECONDS
        ):
            return  # The server repeats the INVITE of a call it already announced.
        self._last_call_id = call.call_id
        self._ring_started_at = now
        self.last_call_at = now
        self._async_set_ringing(True)
        self.calls.insert(0, CallRecord(call_id=call.call_id, time=now))
        del self.calls[HISTORY_SIZE:]
        self._async_schedule_save()
        await call.respond(180, "Ringing")

        if self.ring_preview and self.camera_id:
            # Video while it rings, like the app: the call is not accepted (183).
            started = await self.video.start_preview(
                call,
                username=self.account.username,
                user_agent=f"HomeAssistant-BTicino/{VERSION}",
            )
            if started and self.snapshot_on_ring:
                self._cancel(self._preview_photo_cancel)
                self._preview_photo_cancel = async_call_later(
                    self.hass,
                    PREVIEW_PHOTO_DELAY_SECONDS,
                    self._async_preview_photo_later,
                )

        if self.snapshot_on_ring and self.camera_id:
            self._photo_pending = True
            # While it rings the panel is busy: take the photo once the call is over.
            self._cancel(self._photo_later_cancel)
            self._photo_later_cancel = async_call_later(
                self.hass, RING_PHOTO_DELAY_SECONDS, self._async_photo_after_call
            )

        self._async_set_event(EVENT_RING, now)
        self._async_notify()

    async def _async_call_answered(self, call_id: str, reason: str) -> None:
        self._async_finish_call(answered=True, event_type=EVENT_ANSWERED_ELSEWHERE)

    async def _async_call_missed(self, call_id: str, reason: str) -> None:
        started = self._ring_started_at
        duration = (dt_util.utcnow() - started).total_seconds() if started else 99.0
        if duration < ANSWERED_ELSEWHERE_MAX_SECONDS:
            # BTicino also says "missed" when the indoor monitor answered: the
            # real timeout comes after about 30 seconds.
            self._async_finish_call(answered=True, event_type=EVENT_ANSWERED_ELSEWHERE)
        else:
            self._async_finish_call(answered=False, event_type=EVENT_MISSED_CALL)

    async def _async_call_ended(self, call_id: str, method: str) -> None:
        self._async_set_ringing(False)
        await self._async_stop_preview()
        self._async_photo_after_call()
        self._async_notify()

    @callback
    def _async_finish_call(self, *, answered: bool, event_type: str) -> None:
        self._async_set_ringing(False)
        record = self.calls[0] if self.calls else None
        if record is not None and record.outcome == OUTCOME_RINGING:
            record.outcome = OUTCOME_ANSWERED if answered else OUTCOME_MISSED
            self._async_schedule_save()
        if answered:
            self._async_set_call_in_progress(True)
        self._async_set_event(event_type, dt_util.utcnow())
        self._async_photo_after_call()

    @callback
    def _async_set_event(self, event_type: str, moment: datetime) -> None:
        self.last_event = (event_type, moment)
        self.event_sequence += 1
        self.hass.bus.async_fire(
            EVENT_CALL, {"event_type": event_type, "time": moment.isoformat()}
        )

    def _async_set_ringing(self, ringing: bool) -> None:
        self._cancel(self._ring_off_cancel)
        self._ring_off_cancel = None
        self.ringing = ringing
        if ringing:
            self._ring_off_cancel = async_call_later(
                self.hass, RING_AUTO_OFF_SECONDS, self._async_ring_off
            )

    @callback
    def _async_ring_off(self, _now: datetime) -> None:
        self._cancel(self._ring_off_cancel)
        self._ring_off_cancel = None
        self._async_set_ringing(False)
        self._async_photo_after_call()
        self._async_notify()

    def _async_set_call_in_progress(self, in_progress: bool) -> None:
        self._cancel(self._call_progress_cancel)
        self._call_progress_cancel = None
        self.call_in_progress = in_progress
        self.video.call_in_progress = in_progress
        if in_progress:
            self._call_progress_cancel = async_call_later(
                self.hass,
                CALL_IN_PROGRESS_AUTO_OFF_SECONDS,
                self._async_call_progress_off,
            )

    @callback
    def _async_call_progress_off(self, _now: datetime) -> None:
        self._async_set_call_in_progress(False)
        self._async_notify()

    async def _async_preview_ended(self, _reason: str) -> None:
        self._async_notify()

    async def _async_stop_preview(self) -> None:
        self._cancel(self._preview_photo_cancel)
        self._preview_photo_cancel = None
        if self._preview_photo_task is not None:
            self._preview_photo_task.cancel()
            self._preview_photo_task = None
        await self.video.stop_preview()

    # --- Photos ---------------------------------------------------------------

    @callback
    def _async_photo_after_call(self, _now: datetime | None = None) -> None:
        """The call is over: take the ring photo once the panel is free."""
        if not self._photo_pending:
            return
        self._photo_pending = False
        self._cancel(self._photo_later_cancel)
        self._photo_later_cancel = None
        # Three seconds of margin: with the dialog open, a phone reconnects to
        # the video when the ring stops.
        self._cancel(self._photo_delay_cancel)
        self._photo_delay_cancel = async_call_later(
            self.hass, 3.0, self._async_ring_photo_later
        )

    @callback
    def _async_ring_photo_later(self, _now: datetime) -> None:
        self._cancel(self._photo_delay_cancel)
        self._photo_delay_cancel = None
        self._photo_task = self.hass.async_create_task(
            self._async_ring_photo(), eager_start=True
        )

    async def _async_ring_photo(self) -> None:
        waited = 0.0
        while self.call_in_progress and waited < PHOTO_WAIT_FOR_FREE_PANEL_SECONDS:
            # Never force a snapshot while somebody talks on the monitor (SIP 486).
            await asyncio.sleep(3.0)
            waited += 3.0
        if not self.camera_id:
            return
        for attempt in range(2):
            try:
                if self.video.is_watching():
                    # Somebody watches: reuse that video instead of a second call.
                    photo = await self.video.async_snapshot(
                        prefer_live=True, timeout=25.0
                    )
                else:
                    photo = await self.video.async_snapshot(
                        timeout=SNAPSHOT_TIMEOUT_SECONDS
                    )
            except BticinoError as err:
                LOGGER.info("Ring photo not taken (%s)", err)
                photo = None
                if attempt == 0:
                    await asyncio.sleep(PHOTO_RETRY_DELAY_SECONDS)
                    continue
            if photo is not None and self._async_store_photo(
                photo, attach_to_call=True
            ):
                return

    @callback
    def _async_preview_photo_later(self, _now: datetime) -> None:
        self._cancel(self._preview_photo_cancel)
        self._preview_photo_cancel = None
        self._preview_photo_task = self.hass.async_create_task(
            self._async_preview_photo(), eager_start=True
        )

    async def _async_preview_photo(self) -> None:
        """Take the ring photo from the preview video, trying several frames."""
        for attempt in range(1, PREVIEW_PHOTO_ATTEMPTS + 1):
            if not self.video.preview_active:
                break
            try:
                photo = await self.video.async_snapshot(timeout=4.0)
            except BticinoError as err:
                LOGGER.debug("Preview photo attempt %s failed: %s", attempt, err)
                photo = None
            if photo is not None and self._async_store_photo(
                photo, attach_to_call=True
            ):
                self._photo_pending = False
                self._cancel(self._photo_later_cancel)
                self._photo_later_cancel = None
                return
            await asyncio.sleep(PREVIEW_PHOTO_RETRY_SECONDS)
        if not self.video.preview_active:
            self._async_photo_after_call()
        # Otherwise the photo taken after the call covers it.

    @callback
    def _async_store_photo(self, photo: bytes | None, *, attach_to_call: bool) -> bool:
        """Keep a photo as the last one, and add it to the call it belongs to."""
        if not photo or len(photo) < 128 or not photo.startswith(b"\xff\xd8"):
            return False
        self.last_photo = photo
        self.last_snapshot_at = dt_util.utcnow()
        if attach_to_call:
            record = self.calls[0] if self.calls else None
            if (
                record is not None
                and record.photo is None
                and (self.last_snapshot_at - record.time).total_seconds()
                < CALL_PHOTO_MAX_AGE_SECONDS
            ):
                record.photo = photo
        self._async_schedule_save()
        self._async_notify()
        return True

    async def async_take_snapshot(self) -> bytes:
        """Take a photo now (the snapshot button). It does not alter the history."""
        if not self.camera_id:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_camera"
            )
        try:
            photo = await self.video.async_snapshot(timeout=SNAPSHOT_TIMEOUT_SECONDS)
        except BticinoError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="snapshot_failed"
            ) from err
        self._async_store_photo(photo, attach_to_call=False)
        return photo

    # --- History --------------------------------------------------------------

    async def async_clear_history(self) -> None:
        """Delete every call and its photo."""
        self.calls.clear()
        self.selected_call_id = None
        self._async_schedule_save()
        self._async_notify()

    async def async_mark_calls_seen(self) -> None:
        """Mark every call as looked at."""
        for call in self.calls:
            call.unseen = False
        self._async_schedule_save()
        self._async_notify()

    async def async_select_call(self, call_id: str | None) -> None:
        """Choose the call whose photo the history camera shows."""
        self.selected_call_id = call_id
        self._async_schedule_save()
        self._async_notify()

    # --- Commands -------------------------------------------------------------

    async def async_open_lock(self, lock_id: str) -> None:
        """Send the open command for one of the locks found at set-up."""
        if lock_id not in self._lock_names:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unknown_lock"
            )
        now = time.monotonic()
        last = self._lock_opened_at.get(lock_id)
        if last is not None and now - last < OPEN_LOCK_MIN_INTERVAL_SECONDS:
            # A second tap (or a repeated automation) must not send the same
            # command to the bus twice: the lock is being opened already.
            LOGGER.debug("Open command for lock %s repeated too soon", lock_id[:4])
            return
        # Claim the slot before the command leaves: a second press while the
        # first is still on the wire must see it as "just sent", not as free.
        self._lock_opened_at[lock_id] = now
        try:
            await self.controls.open_lock(lock_id)
        except BticinoError as err:
            self._lock_opened_at.pop(lock_id, None)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="open_failed"
            ) from err
        lock_name = self._lock_names[lock_id]
        self.hass.bus.async_fire(
            EVENT_LOCK_OPENED,
            {
                ATTR_LOCK_ID: lock_id,
                ATTR_LOCK_NAME: lock_name,
                # The entity is not there while the user keeps it disabled.
                "entity_id": er.async_get(self.hass).async_get_entity_id(
                    "button",
                    DOMAIN,
                    f"{self.plant_id}_{lock_button_suffix(lock_name)}",
                ),
            },
        )

    async def async_set_ring_preview(self, enabled: bool) -> None:
        """Store the video preview setting (it applies from the next ring)."""
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_RING_PREVIEW: enabled}
        )
        self._async_notify()
