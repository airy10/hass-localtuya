"""Discovery module for Tuya devices.

based on tuya-convert.py from tuya-convert:
    https://github.com/ct-Open-Source/tuya-convert/blob/master/scripts/tuya-discovery.py

The active discovery request format is adapted from TinyTuya (MIT, Jason A. Cox):
    https://github.com/jasonacox/tinytuya/blob/master/tinytuya/scanner.py

Maintained by @xZetsubou
"""

import asyncio
import json
import logging
import os
import socket
from hashlib import md5
from ipaddress import IPv4Address, IPv4Interface
from time import monotonic

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from homeassistant.components import network
from homeassistant.core import HomeAssistant

from .core.pytuya import parser
from .core.pytuya.const import Affix, TuyaMessage

_LOGGER = logging.getLogger(__name__)

UDP_KEY = md5(b"yGAdlopoPVldABfn").digest()

PREFIX_55AA_BIN = Affix.prefix_55aa.bin
PREFIX_6699_BIN = Affix.prefix_6699.bin
UDP_COMMAND = b"\x00\x00\x00\x00"

ACTIVE_DISCOVERY_TIMEOUT = 6.0
_ACTIVE_DISCOVERY_PORT = 7000
_SOLICITATION_ATTEMPTS = 3
_REQ_DEVINFO = 0x25

# Devices whose broadcasts stopped arriving for this long are dropped from
# the cache, so decommissioned devices do not accumulate forever.
STALE_DEVICE_AFTER = 30 * 60


class _UdpHeaderLogger(logging.LoggerAdapter):
    """Report malformed UDP headers at debug level, not as protocol errors."""

    error = logging.LoggerAdapter.debug


_UDP_HEADER_LOGGER = _UdpHeaderLogger(_LOGGER)


def decrypt(msg, key):
    """Decrypt a legacy AES-ECB UDP payload."""

    def _unpad(data):
        """Strip legacy AES padding."""
        return data[: -ord(data[len(data) - 1 :])]

    cipher = Cipher(algorithms.AES(key), modes.ECB(), default_backend())
    decryptor = cipher.decryptor()
    return _unpad(decryptor.update(msg) + decryptor.finalize()).decode()


def decrypt_udp(message):
    """Decrypt encrypted UDP broadcasts."""
    if message[:4] == PREFIX_55AA_BIN:
        payload = message[20:-8]
        if payload.lstrip().startswith(b"{") and payload.rstrip().endswith(b"}"):
            return payload
        if message[8:12] == UDP_COMMAND:
            return payload
        return decrypt(payload, UDP_KEY)
    if message[:4] == PREFIX_6699_BIN:
        header = parser.parse_header(message, logger=_UDP_HEADER_LOGGER)
        unpacked = parser.unpack_message(
            message, hmac_key=UDP_KEY, header=header, no_retcode=None, logger=_LOGGER
        )
        if not unpacked.crc_good:
            raise parser.DecodeError("Invalid UDP authentication tag")
        return unpacked.payload.decode().rstrip("\x00")
    return decrypt(message, UDP_KEY)


def _build_discovery_request(source_ip: str) -> bytes:
    """Encode the Tuya app's encrypted REQ_DEVINFO broadcast."""
    message = TuyaMessage(
        seqno=0,
        cmd=_REQ_DEVINFO,
        retcode=None,
        payload=json.dumps({"from": "app", "ip": source_ip}).encode(),
        crc=0,
        prefix=Affix.prefix_6699.value,
        iv=os.urandom(12),
    )
    return parser.pack_message(message, hmac_key=UDP_KEY)


async def _async_broadcast_targets(
    hass: HomeAssistant | None,
) -> list[tuple[str, str]]:
    """Pair each enabled IPv4 source with its broadcast destination."""
    if hass is None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            # UDP connect selects the default route without sending a datagram.
            sock.connect(("192.0.2.1", _ACTIVE_DISCOVERY_PORT))
            return [(sock.getsockname()[0], "255.255.255.255")]

    targets = {}
    for adapter in await network.async_get_adapters(hass):
        if not isinstance(adapter, dict):
            continue
        addresses = adapter.get("ipv4")
        if not adapter.get("enabled") or not isinstance(addresses, list):
            continue
        for ipv4 in addresses:
            try:
                interface = IPv4Interface(f"{ipv4['address']}/{ipv4['network_prefix']}")
            except (KeyError, TypeError, ValueError):
                _LOGGER.debug(
                    "Ignoring malformed IPv4 adapter address for Tuya discovery"
                )
                continue
            if (
                interface.ip.is_loopback
                or interface.ip.is_unspecified
                or interface.network.prefixlen >= 31
            ):
                continue
            # Directed broadcasts reach the matching subnet even on multi-homed hosts.
            targets[str(interface.ip)] = str(interface.network.broadcast_address)
    return list(targets.items())


def _send_discovery_requests(targets: list[tuple[str, str]]) -> None:
    """Send one solicitation per source, using short-lived UDP sockets."""
    for source_ip, broadcast_ip in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                # Devices reply to UDP 7000 on source_ip, not to this send socket.
                sock.bind((source_ip, 0))
                sock.sendto(
                    _build_discovery_request(source_ip),
                    (broadcast_ip, _ACTIVE_DISCOVERY_PORT),
                )
        except OSError as err:
            _LOGGER.debug(
                "Could not broadcast Tuya discovery from %s: %s", source_ip, err
            )


