"""Regression tests for devices whose cloud inventory lacks a local key."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import CONF_DEVICE_ID, CONF_DEVICES, CONF_NAME

from custom_components.localtuya import config_flow
from custom_components.localtuya.const import (
    CONF_LOCAL_KEY,
    CONF_NODE_ID,
    CONF_TUYA_IP,
    CONF_TUYA_VERSION,
    DOMAIN,
)
from custom_components.localtuya.core.helpers import get_gateway_by_deviceid

DEVICE_ID = "test-device"
STORED_KEY = "fixture-stored-key"
ROTATED_KEY = "fixture-rotated-key"


@pytest.fixture
def options_flow():
    """Build an options flow with a configured device and keyless cloud entry."""
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={CONF_DEVICES: {DEVICE_ID: {CONF_LOCAL_KEY: STORED_KEY}}},
    )
    cloud = SimpleNamespace(
        device_list={DEVICE_ID: {CONF_NAME: "Test device", CONF_LOCAL_KEY: None}}
    )
    flow = config_flow.LocalTuyaOptionsFlowHandler(entry)
    flow.handler = entry.entry_id
    flow.hass = SimpleNamespace(
        data={DOMAIN: {entry.entry_id: SimpleNamespace(cloud_data=cloud)}},
        config_entries=SimpleNamespace(async_get_known_entry=Mock(return_value=entry)),
    )
    flow.selected_device = DEVICE_ID
    return flow


def suggested_local_key(result):
    """Read the local key suggested to the user by the configure device form."""
    assert result["step_id"] == "configure_device"
    key_field = next(
        field
        for field in result["data_schema"].schema
        if field.schema == CONF_LOCAL_KEY
    )
    return key_field.description["suggested_value"]


@pytest.mark.parametrize(
    ("cloud_key", "expected"), [(None, STORED_KEY), (ROTATED_KEY, ROTATED_KEY)]
)
async def test_edit_suggests_only_usable_cloud_key(
    options_flow, caplog, cloud_key, expected
):
    """Keep the configured key unless a replacement exists, without logging keys."""
    options_flow.editing_device = True
    options_flow.cloud_data.device_list[DEVICE_ID][CONF_LOCAL_KEY] = cloud_key

    with caplog.at_level(logging.INFO, logger=config_flow.__name__):
        result = await options_flow.async_step_configure_device()

    assert suggested_local_key(result) == expected
    stored_config = options_flow.config_entry.data[CONF_DEVICES][DEVICE_ID]
    assert stored_config[CONF_LOCAL_KEY] == STORED_KEY
    if cloud_key:
        assert any(
            record.levelno == logging.INFO
            and record.name == config_flow.__name__
            and DEVICE_ID in record.getMessage()
            for record in caplog.records
        )
    assert STORED_KEY not in caplog.text
    assert ROTATED_KEY not in caplog.text


async def test_add_keeps_manual_key_when_cloud_key_is_missing(
    options_flow, monkeypatch
):
    """Leave the key field blank initially and retain manual input after an error."""
    initial_form = await options_flow.async_step_configure_device()
    assert suggested_local_key(initial_form) == ""

    monkeypatch.setattr(
        config_flow, "validate_input", AsyncMock(side_effect=config_flow.CannotConnect)
    )
    form = await options_flow.async_step_configure_device(
        {CONF_DEVICE_ID: DEVICE_ID, CONF_LOCAL_KEY: STORED_KEY}
    )
    assert form["errors"]["base"] == "cannot_connect"
    assert suggested_local_key(form) == STORED_KEY


async def test_ble_cloud_picker_suggests_blank_for_missing_key(options_flow):
    """Show an editable blank local key when a selected BLE device has no key."""
    options_flow._ble_address = "00:11:22:33:44:55"
    form = await options_flow.async_step_ble_cloud(
        {config_flow.SELECTED_DEVICE: DEVICE_ID}
    )
    assert suggested_local_key(form) == ""


async def test_mass_setup_reports_keyless_devices_without_validating_them(monkeypatch):
    """Only attempt to connect devices with usable keys during mass setup."""
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda _: []))
    discovered = {
        device_id: {CONF_TUYA_IP: "192.0.2.1", CONF_TUYA_VERSION: "3.3"}
        for device_id in ("no-key", "null-key", "empty-key", "valid")
    }
    cloud_devices = {
        "no-key": {CONF_NAME: "Missing key"},
        "null-key": {CONF_NAME: "Null key", CONF_LOCAL_KEY: None},
        "empty-key": {CONF_NAME: "Empty key", CONF_LOCAL_KEY: ""},
        "valid": {"category": "cz", CONF_LOCAL_KEY: STORED_KEY},
    }
    validate = AsyncMock(return_value={})
    monkeypatch.setattr(config_flow, "validate_input", validate)

    devices, fails = await config_flow.setup_localtuya_devices(
        hass, SimpleNamespace(), discovered, cloud_devices
    )

    assert set(devices) == {"valid"}
    assert devices["valid"][CONF_LOCAL_KEY] == STORED_KEY
    assert fails == {
        device_id: {
            "name": cloud_devices[device_id][CONF_NAME],
            "reason": "no local key available from the cloud",
        }
        for device_id in ("no-key", "null-key", "empty-key")
    }
    validate.assert_awaited_once()
    assert validate.await_args.args[2][CONF_DEVICE_ID] == "valid"


@pytest.mark.parametrize("key", [None, "", STORED_KEY])
def test_gateway_matching_requires_usable_shared_key(key):
    """Do not pair a sub-device with a gateway solely because both lack keys."""
    gateway_data = {CONF_LOCAL_KEY: key}
    cloud_devices = {
        "sub-device": {CONF_NODE_ID: "node", CONF_LOCAL_KEY: key},
        "gateway": gateway_data,
    }
    gateway = get_gateway_by_deviceid("sub-device", cloud_devices)
    if key:
        assert gateway == ("gateway", gateway_data)
    else:
        assert gateway is None
