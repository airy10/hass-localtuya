"""Regression tests for the LocalTuya Add Device picker."""

import asyncio
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import CONF_DEVICES, CONF_NAME

from custom_components.localtuya import config_flow
from custom_components.localtuya.const import (
    CONF_NO_CLOUD,
    DATA_DISCOVERY,
    DOMAIN,
)

DEVICE_ID = "bf0123456789abcdefghij"
DEVICE_IP = "198.51.100.156"
DEVICE_NAME = "Arlec Smart Plug"


@pytest.fixture
def add_device_flow(monkeypatch):
    """Set up an options flow with real tasks and fake discovery and cloud data."""
    entry = SimpleNamespace(
        entry_id="entry", data={CONF_DEVICES: {}, CONF_NO_CLOUD: False}
    )
    cloud = SimpleNamespace(device_list={}, async_get_devices_list=AsyncMock())
    discovery = SimpleNamespace(
        devices={},
        async_discover=AsyncMock(
            return_value={
                DEVICE_ID: {"gwId": DEVICE_ID, "ip": DEVICE_IP, "version": "3.5"}
            }
        ),
    )
    flow = config_flow.LocalTuyaOptionsFlowHandler(entry)
    flow.hass = Mock(
        data={DOMAIN: {DATA_DISCOVERY: discovery}},
        async_create_task=asyncio.create_task,
    )
    flow.hass.config_entries.async_entries.return_value = [entry]
    monkeypatch.setattr(type(flow), "config_entry", property(lambda _: entry))
    monkeypatch.setattr(
        type(flow),
        "localtuya_data",
        property(lambda _: SimpleNamespace(cloud_data=cloud)),
    )
    flow.async_show_form = Mock()
    flow.async_show_menu = Mock()
    return flow, cloud, discovery


def picker_options(flow):
    """Read the displayed device names and IDs from the actual selector."""
    form = flow.async_show_form.call_args.kwargs
    selector = form["data_schema"].schema[config_flow.SELECTED_DEVICE]
    return {option["value"]: option["label"] for option in selector.config["options"]}


@pytest.mark.parametrize("prefetch", [False, True], ids=["fresh", "prefetched"])
async def test_add_device_waits_for_active_discovery_and_slow_cloud(
    add_device_flow, monkeypatch, prefetch
):
    """Show a solicited device only once its cloud name is available."""
    flow, cloud, discovery = add_device_flow
    monkeypatch.setattr(config_flow, "CLOUD_REFRESH_TIMEOUT_CACHED", 0.01)
    monkeypatch.setattr(config_flow, "CLOUD_REFRESH_TIMEOUT", 0.25)
    refresh_started = asyncio.Event()
    allow_refresh = asyncio.Event()
    discovery_started = asyncio.Event()
    allow_discovery = asyncio.Event()
    discovery_result = discovery.async_discover.return_value

    async def refresh():
        """Replace the cached cloud inventory only after the request completes."""
        refresh_started.set()
        await allow_refresh.wait()
        cloud.device_list = {DEVICE_ID: {CONF_NAME: DEVICE_NAME}}

    async def scan(hass):
        """Return the active discovery reply after both lookups have started."""
        discovery_started.set()
        await allow_discovery.wait()
        return discovery_result

    cloud.async_get_devices_list.side_effect = refresh
    discovery.async_discover.side_effect = scan
    form_task = None
    try:
        if prefetch:
            await flow.async_step_init()
            await asyncio.wait_for(refresh_started.wait(), timeout=1)
        form_task = asyncio.create_task(flow.async_step_add_device())
        await asyncio.wait_for(
            asyncio.gather(refresh_started.wait(), discovery_started.wait()), timeout=1
        )
        allow_discovery.set()
        done, _ = await asyncio.wait({form_task}, timeout=0.03)
        assert not done
        flow.async_show_form.assert_not_called()
    finally:
        allow_discovery.set()
        allow_refresh.set()
        if form_task is not None:
            await asyncio.wait_for(form_task, timeout=1)

    cloud.async_get_devices_list.assert_awaited_once()
    discovery.async_discover.assert_awaited_once_with(flow.hass)
    assert picker_options(flow)[DEVICE_ID] == f"{DEVICE_NAME} ({DEVICE_IP})"
    assert flow.discovered_devices[DEVICE_ID]["version"] == "3.5"
    assert flow.discovered_devices is not discovery_result


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "empty"])
async def test_cloud_refresh_timeout_keeps_prefetch_running(
    add_device_flow, monkeypatch, cached
):
    """Show the form at the cache-specific deadline without stopping the refresh."""
    flow, cloud, _ = add_device_flow
    if cached:
        cloud.device_list = {DEVICE_ID: {CONF_NAME: "Cached plug"}}
    allow_refresh = asyncio.Event()
    monkeypatch.setattr(config_flow, "CLOUD_REFRESH_TIMEOUT_CACHED", 0.01)
    monkeypatch.setattr(config_flow, "CLOUD_REFRESH_TIMEOUT", 0.25)

    async def refresh():
        """Publish a new name only when released by the test."""
        await allow_refresh.wait()
        cloud.device_list = {DEVICE_ID: {CONF_NAME: DEVICE_NAME}}

    cloud.async_get_devices_list.side_effect = refresh
    form_task = asyncio.create_task(flow.async_step_add_device())
    try:
        if not cached:
            done, _ = await asyncio.wait({form_task}, timeout=0.03)
            assert not done
        await asyncio.wait_for(form_task, timeout=0.1 if cached else 1)
        expected_name = "Cached plug" if cached else DEVICE_ID
        assert picker_options(flow)[DEVICE_ID] == f"{expected_name} ({DEVICE_IP})"
        assert not flow._cloud_refresh_task.done()
    finally:
        allow_refresh.set()
        await asyncio.wait_for(flow._cloud_refresh_task, timeout=1)

    assert cloud.device_list[DEVICE_ID][CONF_NAME] == DEVICE_NAME


