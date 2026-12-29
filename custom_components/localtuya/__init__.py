"""The LocalTuya integration."""

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import time
from datetime import timedelta
from typing import Any, NamedTuple

import homeassistant.helpers.config_validation as cv
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.entity_registry as er
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_DEVICES,
    CONF_DEVICE_ID,
    CONF_ENTITIES,
    CONF_HOST,
    CONF_ID,
    CONF_PLATFORM,
    CONF_REGION,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_RELOAD,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .coordinator import TuyaDevice, HassLocalTuyaData, TuyaCloudApi
from .config_flow import ENTRIES_VERSION
from .const import (
    ATTR_UPDATED_AT,
    AUTH_METHOD_SHARING,
    CONF_AUTH_METHOD,
    CONF_GATEWAY_ID,
    CONF_NODE_ID,
    CONF_NO_CLOUD,
    CONF_PRODUCT_KEY,
    CONF_SHARING_DATA,
    CONF_USER_CODE,
    CONF_USER_ID,
    DATA_DISCOVERY,
    DEVICE_CLOUD_DATA,
    DOMAIN,
    PLATFORMS,
)
from .core.sharing_cloud import SharingCloud, is_auth_error

from .const import get_device_key
from .core.quirks import QUIRKS_REGISTRY
from .discovery import TuyaDiscovery

_LOGGER = logging.getLogger(__name__)

CONF_DP = "dp"
CONF_VALUE = "value"

SERVICE_SET_DP = "set_dp"
SERVICE_SET_DP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Optional(CONF_DP): int,
        vol.Required(CONF_VALUE): object,
    }
)

