"""Test for localtuya."""

import asyncio
import errno
import json
import logging
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from custom_components.localtuya import discovery as discovery_module
from custom_components.localtuya.core.pytuya import parser
from custom_components.localtuya.core.pytuya.const import Affix, TuyaMessage
from custom_components.localtuya.discovery import TuyaDiscovery


DEVICE3_3 = b"\x00\x00U\xaa\x00\x00\x00\x00\x00\x00\x00\x13\x00\x00\x00\x9c\x00\x00\x00\x00\xd0\x97fgo3i\xeb\x10\xb5\xe9\xf12\xfd\x80*\xfcL\xa4\x07\xf4\x8b\x98A\xad\xe0d\xbd\xa76\x9d\xa2\xb6^b\xea\xdc7\x1d\xb4!'\x98\xca\x04+\xff\xc3\xd9I_\xff\x17L)\x02\xe4^;:\xad$\x8f^\xc2\xfb\x84Y\xb1\x15_\xc7]K\xf6i\x9f\x92\xcb\xa4\xc0\xbaR\x01H\x04^v\x05\xfa\x04\x98\xdf\xeaZ\xab\xf1\xb12s\x08\xc3\x92q\x11\xc6!H\x94*+\xc1\x96\xcb\xf5b\x168\xef\x10\x01d\xbb\x81\x94n\xa8]n\xda\x8e\xea@\xe9;\x1e?\xc1J%p\xe1\x82yf3\xd2\xf1\x00\x00\xaaU"
DEVICE3_4 = b"\x00\x00U\xaa\x00\x00\x00\x00\x00\x00\x00#\x00\x00\x00\xbc\x00\x00\x00\x00\xd0\x97fgo3i\xeb\x10\xb5\xe9\xf12\xfd\x80*L+\xe5,T(z\x15\xb0(+\xe3\x88\xa4T\x0eYb\xdd\x10\xb3\xf1f%\x8f\xff\xbc\x11q>-}-\xaf_kr\xdb\x94?\xb0\x82D\xc3\xe4\xee\x98\xf0\xc2\xfb\x84Y\xb1\x15_\xc7]K\xf6i\x9f\x92\xcb\xa4\xc0\xbaR\x01H\x04^v\x05\xfa\x04\x98\xdf\xeaZ\xab'\xa7\xaf\xd2\xbdmF\xefr\xb6\xdfi\xa1V\x00-<\x9d\xd05t\xec\x0e\x0b\r\x8f\x86\x0f7KA\x98\x06\x16\xcdD\x03ov\x01\xabq\xf0\xaa\x83\x91\xa5\\\xe0\x91:y7B2+\x90\x96IH\xda\xd4\xb6\x0c\xc0\t{l\xdc\xaaZ\x14\x82#\xb3$f\x86\xa1.\xbb\x961[\x00\x00\xaaU"
DEVICE3_5 = b"\x00\x00f\x99\x00\x00\x00\x00\x00\x00\x00\x00\x00\x13\x00\x00\x00\xf0\x93\x07 \xd5\x92~\xcf\xf2\x91\x85S\xdc\x9f\x8dY=dS\x18\xca>\xae\xc2\xcf\xe7iV\xf2{\xc4!\xe7\xb8\x00i\x11K\x11j\x0e5\xed\x8c\xe7mO\x91c\xceAGS\x7f@\xd6\x12\n\xce\x92\xb4\x9a\xe5\xef\xf4\x8e\xdf\xd3\xe1\xda\rt\xf1\xee\x1b\x86z\xb28\x9a\x11\xebx\x9c\xe4\x9b\x19t6L\x13JZ7\xe7\xa6\x88\xb9\xa9\xcc\xf91\xdc\x8f\x1d%>\x13\x10M'\xeeG\x9e\xf7\xe5\xd6\xdeK1W\xe0\xa9\xf5\x8c\\\xa1\xd6<\x1e\x1ec\xfb\xc9 CV\x9d\xa3C@I\x1c\x15\xb4=6\xa0\xce\n+\xef\x1c\xc1\x96\xf1_\xc0Y2\xe2\xcd\xc4j\xa7H\xcf\xe1B\xe1\xed^\x98\xfe;\xf1P:!%\x82*\xc9\xf6\xbd\x17\x8e\xd9\xb5\xdf\xba\x19\x8d\x03\x9b\xfa\x00\x99s\xd6t\x0eD=&\xd8\xd1\xd7\x827\xec\xac\xf2\x19\x8a\xfe\x94\x1f\xd5\xe6\xe1a\xc1\xfb 1\xa8\xf4]vd\x18\xed\x86<\x11\x13\xde\x14\xf2\xba\x00\x00\x99f"

