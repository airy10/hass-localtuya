"""Smart Life QR-code cloud auth (tuya-device-sharing-sdk) for LocalTuya.

Drop-in replacement for the legacy IoT-Platform login (``TuyaCloudApi``):
the user scans a QR with the Smart Life app one single time; the resulting
session is persisted in a HA Store and reused on subsequent flows/runs.

The ``SharingCloud`` exposes the same surface the rest of the integration
consumes from ``TuyaCloudApi`` (``device_list``, ``async_get_devices_list``,
``async_get_device_functions``, ...) so it can be swapped in transparently.

Ported from constantini21/tuya-ble-selfhost commit
109ef439d0534de3ab5a27a816fe5ec952d73a05 ("feat: login por QR do Smart Life
(tuya-device-sharing-sdk)", 2026-08-07, MIT) - ``custom_components/tuya_ble/
sharing.py`` - and adapted to the localtuya hub model (cloud_session per config
entry instead of per-device credentials).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from Crypto.Cipher import AES
from tuya_sharing import LoginControl, Manager

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..const import (
    CONF_SHARING_DATA,
    CONF_USER_CODE,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .tuya_ble_lib import SERVICE_UUID
from .tuya_ble_lib.const import MANUFACTURER_DATA_ID

_LOGGER = logging.getLogger(__name__)

# Same public client id/schema used by the official HA Tuya integration.
TUYA_CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
TUYA_SCHEMA = "haauthorize"

CONF_TERMINAL_ID = "terminal_id"
CONF_ENDPOINT = "endpoint"
CONF_TOKEN_INFO = "token_info"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"

# At HA boot the network route is often not ready yet, so the SDK's internal
# access-token refresh (``CustomerApi.refresh_access_token_if_need``) can fail
# silently (the exception is swallowed there) and the request goes out signed
# with the stale token -> the server answers "token is expired"/"sign invalid"
# even though the refresh token is still perfectly valid. Retry a few times
# with backoff before classifying the failure.
#
# Failure classes matter: network errors must NEVER kill the session (core
# tuya raises ConfigEntryNotReady instead of demanding re-auth), while genuine
# auth rejections get one extra chance by rebuilding from the newest tokens in
# the shared Store - guarding against the single-use refresh-token rotation
# race between concurrent Managers of the same Smart Life account.
SHARING_CONNECT_ATTEMPTS = 3
SHARING_RETRY_DELAYS = (5, 15)

# Server messages that mean the session itself was rejected.
AUTH_ERROR_MARKERS = ("sign invalid", "token is expired", "invalid refresh token")


def is_auth_error(err: Any) -> bool:
    """Whether an exception/message indicates the session was rejected."""
    text = str(err or "").lower()
    return any(marker in text for marker in AUTH_ERROR_MARKERS)


def decode_uuid_from_advertisement(service_info: Any) -> str | None:
    """Extract the device uuid from the BLE advertisement.

    Mirrors the pairing logic in ``core/tuya_ble_lib/tuya_ble.py``: the AES
    key is ``md5(product_id)`` (from ``service_data[1:]``) and the encrypted
    uuid lives in ``manufacturer_data[6:]``.
    """
    try:
        service_data = (service_info.service_data or {}).get(SERVICE_UUID)
        manufacturer_data = (service_info.manufacturer_data or {}).get(
            MANUFACTURER_DATA_ID
        )
        if (
            not service_data
            or len(service_data) < 2
            or service_data[0] != 0
            or not manufacturer_data
            or len(manufacturer_data) <= 6
        ):
            return None
        raw_product_id = bytes(service_data[1:])
        key = hashlib.md5(raw_product_id).digest()
        cipher = AES.new(key, AES.MODE_CBC, key)
        raw_uuid = cipher.decrypt(bytes(manufacturer_data[6:]))
        return raw_uuid.decode("utf-8")
    except Exception:
        _LOGGER.debug("BLE advertisement without decodable uuid", exc_info=True)
        return None


class _StoreTokenListener:
    """Persist renewed tokens back into the Store."""

    def __init__(self, sharing: "SharingCloud") -> None:
        self._sharing = sharing

    def update_token(self, token_info: dict[str, Any]) -> None:
        self._sharing.schedule_token_update(token_info)


class SharingCloud:
    """Cloud session via the sharing SDK, with the token persisted."""

    def __init__(
        self, hass: HomeAssistant, auth_blob: dict[str, Any] | None = None
    ) -> None:
        self._hass = hass
        # Single Store holding ALL persisted sessions as {user_code: auth_blob},
        # so multiple LocalTuya instances (different Smart Life accounts) can
        # coexist without clobbering each other's tokens.
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._auth: dict[str, Any] | None = auth_blob
        self._qr_code: str | None = None
        self.user_code: str | None = None
        self.device_list: dict[str, dict[str, Any]] = {}
        self._manager = None
        self._login_control = None

    @property
    def auth_blob(self) -> dict[str, Any] | None:
        """The persisted sharing session (user_code + token_info, ...)."""
        return self._auth

    @property
    def qr_code(self) -> str | None:
        """The last generated QR token from Tuya."""
        return self._qr_code

    @property
    def uid(self) -> str | None:
        """The Smart Life user id of the authorized sharing session."""
        if not self._auth:
            return None
        return self._auth.get(CONF_TOKEN_INFO, {}).get("uid")

    async def _get_login_control(self):
        if self._login_control is None:
            self._login_control = LoginControl()
        return self._login_control

    async def _get_manager(self):
        if self._manager is None and self._auth:
            self._manager = Manager(
                TUYA_CLIENT_ID,
                self._auth[CONF_USER_CODE],
                self._auth[CONF_TERMINAL_ID],
                self._auth[CONF_ENDPOINT],
                self._auth[CONF_TOKEN_INFO],
                _StoreTokenListener(self),
            )
        return self._manager

    async def _async_load_sessions(self) -> dict[str, dict[str, Any]]:
        """Load all persisted sessions as {user_code: auth_blob}.

        Migrates the pre-multi-instance format (a single flat auth blob)
        transparently.
        """
        data = await self._store.async_load()
        if not data:
            return {}
        if CONF_USER_CODE in data and CONF_TOKEN_INFO in data:
            user_code = data[CONF_USER_CODE]
            return {user_code: data}
        return data

    async def _async_save_sessions(self, sessions: dict[str, dict[str, Any]]) -> None:
        await self._store.async_save(sessions)

    async def async_restore(self) -> bool:
        """Restore a persisted sharing session."""
        if self._auth is not None:
            return bool(self._auth.get(CONF_TOKEN_INFO))
        sessions = await self._async_load_sessions()
        if not sessions:
            return False
        if len(sessions) > 1:
            _LOGGER.info(
                "Multiple Smart Life sessions stored (%s); pick one via QR login",
                ", ".join(sessions),
            )
            return False
        self._auth = next(iter(sessions.values()))
        self.user_code = self._auth.get(CONF_USER_CODE)
        return True

    async def async_get_qr_code(self, user_code: str) -> str | None:
        """Request a QR code from Tuya for the given Smart Life user code."""
        login = await self._get_login_control()
        response = await self._hass.async_add_executor_job(
            login.qr_code, TUYA_CLIENT_ID, TUYA_SCHEMA, user_code
        )
        if response.get("success", False):
            self.user_code = user_code
            self._qr_code = response["result"]["qrcode"]
            return self._qr_code
        _LOGGER.warning("Failed to generate QR code: %s", response)
        return None

    async def async_login(self) -> bool:
        """Check whether the QR was authorized and persist the session."""
        if not self._qr_code or not self.user_code:
            return False
        login = await self._get_login_control()
        success, info = await self._hass.async_add_executor_job(
            login.login_result,
            self._qr_code,
            TUYA_CLIENT_ID,
            self.user_code,
        )
        if not success:
            _LOGGER.warning("QR login failed: %s", info)
            return False
        self._auth = {
            CONF_USER_CODE: self.user_code,
            CONF_TERMINAL_ID: info[CONF_TERMINAL_ID],
            CONF_ENDPOINT: info[CONF_ENDPOINT],
            "username": info.get("username", "Smart Life"),
            CONF_TOKEN_INFO: {
                "t": info["t"],
                "uid": info["uid"],
                "expire_time": info["expire_time"],
                CONF_ACCESS_TOKEN: info[CONF_ACCESS_TOKEN],
                CONF_REFRESH_TOKEN: info[CONF_REFRESH_TOKEN],
            },
        }
        sessions = await self._async_load_sessions()
        sessions[self.user_code] = self._auth
        await self._async_save_sessions(sessions)
        return True

    def schedule_token_update(self, token_info: dict[str, Any]) -> None:
        """Queue persistence of refreshed tokens back to the Store."""
        if not self._auth or not self.user_code:
            return
        self._auth[CONF_TOKEN_INFO] = token_info

        async def _save() -> None:
            sessions = await self._async_load_sessions()
            sessions[self.user_code] = self._auth
            await self._async_save_sessions(sessions)
            await self._update_entry_tokens(token_info)

        self._hass.add_job(_save)

    async def _update_entry_tokens(self, token_info: dict[str, Any]) -> None:
        """Refresh CONF_SHARING_DATA in every entry using this session."""
        user_code = self._auth.get(CONF_USER_CODE)
        if not user_code:
            return
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            sharing = entry.data.get(CONF_SHARING_DATA)
            if not sharing or sharing.get(CONF_USER_CODE) != user_code:
                continue
            new_data = {
                **entry.data,
                CONF_SHARING_DATA: {**sharing, CONF_TOKEN_INFO: token_info},
            }
            self._hass.config_entries.async_update_entry(entry, data=new_data)

    async def async_forget_session(self, user_code: str) -> None:
        """Drop a persisted session from the Store (entry removal cleanup)."""
        sessions = await self._async_load_sessions()
        if user_code not in sessions:
            return
        sessions.pop(user_code)
        await self._async_save_sessions(sessions)
        _LOGGER.info("Removed stored Smart Life session for %s", user_code)

    async def async_connect(self) -> tuple[bool | str, str]:
        """Restore the session and load the device list.

        Returns ``(True, 'ok')``, ``("cloud_unavailable", ...)`` for plain
        network problems (local control is unaffected, no re-auth needed), or
        ``("device_list_failed", ...)`` when the session itself was rejected
        even after repairing from the newest stored tokens.
        """
        if not await self.async_restore():
            _LOGGER.warning("No persisted sharing session to restore.")
            return "authentication_failed", "no_sharing_session"

        manager = await self._get_manager()
        last_err = await self._update_device_cache_with_retry(manager)

        if last_err is not None:
            if not is_auth_error(last_err):
                # Network trouble, NOT an expired session: never demand a QR
                # re-scan for this. The next on-demand use will simply retry.
                return "cloud_unavailable", f"session_error: {last_err}"
            if await self._repair_session_from_store():
                _LOGGER.info("Smart Life session rebuilt from newest stored tokens")
                await self._update_entry_tokens(self._auth[CONF_TOKEN_INFO])
                manager = await self._get_manager()
                if (
                    err := await self._update_device_cache_with_retry(manager)
                ) is not None:
                    return "device_list_failed", f"session_error: {err}"
            else:
                return "device_list_failed", f"session_error: {last_err}"

        self._refresh_device_list(manager)
        _LOGGER.info("Sharing cloud connected (%d devices)", len(self.device_list))
        return True, "ok"

    async def async_get_devices_list(self, force_update: bool = False) -> str | None:
        """Populate ``device_list`` from the sharing account homes."""
        manager = await self._get_manager()
        if manager is None:
            return _LOGGER.debug("No sharing session to list devices for")
        if (err := await self._update_device_cache_with_retry(manager)) is not None:
            return err

        self._refresh_device_list(manager)
        return "ok"

    def _refresh_device_list(self, manager) -> None:
        """Rebuild ``device_list`` from the SDK's ``device_map``.

        Each device is converted on its own, so one malformed or unsupported
        ``CustomerDevice`` is skipped instead of aborting the whole inventory.
        The new list replaces the previous one in a single assignment, so a
        failure part-way never leaves a half-built ``device_list`` behind.
        The skip is logged with the device id and the error type only: the
        SDK object (and some error messages) would expose its ``local_key``.
        """
        devices: dict[str, dict[str, Any]] = {}
        for device in list(manager.device_map.values()):
            try:
                device_dict = self._device_to_dict(device)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning(
                    "Skipping unsupported Tuya cloud device %s (%s)",
                    getattr(device, "id", "<no id>"),
                    type(err).__name__,
                )
                continue
            devices[device_dict["id"]] = device_dict
        self.device_list = devices

    async def _update_device_cache_with_retry(self, manager) -> str | None:
        """Run ``update_device_cache``, retrying transient boot-time failures.

        Returns ``None`` on success or the error string after the final attempt.
        """
        last_err: Exception | None = None
        for attempt in range(SHARING_CONNECT_ATTEMPTS):
            try:
                await self._hass.async_add_executor_job(manager.update_device_cache)
                if attempt:
                    _LOGGER.info("Sharing cloud reachable again after retry")
                return None
            except Exception as err:
                last_err = err
                if attempt >= len(SHARING_RETRY_DELAYS):
                    break
                delay = SHARING_RETRY_DELAYS[attempt]
                _LOGGER.info(
                    "Sharing cloud request failed (%s); retrying in %ds "
                    "(attempt %d/%d)",
                    err,
                    delay,
                    attempt + 1,
                    SHARING_CONNECT_ATTEMPTS,
                )
                await asyncio.sleep(delay)

        if is_auth_error(last_err):
            _LOGGER.warning("Sharing session rejected: %s", last_err)
        else:
            _LOGGER.warning("Sharing cloud unreachable: %s", last_err)
        return f"session_error: {last_err}"

    async def _repair_session_from_store(self) -> bool:
        """Adopt the newest stored token pair for this user_code.

        Refresh tokens are single-use: whenever two Managers of the same
        account exist (e.g. two LocalTuya instances, or a config flow racing a
        setup), the first rotation invalidates the other's copy even though
        the session is healthy. The Store always holds the latest pair written
        by any instance's token listener, so rebuilding the Manager from it
        self-heals those races without any user interaction.
        """
        if not self._auth:
            return False
        user_code = self._auth.get(CONF_USER_CODE)
        sessions = await self._async_load_sessions()
        fresh = sessions.get(user_code)
        if (
            not fresh
            or fresh.get(CONF_TOKEN_INFO) == self._auth.get(CONF_TOKEN_INFO)
            or not fresh.get(CONF_TOKEN_INFO)
        ):
            return False
        self.user_code = user_code
        self._auth = fresh
        self._manager = None  # force a Manager rebuild with the fresh tokens
        return True

    @staticmethod
    def _device_to_dict(device) -> dict[str, Any]:
        """Map a sharing ``CustomerDevice`` to the localtuya device shape.

        The SDK builds ``CustomerDevice`` straight from the API payload, so a
        field the cloud omits is a missing attribute, not ``None`` (e.g. BLE
        mesh gateways have no ``local_key``). Only ``id`` is required; a
        missing, null or empty ``local_key`` becomes ``None`` so consumers can
        test it for truthiness.

        Raises:
            ValueError: the device has no id.
        """
        if not (device_id := getattr(device, "id", None)):
            raise ValueError("cloud device without id")
        return {
            "id": device_id,
            "name": getattr(device, "name", None) or device_id,
            "local_key": getattr(device, "local_key", None) or None,
            "category": getattr(device, "category", "") or "",
            "product_id": getattr(device, "product_id", "") or "",
            "product_name": getattr(device, "product_name", "") or "",
            "model": getattr(device, "model", "") or "",
            "uuid": getattr(device, "uuid", ""),
            "online": getattr(device, "online", False),
            "sub": getattr(device, "sub", False),
        }

    def _dp_id_for_code(self, device, dpcode: str) -> int | None:
        """Resolve a dpcode to its dp_id via the cloud function/status mapping."""
        for mapping in (device.function, device.status_range):
            f = mapping.get(dpcode)
            if f is not None and getattr(f, "dp_id", None) is not None:
                return f.dp_id
        # Fallback: local_strategy maps dpId -> status_code.
        if local_strategy := getattr(device, "local_strategy", None):
            for dp_id, meta in local_strategy.items():
                if meta.get("status_code") == dpcode:
                    return dp_id
        return None

    def _device_specs(self, device) -> dict[str, Any]:
        """Return functions/status_range shaped like the specifications API."""
        functions = [
            {
                "dp_id": self._dp_id_for_code(device, code),
                "code": f.code,
                "type": f.type,
                "values": f.values,
            }
            for code, f in (device.function or {}).items()
        ]
        status = [
            {
                "dp_id": self._dp_id_for_code(device, code),
                "code": s.code,
                "type": s.type,
                "values": s.values,
            }
            for code, s in (device.status_range or {}).items()
        ]
        return {"functions": functions, "status": status}

    async def async_get_device_specifications(
        self, device_id: str, force_update: bool = False
    ) -> tuple[dict[str, Any], str]:
        """Return the DP functions/status specs for a device."""
        manager = await self._get_manager()
        device = manager.device_map.get(device_id) if manager else None
        if device is None:
            return {}, f"Error: device {device_id} not in sharing device list"
        return self._device_specs(device), "ok"

    async def async_get_device_factory_infos(self, device_id: str):
        """Legacy-only: sharing session matches devices by uuid, not MAC."""
        return "", "not_available"

    async def async_get_device_functions(self, device_id: str) -> dict[str, dict]:
        """Build the localtuya ``dps_data`` shape (keyed by str dp_id)."""
        manager = await self._get_manager()
        device = manager.device_map.get(device_id) if manager else None
        if device is None:
            return {}
        dps_data: dict[str, dict] = {}
        for code, f in (device.function or {}).items():
            dp_id = self._dp_id_for_code(device, code)
            if dp_id is None:
                continue
            dps_data[str(dp_id)] = {
                "code": f.code,
                "type": f.type,
                "values": f.values,
                "accessMode": "rw",
            }
        for code, s in (device.status_range or {}).items():
            dp_id = self._dp_id_for_code(device, code)
            if dp_id is None:
                continue
            existing = dps_data.get(str(dp_id), {})
            existing.update(
                {
                    "code": s.code,
                    "type": s.type,
                    "values": s.values,
                    "accessMode": "ro",
                }
            )
            dps_data[str(dp_id)] = existing
        if device_id in self.device_list:
            self.device_list[device_id]["dps_data"] = dps_data
        return dps_data

    async def async_get_devices_dps_query(self) -> str:
        """Populate dps_data for every device from functions/status_range."""
        for dev_id in self.device_list:
            dps_data = await self.async_get_device_functions(dev_id)
            if dps_data:
                self.device_list[dev_id]["dps_data"] = dps_data
        return "ok"

    async def async_get_scenes(self) -> list[Any]:
        """Return the home scenes of the sharing account.

        Mirrors core tuya's ``manager.query_scenes`` (scene.py:31): scene
        support requires a sharing session (the legacy ``TuyaCloudApi`` IoT
        platform has no scene endpoint), so this returns an empty list when
        no sharing session is available.
        """
        manager = await self._get_manager()
        if manager is None:
            return []
        return await self._hass.async_add_executor_job(manager.query_scenes)

    async def async_trigger_scene(self, home_id: str, scene_id: str) -> None:
        """Trigger a home scene by id (mirrors core ``trigger_scene``)."""
        manager = await self._get_manager()
        if manager is None:
            return
        await self._hass.async_add_executor_job(
            manager.trigger_scene, home_id, scene_id
        )

    @property
    def token_validate(self) -> bool:
        """Return whether the sharing session is available (SDK refreshes internally)."""
        return self._auth is not None