SERVICE_UPDATE_DPS = "update_dps"
SERVICE_UPDATE_DPS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Optional("dps"): list,
    }
)


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the LocalTuya integration component."""
    hass.data.setdefault(DOMAIN, {})

    # User quirk files (<config>/localtuya_quirks/*.py), mirroring core's
    # register_tuya_quirks(config/tuya_quirks). Runs before any entry sets up
    # so quirks are in place when device specs are patched. Imported in an
    # executor thread: user modules may do arbitrary work.
    await hass.async_add_executor_job(
        QUIRKS_REGISTRY.load_custom_quirks,
        str(Path(hass.config.config_dir) / "localtuya_quirks"),
    )

    current_entries = hass.config_entries.async_entries(DOMAIN)
    device_cache = {}

    async def _handle_reload(service: ServiceCall):
        """Handle reload service call."""
        _LOGGER.info("Service %s.reload called: reloading integration", DOMAIN)

        current_entries = hass.config_entries.async_entries(DOMAIN)

        reload_tasks = [
            hass.config_entries.async_reload(entry.entry_id)
            for entry in current_entries
        ]
        await asyncio.gather(*reload_tasks)

    async def _handle_set_dp(event: ServiceCall):
        """Handle set_dp service call."""
        dev_id = event.data[CONF_DEVICE_ID]
        entry: ConfigEntry = async_config_entry_by_device_id(hass, dev_id)
        if not entry or not entry.entry_id:
            raise HomeAssistantError("unknown device id")

        host = get_device_key(entry.data[CONF_DEVICES][dev_id])
        if node_id := entry.data[CONF_DEVICES][dev_id].get(CONF_NODE_ID):
            host = f"{host}_{node_id}"
        device: TuyaDevice = hass.data[DOMAIN][entry.entry_id].devices[host]
        if not device.connected:
            raise HomeAssistantError("not connected to device")
        value = event.data[CONF_VALUE]
        if isinstance(value, dict):
            await device.set_dps(value)
        else:
            await device.set_dp(value, event.data[CONF_DP])

    async def _handle_update_dps(event: ServiceCall):
        """Handle update_dps service call - sends UPDATEDPS (0x12) command."""
        dev_id = event.data[CONF_DEVICE_ID]
        entry: ConfigEntry = async_config_entry_by_device_id(hass, dev_id)
        if not entry or not entry.entry_id:
            raise HomeAssistantError("unknown device id")

        host = get_device_key(entry.data[CONF_DEVICES][dev_id])
        if node_id := entry.data[CONF_DEVICES][dev_id].get(CONF_NODE_ID):
            host = f"{host}_{node_id}"
        device: TuyaDevice = hass.data[DOMAIN][entry.entry_id].devices[host]
        if not device.connected:
            raise HomeAssistantError("not connected to device")

        dps = event.data.get("dps")
        try:
            await device.interface.update_dps(dps=dps, cid=device._node_id)
        except TimeoutError:
            pass

    def _device_discovered(device: dict):
        """Update address of device if it has changed."""
        device_ip = device["ip"]
        device_id = device["gwId"]
        product_key = device.get("productKey")
        # If device is not in cache, check if a config entry exists
        entry: ConfigEntry = async_config_entry_by_device_id(hass, device_id)

        if entry is None:
            return

        if device_id not in device_cache or device_id not in device_cache.get(
            device_id, {}
        ):
            if entry and device_id in entry.data[CONF_DEVICES]:
                # Save address from config entry in cache to trigger
                # potential update below
                host_ip = entry.data[CONF_DEVICES][device_id][CONF_HOST]
                device_cache[device_id] = {device_id: host_ip}

        for subdev_id, dev_config in entry.data[CONF_DEVICES].items():
            if dev_config.get(CONF_NODE_ID):
                if gateway_id := dev_config.get(CONF_GATEWAY_ID):
                    if entry and device_id == gateway_id:
                        device_cache[device_id] = device_cache.get(device_id, {})
                        device_cache[device_id].update(
                            {subdev_id: dev_config.get(CONF_HOST)}
                        )

        if device_id not in device_cache:
            return
        if not entry.state == ConfigEntryState.LOADED:
            return

        # hass.create_task(hass_data.cloud_data.async_get_devices_list())
        new_devices = dict(entry.data[CONF_DEVICES])
        updated = False
        for dev_id, host in device_cache[device_id].items():
            if dev_id not in new_devices:
                continue
            dev_entry = new_devices[dev_id]
            product_key_changed = (
                isinstance(product_key, str)
                and bool(product_key)
                and bool(dev_entry.get(CONF_PRODUCT_KEY))
                and dev_entry[CONF_PRODUCT_KEY] != product_key
            )
            if host != device_ip or product_key_changed:
                # Deep-copy: async_update_entry must be able to diff old vs new
                # data; mutating entry.data in place breaks that.
                new_devices[dev_id] = dev_entry = dict(dev_entry)
                if host != device_ip:
                    updated = True
                    dev_entry[CONF_HOST] = device_ip
                    device_cache[device_id][dev_id] = device_ip

                if product_key_changed:
                    updated = True
                    dev_entry[CONF_PRODUCT_KEY] = product_key
        # Update settings if something changed, otherwise try to connect. Updating
        # settings triggers a reload of the config entry, which tears down the device
        # so no need to connect in that case.
        if updated:
            _LOGGER.debug(
                "Updating keys for device %s: %s %s", device_id, device_ip, product_key
            )
            new_data = {**entry.data, CONF_DEVICES: new_devices}
            new_data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))
            hass.config_entries.async_update_entry(entry, data=new_data)

    @callback
    def _shutdown(event):
        """Clean up resources when shutting down."""
        discovery.close()

    hass.services.async_register(DOMAIN, SERVICE_RELOAD, _handle_reload)

    hass.services.async_register(
        DOMAIN, SERVICE_SET_DP, _handle_set_dp, schema=SERVICE_SET_DP_SCHEMA
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_DPS,
        _handle_update_dps,
        schema=SERVICE_UPDATE_DPS_SCHEMA,
    )

    discovery = TuyaDiscovery(_device_discovered)
    try:
        await discovery.start()
        hass.data[DOMAIN][DATA_DISCOVERY] = discovery
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _shutdown)
        hass.async_create_background_task(
            discovery.async_discover(hass), "localtuya-initial-discovery"
        )
    except Exception:  # pylint: disable=broad-except
        discovery.close()
        _LOGGER.exception("failed to set up discovery")

    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Migrate old entries merging all of them in one."""
    new_version = ENTRIES_VERSION
    if config_entry.version == 1:
        # This an old version of original integration: its data layout is not
        # migratable here, fail the migration so HA flags the entry instead
        # of crashing inside the v3 branch below.
        _LOGGER.error(
            "Entry %s uses unsupported config version 1; "
            "remove and re-add the integration.",
            config_entry.entry_id,
        )
        return False
    # Update to version 3
    if config_entry.version == 2:
        # Switch config flow to selectors convert DP IDs from int to str require HA 2022.4.
        _LOGGER.debug("Migrating config entry from version %s", config_entry.version)
        new_data = config_entry.data.copy()
        for device in new_data[CONF_DEVICES]:
            i = 0
            for _ent in new_data[CONF_DEVICES][device][CONF_ENTITIES]:
                ent_items = {}
                for k, v in _ent.items():
                    ent_items[k] = str(v) if type(v) is int else v
                new_data[CONF_DEVICES][device][CONF_ENTITIES][i].update(ent_items)
                i = i + 1
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=3)
    # Update to version 4
    if config_entry.version <= 3:
        # Convert values and friendly name values to dict.
        from .const import (
            Platform,
            CONF_OPTIONS,
            CONF_HVAC_MODE_SET,
            CONF_HVAC_ACTION_SET,
            CONF_PRESET_SET,
            CONF_SCENE_VALUES,
            # Deprecated
            CONF_SCENE_VALUES_FRIENDLY,
            CONF_OPTIONS_FRIENDLY,
            CONF_HVAC_ADD_OFF,
        )
        from .climate import (
            RENAME_HVAC_MODE_SETS,
            RENAME_ACTION_SETS,
            RENAME_PRESET_SETS,
            HVAC_OFF,
        )

        def convert_str_to_dict(list1: str, list2: str = ""):
            to_dict = {}
            if not isinstance(list1, str):
                return list1
            list1, list2 = list1.replace(";", ","), list2.replace(";", ",")
            v, v_fn = list1.split(","), list2.split(",")
            for k in range(len(v)):
                to_dict[v[k]] = (
                    v_fn[k] if k < len(v_fn) and v_fn[k] else v[k].capitalize()
                )
            return to_dict

        new_data = config_entry.data.copy()
        for device in new_data[CONF_DEVICES]:
            current_entity = 0
            for entity in new_data[CONF_DEVICES][device][CONF_ENTITIES]:
                new_entity_data = {}
                if entity[CONF_PLATFORM] == Platform.SELECT:
                    # Merge 2 Lists Values and Values friendly names into dict.
                    v_fn = entity.get(CONF_OPTIONS_FRIENDLY, "")
                    if v := entity.get(CONF_OPTIONS):
                        new_entity_data[CONF_OPTIONS] = convert_str_to_dict(v, v_fn)
                if entity[CONF_PLATFORM] == Platform.LIGHT:
                    v_fn = entity.get(CONF_SCENE_VALUES_FRIENDLY, "")
                    if v := entity.get(CONF_SCENE_VALUES):
                        new_entity_data[CONF_SCENE_VALUES] = convert_str_to_dict(
                            v, v_fn
                        )
                if entity[CONF_PLATFORM] == Platform.CLIMATE:
                    # Merge 2 Lists Values and Values friendly names into dict.
                    climate_to_dict = {}
                    for conf, new_values in (
                        (CONF_HVAC_MODE_SET, RENAME_HVAC_MODE_SETS),
                        (CONF_HVAC_ACTION_SET, RENAME_ACTION_SETS),
                        (CONF_PRESET_SET, RENAME_PRESET_SETS),
                    ):
                        climate_to_dict[conf] = {}
                        if hvac_set := entity.get(conf, ""):
                            if entity.get(CONF_HVAC_ADD_OFF, False):
                                if conf == CONF_HVAC_MODE_SET:
                                    climate_to_dict[conf].update(HVAC_OFF)
                            if not isinstance(conf, str):
                                continue
                            hvac_set = hvac_set.replace("/", ",")
                            for i in hvac_set.split(","):
                                for k, v in new_values.items():
                                    if i in k:
                                        new_v = True if i == "True" else i
                                        new_v = False if i == "False" else new_v
                                        climate_to_dict[conf].update({v: new_v})
                    new_entity_data = climate_to_dict
                new_data[CONF_DEVICES][device][CONF_ENTITIES][current_entity].update(
                    new_entity_data
                )
                current_entity += 1
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=4)

    if config_entry.version >= new_version:
        _LOGGER.debug(
            "Entry %s already at version %s.", config_entry.entry_id, new_version
        )
        return True

    _LOGGER.info(
        "Entry %s successfully migrated to version %s.",
        config_entry.entry_id,
        new_version,
    )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up LocalTuya integration from a config entry."""
    if entry.version < ENTRIES_VERSION:
        _LOGGER.debug(
            "Skipping setup for entry %s since its version (%s) is old",
            entry.entry_id,
            entry.version,
        )
        return False

    if entry.data.get(CONF_AUTH_METHOD) == AUTH_METHOD_SHARING:
        tuya_api = SharingCloud(hass, entry.data.get(CONF_SHARING_DATA))
        # The Smart Life session is persisted, so it survives restarts without
        # any user action. Cloud is only a helper (specs hydration, discovery,
        # auto-config): touch it at startup ONLY while some enabled device
        # still lacks its cached cloud data. Local control never needs it.
        # An entry with no devices yet skips cloud entirely - the options-
        # flow / add-device flows populate ``device_list`` on demand.
        no_cloud = not _missing_cloud_specs(hass, entry)
        if no_cloud:
            _LOGGER.info(
                "%s: All devices have cached cloud specs; skipping the "
                "Smart Life cloud sync (cloud is only used on demand to "
                "discover/auto-configure devices)",
                entry.title,
            )
    else:
        region = entry.data[CONF_REGION]
        client_id = entry.data[CONF_CLIENT_ID]
        secret = entry.data[CONF_CLIENT_SECRET]
        user_id = entry.data[CONF_USER_ID]
        tuya_api = TuyaCloudApi(region, client_id, secret, user_id)
        no_cloud = entry.data.get(CONF_NO_CLOUD, True)

    if no_cloud:
        _LOGGER.info(f"Cloud API account not configured.")
    else:
        entry.async_create_background_task(
            hass,
            _async_connect_cloud(hass, entry, tuya_api),
            "localtuya-cloudAPI",
        )

    hass_localtuya = HassLocalTuyaData(tuya_api, {})
    hass.data[DOMAIN][entry.entry_id] = hass_localtuya

    def _setup_devices(entry_devices: dict):
        """Setup Localtuya devices object."""
        devices = hass_localtuya.devices
        connect_to_devices: list[TuyaDevice] = []

        # Sort parent devices first then sub-devices.
        sorted_devices = dict(
            sorted(
                entry_devices.items(), key=lambda k: 1 if k[1].get(CONF_NODE_ID) else 0
            )
        )

        for dev_id, config in sorted_devices.items():
            if check_if_device_disabled(hass, entry, dev_id):
                continue

            host = get_device_key(config)

            # Parent Devices.
            if not (node_id := config.get(CONF_NODE_ID)):
                devices[host] = (dev := TuyaDevice(hass, entry, config))
                connect_to_devices.append(dev)
                continue

            # Sub-Devices
            if not (gateway := devices.get(host)):
                # Setup sub-device as fake gateway if there is no a gateway exist.
                devices[host] = (gateway := TuyaDevice(hass, entry, config, True))
                connect_to_devices.append(gateway)

            devices[f"{host}_{node_id}"] = (sub_dev := TuyaDevice(hass, entry, config))
            sub_dev.gateway = gateway
            gateway.sub_devices[node_id] = sub_dev

        return connect_to_devices

    connect_to_devices = _setup_devices(entry.data[CONF_DEVICES])

    # Pre-initialize BLE transports so auto-config can resolve device
    # category/product_id (fetched from the cloud during initialize()) at
    # platform setup time, without requiring a live BLE connection.
    await asyncio.gather(
        *(dev.async_prepare_ble() for dev in connect_to_devices),
        return_exceptions=True,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS.values())

    # Scenes are cloud-discovered (not per-DP configurable), so they are not
    # part of the PLATFORMS entity-type selector; forward the platform
    # separately, mirroring core tuya (const.py:61 lists Platform.SCENE).
    await hass.config_entries.async_forward_entry_setups(entry, (Platform.SCENE,))

    # Note: entry.async_on_unload items are called in LIFO order!

    for dev in connect_to_devices:
        entry.async_create_task(hass, dev.async_connect())
        entry.async_on_unload(dev.close)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    async def _shutdown(event):
        """Clean up resources when shutting down."""
        await asyncio.gather(*[dev.close() for dev in connect_to_devices])
        _LOGGER.info(f"{entry.title}: Shutdown completed")

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _shutdown)
    )

    entry.async_on_unload(_run_async_listen(hass, entry))
    _LOGGER.info(f"{entry.title}: Setup completed")
    return True


def _missing_cloud_specs(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Device ids of this entry still lacking a cached cloud-spec snapshot.

    Used to decide whether the startup Smart Life cloud sync is needed at all:
    once every device has its ``DEVICE_CLOUD_DATA`` snapshot persisted, local
    control works entirely offline.
    """
    return [
        dev_id
        for dev_id, dev_cfg in entry.data.get(CONF_DEVICES, {}).items()
        if DEVICE_CLOUD_DATA not in dev_cfg
        and not check_if_device_disabled(hass, entry, dev_id)
    ]