ARLEC = {
    "ip": "198.51.100.156",
    "gwId": "bf0123456789abcdefghij",
    "productKey": "keykmm3rjyqy5r8p",
    "version": "3.5",
}
ARLEC_SENDER = (ARLEC["ip"], 51863)


async def test_discovery():
    """Accept the existing encrypted passive samples for all three versions."""
    mock_callback = Mock()
    discovery = TuyaDiscovery(mock_callback)

    discovery.datagram_received(DEVICE3_3, None)
    discovery.datagram_received(DEVICE3_4, None)
    discovery.datagram_received(DEVICE3_5, None)

    mock_callback.assert_called()
    assert len(discovery.devices) == 3


def _pack_reply(payload, retcode=0):
    """Build an encrypted device announcement independently of the receive path."""
    return parser.pack_message(
        TuyaMessage(
            seqno=0,
            cmd=0x13,
            retcode=retcode,
            payload=json.dumps(payload).encode() + b"\x00",
            crc=0,
            prefix=Affix.prefix_6699.value,
            iv=b"sample-nonce",
        ),
        hmac_key=discovery_module.UDP_KEY,
    )


def _mock_listeners(monkeypatch, unavailable_port=None):
    """Replace the event loop's UDP bindings with fake transports."""
    listeners = {}

    async def create_endpoint(protocol_factory, *, local_addr, **kwargs):
        """Record the protocol and transport for the destination port."""
        port = local_addr[1]
        if port == unavailable_port:
            raise OSError(errno.EADDRINUSE, "Address already in use")
        listeners[port] = Mock(), protocol_factory()
        return listeners[port]

    monkeypatch.setattr(
        asyncio.get_running_loop(), "create_datagram_endpoint", create_endpoint
    )
    return listeners


def test_discovery_request_packet():
    """Match the v3.5 discovery request's wire format, including no retcode."""
    packet = discovery_module._build_discovery_request("198.51.100.100")
    unpacked = parser.unpack_message(
        packet, hmac_key=discovery_module.UDP_KEY, no_retcode=True
    )

    assert len(packet) == 89
    assert unpacked.crc_good
    assert unpacked.prefix == 0x6699
    assert unpacked.seqno == 0
    assert unpacked.cmd == 0x25
    assert json.loads(unpacked.payload) == {"from": "app", "ip": "198.51.100.100"}


@pytest.mark.parametrize("retcode", [None, 0])
async def test_discovery_accepts_ephemeral_port_reply(monkeypatch, retcode):
    """Report a valid reply to the port 7000 protocol from any source port."""
    listeners = _mock_listeners(monkeypatch)
    callback = Mock()
    discovery = TuyaDiscovery(callback)
    await discovery.start()
    try:
        listeners[7000][1].datagram_received(_pack_reply(ARLEC, retcode), ARLEC_SENDER)

        assert discovery.devices == {ARLEC["gwId"]: ARLEC}
        callback.assert_called_once_with(ARLEC)
    finally:
        discovery.close()


@pytest.mark.parametrize("ip", [None, ""])
def test_discovery_falls_back_to_sender_ip(ip):
    """Use the IPv4 source address only when the reply did not supply one."""
    discovery = TuyaDiscovery()
    reply = dict(ARLEC)
    if ip is None:
        reply.pop("ip")
    else:
        reply["ip"] = ip

    discovery.datagram_received(_pack_reply(reply), ARLEC_SENDER)

    assert discovery.devices == {ARLEC["gwId"]: ARLEC}


