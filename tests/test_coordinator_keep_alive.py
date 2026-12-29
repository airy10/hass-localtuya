"""Keep-alive behaviour of the device coordinator after a connection is made."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_ENTITIES,
    CONF_FRIENDLY_NAME,
    CONF_HOST,
)
import pytest

from custom_components.localtuya import coordinator
from custom_components.localtuya.const import (
    CONF_DPS_STRINGS,
    CONF_LOCAL_KEY,
    CONF_PROTOCOL_VERSION,
    DOMAIN,
)

ENTRY_ID = "entry"


class FakeProtocol:
    """Connected device that records the keep-alive loops it is asked to start."""

    def __init__(self):
        """Start connected, with no keep-alive requested."""
        self.is_connected = True
        self.keep_alive_calls = []
        self.close = AsyncMock()
        self.status = AsyncMock(return_value={"1": True})

    def keep_alive(self, *, is_gateway):
        """Record the kind of keep-alive loop requested."""
        self.keep_alive_calls.append(is_gateway)

    def enable_debug(self, enable, friendly_name):
        """Accept the debug flag."""

    def add_dps_to_request(self, dps):
        """Accept the datapoints to poll."""


@pytest.fixture
def protocol(monkeypatch):
    """Make every connection attempt return one fake protocol."""
    fake = FakeProtocol()
    monkeypatch.setattr(coordinator, "pytuya_connect", AsyncMock(return_value=fake))
    monkeypatch.setattr(coordinator, "async_dispatcher_connect", Mock())
    monkeypatch.setattr(coordinator, "async_dispatcher_send", Mock())
    return fake


@pytest.fixture
def device():
    """Build a coordinator for a plain Wi-Fi device without sub-devices."""
    hass = SimpleNamespace(data={DOMAIN: {ENTRY_ID: SimpleNamespace(devices={})}})
    return coordinator.TuyaDevice(
        hass,
        SimpleNamespace(entry_id=ENTRY_ID),
        {
            CONF_DEVICE_ID: "bf0123456789abcdefghij",
            CONF_HOST: "192.0.2.10",
            CONF_LOCAL_KEY: "0123456789abcdef",
            CONF_FRIENDLY_NAME: "Blind",
            CONF_PROTOCOL_VERSION: "3.3",
            CONF_DPS_STRINGS: ["1 (value: True)"],
            CONF_ENTITIES: [],
        },
    )


async def test_device_without_sub_devices_is_kept_alive(device, protocol):
    """A plain device needs heartbeats, or it closes the connection after ~30 s."""
    await device._make_connection()

    assert protocol.keep_alive_calls == [False]


async def test_gateway_is_kept_alive_with_sub_device_queries(device, protocol):
    """A gateway keeps its connection alive by querying its sub-devices."""
    sub_device = SimpleNamespace(async_connect=AsyncMock())
    device.sub_devices["node"] = sub_device

    await device._make_connection()
    await device._task_connect_subdevices

    assert protocol.keep_alive_calls == [True]
    sub_device.async_connect.assert_awaited_once()


async def test_drop_while_sending_pending_status_does_not_raise(
    device, protocol, monkeypatch
):
    """A connection lost before the keep-alive starts must leave reconnecting intact."""
    reconnect = AsyncMock()
    monkeypatch.setattr(device, "_async_reconnect", reconnect)

    async def drop_connection():
        protocol.is_connected = False
        device.disconnected("Connection lost")

    monkeypatch.setattr(device, "set_status", drop_connection)
    device._pending_status = {"1": True}

    await device._make_connection()
    await device._task_reconnect

    assert protocol.keep_alive_calls == []
    reconnect.assert_awaited_once()
    device._task_shutdown_entities.cancel()