async def _async_connect_cloud(
    hass: HomeAssistant, entry: ConfigEntry, tuya_api: Any
) -> None:
    """Connect to the cloud API and start a reauth flow on session expiry."""
    result = await tuya_api.async_connect()

    if result[0] == "cloud_unavailable":
        # Plain network problem (the SDK also swallows boot-time refresh
        # failures inside itself). The sharing session stays valid - never
        # demand a QR re-scan for this.
        _LOGGER.warning(
            "%s: Tuya cloud unreachable (%s); continuing with local control "
            "only. The cloud will be retried when device discovery or "
            "auto-configuration needs it",
            entry.title,
            result[1],
        )
        return

    if (
        result[0] == "device_list_failed"
        and entry.data.get(CONF_AUTH_METHOD) == AUTH_METHOD_SHARING
        # Single source of truth for "session was rejected": keeps this
        # predicate in sync with async_connect's classifier (e.g. also fires
        # on "invalid refresh token").
        and is_auth_error(result[1])
    ):
        _LOGGER.warning(
            "%s: Smart Life sharing session expired, re-authentication required",
            entry.title,
        )
        entry.async_start_reauth(hass)
        return

    if result[0] != True:
        return

    # Persist cloud specs for devices configured before DEVICE_CLOUD_DATA
    # existed, so their wrappers can still be rehydrated when the cloud is
    # offline on a later restart.
    missing = [
        dev_id
        for dev_id, dev_cfg in entry.data.get(CONF_DEVICES, {}).items()
        if DEVICE_CLOUD_DATA not in dev_cfg and dev_id in tuya_api.device_list
    ]
    if missing:
        await asyncio.gather(
            *(tuya_api.async_get_device_functions(dev_id) for dev_id in missing),
            return_exceptions=True,
        )
        new_devices = dict(entry.data[CONF_DEVICES])
        for dev_id in missing:
            if cloud_spec := tuya_api.device_list.get(dev_id):
                new_devices[dev_id] = {
                    **new_devices[dev_id],
                    DEVICE_CLOUD_DATA: cloud_spec,
                }
        new_data = {**entry.data, CONF_DEVICES: new_devices}
        hass.config_entries.async_update_entry(entry, data=new_data)
        # Refresh local view after the first persist so the legacy-entity migration below sees the new specs
        entry = hass.config_entries.async_get_entry(entry.entry_id) or entry

    legacy_ble_to_migrate: list[str] = []
    for dev_id, dev_cfg in entry.data.get(CONF_DEVICES, {}).items():
        if not dev_cfg.get(DEVICE_CLOUD_DATA) or not dev_cfg.get(CONF_ENTITIES):
            continue
        transport = dev_cfg.get("transport") or (dev_cfg.get("ble_address") and "ble")
        if transport != "ble" and not dev_cfg.get("ble_address"):
            continue
        manual_dps = str(dev_cfg.get("manual_dps", ""))
        dps_strings = dev_cfg.get("dps_strings", [])
        has_legacy_marker = "0" in manual_dps.split(",") or any(
            "cloud pull" in str(s) for s in dps_strings
        )
        if not has_legacy_marker:
            continue
        cloud_cat = (dev_cfg.get(DEVICE_CLOUD_DATA, {}) or {}).get("category")
        if not cloud_cat:
            continue
        from .core.ha_entities import DATA_PLATFORMS
        from homeassistant.const import Platform as HAPlatform

        for plat, table in DATA_PLATFORMS.items():
            if plat == HAPlatform.LIGHT and cloud_cat in table:
                legacy_ble_to_migrate.append(dev_id)
                break

    if legacy_ble_to_migrate:
        new_devices = dict(entry.data[CONF_DEVICES])
        for dev_id in legacy_ble_to_migrate:
            cfg = dict(new_devices[dev_id])
            cfg[CONF_ENTITIES] = []
            new_devices[dev_id] = cfg
        new_data = {**entry.data, CONF_DEVICES: new_devices}
        hass.config_entries.async_update_entry(entry, data=new_data)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unloading the Tuya platforms."""
    # Unload every forwarded platform, including scene (forwarded separately
    # from PLATFORMS in async_setup_entry). Leaving scene out here caused
    # "Config entry ... has already been setup!" on reload.
    await hass.config_entries.async_unload_platforms(
        entry, (*PLATFORMS.values(), Platform.SCENE)
    )
    hass.data[DOMAIN].pop(entry.entry_id)

    _LOGGER.info("Unload completed")
    return True


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry):
    """Update listener."""
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Remove a config entry from a device."""
    dev_id = _device_id_by_identifiers(device_entry.identifiers)

    ent_reg = er.async_get(hass)
    entities = {
        ent.unique_id: ent.entity_id
        for ent in er.async_entries_for_config_entry(ent_reg, config_entry.entry_id)
        if dev_id in ent.unique_id
    }
    for entity_id in entities.values():
        ent_reg.async_remove(entity_id)

    if dev_id not in config_entry.data[CONF_DEVICES]:
        _LOGGER.info(
            "Device %s not found in config entry: finalizing device removal", dev_id
        )
        return True

    # host = config_entry.data[CONF_DEVICES][dev_id][CONF_HOST]
    # await hass.data[DOMAIN][config_entry.entry_id].devices[host].close()

    new_data = config_entry.data.copy()
    new_data[CONF_DEVICES].pop(dev_id)
    new_data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))

    hass.config_entries.async_update_entry(
        config_entry,
        data=new_data,
    )

    _LOGGER.info("Device %s removed.", dev_id)

    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the persisted Smart Life session when its last consumer is removed."""
    user_code = (entry.data.get(CONF_SHARING_DATA) or {}).get(CONF_USER_CODE)
    if not user_code:
        return

    still_used = any(
        (e.data.get(CONF_SHARING_DATA) or {}).get(CONF_USER_CODE) == user_code
        for e in hass.config_entries.async_entries(DOMAIN)
    )
    if still_used:
        return

    await SharingCloud(hass).async_forget_session(user_code)


def _run_async_listen(hass: HomeAssistant, entry: ConfigEntry):
    """Start the listing events"""

    @callback
    def _event_filter(data: dr.EventDeviceRegistryUpdatedData) -> bool:
        device_reg = dr.async_get(hass).async_get(data["device_id"])
        is_entry = device_reg and entry.entry_id in device_reg.config_entries
        return data["action"] == "update" and is_entry

    async def device_state_changed(event: Event[dr.EventDeviceRegistryUpdatedData]):
        """Close connection if device disabled."""
        if not "disabled_by" in event.data["changes"]:
            return

        device_registry = dr.async_get(hass).async_get(event.data["device_id"])

        if not device_registry.disabled:
            return

        hass_localtuya: HassLocalTuyaData = hass.data[DOMAIN][entry.entry_id]

        dev_id = _device_id_by_identifiers(device_registry.identifiers)
        host_ip = get_device_key(entry.data[CONF_DEVICES][dev_id])

        if cid := entry.data[CONF_DEVICES][dev_id].get(CONF_NODE_ID):
            host_ip = f"{host_ip}_{cid}"

        device = hass_localtuya.devices.get(host_ip)

        if device:
            # If this is a gateway or fake gateway then reload entry to start using another device as GW.
            if device.sub_devices or (device.gateway and device.gateway.id == dev_id):
                await hass.config_entries.async_reload(entry.entry_id)
            else:
                await device.close()

    return hass.bus.async_listen(
        dr.EVENT_DEVICE_REGISTRY_UPDATED, device_state_changed, _event_filter
    )


def _device_id_by_identifiers(identifiers: set[tuple[str, str]]):
    """Return localtuya device ID by device registry identifiers."""
    return list(identifiers)[0][1].split("_")[-1]


@callback
def async_config_entry_by_device_id(hass: HomeAssistant, device_id: str):
    """Look up config entry by device id."""
    current_entries = hass.config_entries.async_entries(DOMAIN)
    for entry in current_entries:
        if device_id in entry.data[CONF_DEVICES]:
            return entry
        # Search for gateway_id
        for dev_conf in entry.data[CONF_DEVICES].values():
            if (gw_id := dev_conf.get(CONF_GATEWAY_ID)) and gw_id == device_id:
                return entry
    return None


@callback
def async_device_id_by_entity_id(hass: HomeAssistant, entity_id: str):
    """Look up config entry by device id."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    if device := dev_reg.async_get(ent_reg.async_get(entity_id).device_id):
        return list(device.identifiers)[0][1].split("_")[-1]

    return None


@callback
def check_if_device_disabled(hass: HomeAssistant, entry: ConfigEntry, dev_id: str):
    """Return whether if the device disabled or not."""
    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    ha_device_id: str = None

    for entity in entries:
        if dev_id in entity.unique_id:
            ha_device_id = entity.device_id
            break

    if ha_device_id and (device := dr.async_get(hass).async_get(ha_device_id)):
        return device.disabled