@pytest.mark.parametrize(
    "payload",
    [
        {"from": "app", **ARLEC},
        {"ip": ARLEC["ip"]},
        {**ARLEC, "gwId": ""},
        {**ARLEC, "gwId": " "},
        {**ARLEC, "gwId": 123},
        {**ARLEC, "ip": "2001:db8::1"},
        {**ARLEC, "ip": "not an ip"},
        {**ARLEC, "ip": []},
        [ARLEC],
    ],
)
def test_discovery_ignores_unrelated_packets(payload):
    """Skip app-originated packets and decoded payloads that cannot identify a device."""
    callback = Mock()
    discovery = TuyaDiscovery(callback)

    discovery.datagram_received(_pack_reply(payload), ARLEC_SENDER)

    assert not discovery.devices
    callback.assert_not_called()


def test_discovery_ignores_echo_and_bad_datagrams(caplog):
    """Discard an app request echo and malformed datagrams without raising."""
    caplog.set_level(logging.DEBUG)
    callback = Mock()
    discovery = TuyaDiscovery(callback)
    tampered = bytearray(_pack_reply(ARLEC))
    tampered[-5] ^= 1
    for packet in (
        discovery_module._build_discovery_request("198.51.100.100"),
        bytes(tampered),
        b"",
        b"\x00\x00\x66\x99",
        b"\x00\x00\x55\xaa",
        b'{"gwId":',
        b"\x81\xcd\x04?\xb9\xbb\x88\x99\x1d\x19z#y\x04$g",
    ):
        discovery.datagram_received(packet, ARLEC_SENDER)

    assert not discovery.devices
    callback.assert_not_called()
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_discovery_accepts_plaintext_55aa():
    """Keep accepting plaintext JSON in legacy 55AA datagrams."""
    callback = Mock()
    discovery = TuyaDiscovery(callback)
    payload = {**ARLEC, "version": "3.3"}
    message = TuyaMessage(0, 0x13, 0, b"\x00" * 4 + json.dumps(payload).encode(), 0)

    discovery.datagram_received(parser.pack_message(message), ARLEC_SENDER)

    assert discovery.devices == {ARLEC["gwId"]: payload}
    callback.assert_called_once_with(payload)


def test_discovery_deduplicates_and_replaces_ip():
    """Keep a single cache entry per device and notify on a changed address."""
    callback = Mock()
    discovery = TuyaDiscovery(callback)
    reply = _pack_reply(ARLEC)
    discovery.datagram_received(reply, ARLEC_SENDER)
    discovery.datagram_received(reply, ARLEC_SENDER)
    assert discovery.devices == {ARLEC["gwId"]: ARLEC}

    moved = {**ARLEC, "ip": "198.51.100.200"}
    discovery.datagram_received(_pack_reply(moved), (moved["ip"], 51863))

    assert discovery.devices == {ARLEC["gwId"]: moved}
    assert callback.call_args.args == (moved,)


def test_discovery_expires_stale_devices_and_sorts_by_ip(monkeypatch):
    """Sort numerically and expire devices that stop sending announcements."""
    now = Mock(return_value=10)
    monkeypatch.setattr(discovery_module, "monotonic", now)
    discovery = TuyaDiscovery()
    previous = {"gwId": "second-device", "ip": "198.51.100.20"}
    discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)
    discovery.datagram_received(_pack_reply(previous), (previous["ip"], 50000))
    assert list(discovery.devices) == [previous["gwId"], ARLEC["gwId"]]

    now.return_value += discovery_module.STALE_DEVICE_AFTER + 1
    discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)

    assert discovery.devices == {ARLEC["gwId"]: ARLEC}


