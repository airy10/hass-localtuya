"""Regression tests for incomplete Tuya sharing inventory entries."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tuya_sharing.device import CustomerDevice

from custom_components.localtuya.core.sharing_cloud import SharingCloud


@pytest.fixture
def sharing_session(monkeypatch, tmp_path):
    """Build a sharing session without receiving tokens or calling the SDK."""
    hass = SimpleNamespace(data={}, config=SimpleNamespace(config_dir=tmp_path))
    cloud = SharingCloud(hass)
    manager = SimpleNamespace(device_map={})
    monkeypatch.setattr(cloud, "_get_manager", AsyncMock(return_value=manager))
    monkeypatch.setattr(cloud, "async_restore", AsyncMock(return_value=True))
    refresh = AsyncMock(return_value=None)
    monkeypatch.setattr(cloud, "_update_device_cache_with_retry", refresh)
    return cloud, manager, refresh


@pytest.mark.parametrize(
    ("method", "success"),
    [("async_get_devices_list", "ok"), ("async_connect", (True, "ok"))],
)
async def test_inventory_keeps_keyless_devices_and_skips_missing_id(
    sharing_session, caplog, method, success
):
    """Keep every identifiable device and never log the SDK's local keys."""
    cloud, manager, _ = sharing_session
    first_key = "fixture-first-key"
    malformed_key = "fixture-bad-key"
    last_key = "fixture-last-key"
    gateway = CustomerDevice(
        id="gateway",
        name="BLE mesh gateway",
        category="wg2",
        product_id="lzhouozm",
        online=True,
    )
    manager.device_map = {
        "first": CustomerDevice(id="first", name="First plug", local_key=first_key),
        "malformed": CustomerDevice(name="Invalid device", local_key=malformed_key),
        "last": CustomerDevice(id="last", local_key=last_key),
        "gateway": gateway,
        "null-key": CustomerDevice(id="null-key", local_key=None),
        "empty-key": CustomerDevice(id="empty-key", local_key=""),
    }

    with caplog.at_level(logging.DEBUG, logger=SharingCloud.__module__):
        assert await getattr(cloud, method)() == success

    devices = cloud.device_list
    assert set(devices) == {"first", "last", "gateway", "null-key", "empty-key"}
    assert devices["first"]["local_key"] == first_key
    assert devices["last"]["local_key"] == last_key
    assert devices["last"]["name"] == "last"
    expected_gateway = {
        "id": "gateway",
        "name": "BLE mesh gateway",
        "category": "wg2",
        "product_id": "lzhouozm",
        "online": True,
        "local_key": None,
    }
    assert expected_gateway.items() <= devices["gateway"].items()
    assert devices["null-key"]["local_key"] is None
    assert devices["empty-key"]["local_key"] is None
    assert any(
        record.levelno == logging.WARNING
        and record.name == SharingCloud.__module__
        and "<no id>" in record.getMessage()
        and "ValueError" in record.getMessage()
        for record in caplog.records
    )
    assert not any(key in caplog.text for key in (first_key, malformed_key, last_key))


@pytest.mark.parametrize(
    ("method", "failure"),
    [
        ("async_get_devices_list", "network unavailable"),
        ("async_connect", ("cloud_unavailable", "session_error: network unavailable")),
    ],
)
async def test_failed_inventory_refresh_preserves_previous_devices(
    sharing_session, method, failure
):
    """Keep serving the previous inventory after a failed SDK refresh."""
    cloud, manager, refresh = sharing_session
    manager.device_map = {
        "existing": CustomerDevice(id="existing", local_key="old-key")
    }
    assert await cloud.async_get_devices_list() == "ok"
    previous = cloud.device_list

    manager.device_map = {"new": CustomerDevice(id="new", local_key="new-key")}
    refresh.return_value = "network unavailable"

    assert await getattr(cloud, method)() == failure
    assert cloud.device_list is previous
    assert set(cloud.device_list) == {"existing"}
    assert cloud.device_list["existing"]["local_key"] == "old-key"