async def test_cloud_refresh_exception_keeps_cached_labels(add_device_flow):
    """Build the form from cached cloud data when the refresh raises."""
    flow, cloud, _ = add_device_flow
    cloud.device_list = {DEVICE_ID: {CONF_NAME: "Cached plug"}}
    cloud.async_get_devices_list.side_effect = RuntimeError("Cloud unavailable")

    await flow.async_step_add_device()

    cloud.async_get_devices_list.assert_awaited_once()
    assert picker_options(flow)[DEVICE_ID] == f"Cached plug ({DEVICE_IP})"
    assert not flow.async_show_form.call_args.kwargs["errors"]


async def test_add_device_uses_one_shot_when_listener_missing(
    add_device_flow, monkeypatch
):
    """Use one-shot discovery without waiting for a cloud account if none is configured."""
    flow, cloud, discovery = add_device_flow
    flow.config_entry.data[CONF_NO_CLOUD] = True
    flow.hass.data[DOMAIN].pop(DATA_DISCOVERY)
    one_shot = AsyncMock(return_value=(discovery.async_discover.return_value, {}))
    monkeypatch.setattr(config_flow, "discover_devices", one_shot)

    await flow.async_step_init()
    await flow.async_step_add_device()

    one_shot.assert_awaited_once_with(flow.hass)
    cloud.async_get_devices_list.assert_not_called()
    assert picker_options(flow)[DEVICE_ID] == f"{DEVICE_ID} ({DEVICE_IP})"


@pytest.mark.parametrize(
    ("error", "form_error"),
    [(errno.EADDRINUSE, "address_in_use"), (errno.ENETUNREACH, "discovery_failed")],
)
async def test_add_device_surfaces_discovery_socket_errors(
    add_device_flow, monkeypatch, error, form_error
):
    """Keep the manual picker available and report why one-shot discovery failed."""
    flow, _, _ = add_device_flow
    flow.hass.data[DOMAIN].pop(DATA_DISCOVERY)
    one_shot = AsyncMock(side_effect=OSError(error, "Cannot start listener"))
    monkeypatch.setattr(config_flow, "discover", one_shot)

    await flow.async_step_add_device()

    one_shot.assert_awaited_once_with(flow.hass)
    assert flow.async_show_form.call_args.kwargs["errors"] == {"base": form_error}
    assert "Add Device Manually" in picker_options(flow).values()