async def test_concurrent_discovery_shares_one_bounded_round(monkeypatch):
    """Share a single resending scan and return replies from its timeout window."""
    _mock_listeners(monkeypatch)
    discovery = TuyaDiscovery()
    targets = [("198.51.100.100", "198.51.100.255")]
    get_targets = AsyncMock(return_value=targets)
    monkeypatch.setattr(discovery_module, "_async_broadcast_targets", get_targets)

    def send(_targets):
        """Deliver an announcement in response to a mock solicitation."""
        discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)

    sender = Mock(side_effect=send)
    monkeypatch.setattr(discovery_module, "_send_discovery_requests", sender)
    await discovery.start()
    try:
        first, second = await asyncio.wait_for(
            asyncio.gather(
                discovery.async_discover(timeout=0.12),
                discovery.async_discover(timeout=0.12),
            ),
            timeout=1,
        )

        get_targets.assert_awaited_once_with(None)
        assert sender.call_args_list == [((targets,), {})] * 3
        assert first == second == {ARLEC["gwId"]: ARLEC}
        first.clear()
        assert second == discovery.devices == {ARLEC["gwId"]: ARLEC}
    finally:
        discovery.close()


async def test_discovery_with_no_listener_returns_cached_devices(monkeypatch):
    """Do not send or wait when no listener has been started."""
    sender = Mock()
    monkeypatch.setattr(discovery_module, "_send_discovery_requests", sender)
    discovery = TuyaDiscovery()
    discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)

    result = await asyncio.wait_for(discovery.async_discover(timeout=60), timeout=1)

    assert result == {ARLEC["gwId"]: ARLEC}
    result.clear()
    assert discovery.devices
    sender.assert_not_called()


async def test_discovery_close_cancels_inflight_round(monkeypatch):
    """Stop an in-flight scan, returning cached results and closing every transport."""
    listeners = _mock_listeners(monkeypatch)
    discovery = TuyaDiscovery()
    monkeypatch.setattr(
        discovery_module,
        "_async_broadcast_targets",
        AsyncMock(return_value=[("198.51.100.100", "198.51.100.255")]),
    )
    sending = asyncio.Event()

    def sent(_targets):
        """Deliver a reply and signal that the solicitation is in progress."""
        discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)
        sending.set()

    sender = Mock(side_effect=sent)
    monkeypatch.setattr(discovery_module, "_send_discovery_requests", sender)
    await discovery.start()
    waiter = asyncio.create_task(discovery.async_discover(timeout=60))
    try:
        await asyncio.wait_for(sending.wait(), timeout=1)
        round_task = discovery._discovery_task
        discovery.close()
        discovery.close()

        assert await asyncio.wait_for(waiter, timeout=1) == {ARLEC["gwId"]: ARLEC}
        assert round_task is not None and round_task.cancelled()
        assert set(listeners) == {6666, 6667, 7000}
        for transport, _ in listeners.values():
            transport.close.assert_called_once()
        sender.assert_called_once()
    finally:
        discovery.close()


async def test_discovery_sends_from_each_enabled_interface(monkeypatch):
    """Send from each valid enabled interface, skipping malformed configuration."""
    adapters = [
        None,
        {"enabled": True, "ipv4": None},
        {
            "enabled": True,
            "ipv4": [
                None,
                {"address": "192.168.10.1"},
                {"address": "invalid", "network_prefix": 24},
                {"address": "198.51.100.100", "network_prefix": 24},
            ],
        },
        {
            "enabled": True,
            "ipv4": [{"address": "10.2.3.5", "network_prefix": 23}],
        },
        {
            "enabled": False,
            "ipv4": [{"address": "172.16.0.2", "network_prefix": 16}],
        },
        {
            "enabled": True,
            "ipv4": [{"address": "127.0.0.1", "network_prefix": 8}],
        },
    ]
    monkeypatch.setattr(
        discovery_module.network, "async_get_adapters", AsyncMock(return_value=adapters)
    )
    socket_module = Mock(wraps=discovery_module.socket)
    sockets = [MagicMock(), MagicMock()]
    for sock in sockets:
        sock.__enter__.return_value = sock
    socket_module.socket = Mock(side_effect=sockets)
    monkeypatch.setattr(discovery_module, "socket", socket_module)

    targets = await discovery_module._async_broadcast_targets(Mock())
    discovery_module._send_discovery_requests(targets)

    expected = [("198.51.100.100", "198.51.100.255"), ("10.2.3.5", "10.2.3.255")]
    for sock, (source, broadcast) in zip(sockets, expected, strict=True):
        sock.bind.assert_called_once_with((source, 0))
        sock.setsockopt.assert_called_once_with(
            socket_module.SOL_SOCKET, socket_module.SO_BROADCAST, 1
        )
        packet, destination = sock.sendto.call_args.args
        assert destination == (broadcast, 7000)
        unpacked = parser.unpack_message(
            packet, hmac_key=discovery_module.UDP_KEY, no_retcode=True
        )
        assert json.loads(unpacked.payload) == {"from": "app", "ip": source}
        sock.__exit__.assert_called_once()