class TuyaDiscovery(asyncio.DatagramProtocol):
    """Datagram handler listening for Tuya broadcast messages."""

    def __init__(self, callback=None):
        """Initialise the discovery cache and listeners."""
        self.devices = {}
        self._last_seen = {}
        self._listeners: dict[int, asyncio.DatagramTransport] = {}
        self._discovery_task: asyncio.Task[None] | None = None
        self._callback = callback

    async def start(self):
        """Listen for passive announcements and, where available, active replies."""
        loop = asyncio.get_running_loop()
        reuse_port = {"reuse_port": True} if os.name != "nt" else {}
        try:
            for port in (6666, 6667, _ACTIVE_DISCOVERY_PORT):
                try:
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda: self, local_addr=("0.0.0.0", port), **reuse_port
                    )
                except OSError as err:
                    if port != _ACTIVE_DISCOVERY_PORT:
                        raise
                    _LOGGER.warning(
                        "Could not listen for active Tuya discovery replies on UDP %s: %s",
                        port,
                        err,
                    )
                else:
                    self._listeners[port] = transport
                    _LOGGER.debug("Listening for Tuya discovery on UDP %s", port)
        except BaseException:
            self.close()
            raise

    async def async_discover(
        self,
        hass: HomeAssistant | None = None,
        timeout: float = ACTIVE_DISCOVERY_TIMEOUT,
    ) -> dict[str, dict]:
        """Run or share a bounded solicitation and return a snapshot of the cache.

        The first caller sets the timeout and broadcast interfaces for the round.
        If UDP 7000 is unavailable, wait for passive announcements only. Before
        start (or after close), return the cached devices without sending.
        If the solicitation fails or close interrupts it, return what was found.
        """
        if self._listeners:
            task = self._discovery_task
            if task is None or task.done():
                if timeout <= 0:
                    return self.devices.copy()
                self._discovery_task = task = asyncio.create_task(
                    self._async_solicit(hass, timeout)
                )
                task.add_done_callback(self._log_solicitation_failure)
            # A cancelled waiter must not cancel a shared round, and closing the
            # round must not cancel its waiters.
            await asyncio.wait({task})
        return self.devices.copy()

    @staticmethod
    def _log_solicitation_failure(task: asyncio.Task[None]) -> None:
        """Retrieve and log unexpected failures even if all callers cancelled."""
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.debug(
                "Tuya discovery solicitation failed: %s", type(error).__name__
            )

    async def _async_solicit(self, hass: HomeAssistant | None, timeout: float) -> None:
        """Send a few requests and let the listeners gather replies until timeout."""
        try:
            async with asyncio.timeout(timeout):
                targets = []
                if _ACTIVE_DISCOVERY_PORT in self._listeners:
                    try:
                        targets = await _async_broadcast_targets(hass)
                    except OSError as err:
                        _LOGGER.debug(
                            "Could not select Tuya discovery interfaces: %s", err
                        )
                if not targets:
                    await asyncio.sleep(timeout)
                    return

                interval = timeout / _SOLICITATION_ATTEMPTS
                for _ in range(_SOLICITATION_ATTEMPTS):
                    _send_discovery_requests(targets)
                    await asyncio.sleep(interval)
        except TimeoutError:
            pass

    def close(self):
        """Stop solicitation and close all listeners."""
        self._callback = None
        if self._discovery_task is not None:
            self._discovery_task.cancel()
            self._discovery_task = None
        for transport in self._listeners.values():
            transport.close()
        self._listeners.clear()

    def datagram_received(self, data, addr):
        """Decode and validate a device announcement or solicited response."""
        sender = addr[0] if addr else None
        try:
            try:
                decoded = json.loads(decrypt_udp(data))
            except Exception:
                if data.startswith((PREFIX_55AA_BIN, PREFIX_6699_BIN)):
                    raise
                decoded = json.loads(data)
            if not isinstance(decoded, dict) or decoded.get("from") == "app":
                _LOGGER.debug(
                    "Ignoring non-device Tuya discovery packet from %s", sender
                )
                return
            gwid = decoded.get("gwId")
            if not isinstance(gwid, str) or not gwid.strip():
                _LOGGER.debug(
                    "Ignoring Tuya discovery packet without a device ID from %s", sender
                )
                return
            ip = decoded.get("ip")
            if ip is None or ip == "":
                ip = sender
            if not isinstance(ip, str):
                raise ValueError("Missing IPv4 address")
            decoded["ip"] = str(IPv4Address(ip))
            self.device_found(decoded)
        except Exception:
            _LOGGER.debug(
                "Ignoring invalid Tuya discovery packet from %s (%d bytes)",
                sender,
                len(data),
            )

    def device_found(self, device):
        """Discover a new device."""
        gwid, ip = device.get("gwId"), device.get("ip")
        now = monotonic()
        for stale_id in [
            k for k, seen in self._last_seen.items() if now - seen > STALE_DEVICE_AFTER
        ]:
            self._last_seen.pop(stale_id, None)
            self.devices.pop(stale_id, None)
        self._last_seen[gwid] = now
        # If device found but the ip changed.
        if gwid in self.devices and (self.devices[gwid].get("ip") != ip):
            self.devices.pop(gwid)

        if gwid not in self.devices:
            self.devices[gwid] = device
            # Sort devices by ip.
            sort_devices = sorted(
                self.devices.items(), key=lambda item: IPv4Address(item[1]["ip"])
            )
            self.devices = dict(sort_devices)

            _LOGGER.debug("Discovered a Tuya device at %s", ip)
        if self._callback:
            self._callback(device)


async def discover(hass: HomeAssistant | None = None) -> dict[str, dict]:
    """Start a one-shot listener, solicit announcements and return the devices."""
    discovery = TuyaDiscovery()
    try:
        await discovery.start()
        return await discovery.async_discover(hass)
    finally:
        discovery.close()