async def test_discovery_without_hass_uses_default_route(monkeypatch):
    """Without Home Assistant, send on the default route only."""
    socket_module = Mock(wraps=discovery_module.socket)
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.getsockname.return_value = ("198.51.100.100", 50800)
    socket_module.socket = Mock(return_value=sock)
    monkeypatch.setattr(discovery_module, "socket", socket_module)

    targets = await discovery_module._async_broadcast_targets(None)

    assert targets == [("198.51.100.100", "255.255.255.255")]
    sock.__exit__.assert_called_once()


async def test_discovery_with_port_7000_unavailable(monkeypatch):
    """A busy active port must not suppress either passive UDP listener."""
    listeners = _mock_listeners(monkeypatch, unavailable_port=7000)
    sender = Mock()
    monkeypatch.setattr(discovery_module, "_send_discovery_requests", sender)
    discovery = TuyaDiscovery()
    await discovery.start()
    try:
        asyncio.get_running_loop().call_soon(
            listeners[6666][1].datagram_received, DEVICE3_3, None
        )
        asyncio.get_running_loop().call_soon(
            listeners[6667][1].datagram_received, DEVICE3_4, None
        )
        result = await discovery.async_discover(timeout=0.01)

        assert len(result) == 2
        sender.assert_not_called()
        for transport, _ in listeners.values():
            transport.close.assert_not_called()
    finally:
        discovery.close()


async def test_discovery_keeps_passive_results_if_route_lookup_fails(monkeypatch):
    """A route lookup failure must not hide devices seen by the passive listener."""
    listeners = _mock_listeners(monkeypatch)
    monkeypatch.setattr(
        discovery_module,
        "_async_broadcast_targets",
        AsyncMock(side_effect=OSError(errno.ENETUNREACH, "Network unreachable")),
    )
    discovery = TuyaDiscovery()
    await discovery.start()
    try:
        asyncio.get_running_loop().call_soon(
            listeners[6667][1].datagram_received, _pack_reply(ARLEC), ARLEC_SENDER
        )

        assert await discovery.async_discover(timeout=0.01) == {ARLEC["gwId"]: ARLEC}
    finally:
        discovery.close()


async def test_discovery_returns_cached_devices_after_unexpected_error(
    monkeypatch, caplog
):
    """An unexpected solicitation failure must not escape or log its raw data."""
    _mock_listeners(monkeypatch)
    discovery = TuyaDiscovery()
    detail = "untrusted error detail"
    monkeypatch.setattr(
        discovery, "_async_solicit", AsyncMock(side_effect=RuntimeError(detail))
    )
    caplog.set_level(logging.DEBUG)
    await discovery.start()
    try:
        discovery.datagram_received(_pack_reply(ARLEC), ARLEC_SENDER)

        assert await discovery.async_discover() == {ARLEC["gwId"]: ARLEC}
        assert "RuntimeError" in caplog.text
        assert detail not in caplog.text
    finally:
        discovery.close()
