"""BLE handshake tests against a simulated Tuya device using the real framing."""

import asyncio
import hashlib
import importlib
from struct import pack, unpack
from types import SimpleNamespace

from Crypto.Cipher import AES
import pytest

from custom_components.localtuya.core.tuya_ble_lib import TuyaBLEDevice

MODULE = importlib.import_module(TuyaBLEDevice.__module__)
LOCAL_KEY = "abcdef0123456789"
SRAND = b"123456"
LOGIN_KEY = hashlib.md5(LOCAL_KEY[:6].encode()).digest()
SESSION_KEY = hashlib.md5(LOCAL_KEY[:6].encode() + SRAND).digest()
INFO, PAIR, STATUS = 0x0000, 0x0001, 0x0003


class FakeClient:
    """One connection to a device answering only one device info request shape."""

    def __init__(self, on_disconnect, accepts, duplicate=False, drop=False):
        self.on_disconnect = on_disconnect
        self.accepts = accepts
        self.duplicate = duplicate
        self.drop = drop
        self.is_connected = True
        self.handler = None
        self.requests = []
        self._buffer = b""
        self._length = 0
        self._version = 0

    async def start_notify(self, _char, handler):
        self.handler = handler

    async def stop_notify(self, _char):
        self.handler = None

    async def disconnect(self):
        if self.is_connected:
            self.is_connected = False
            self.on_disconnect(self)

    def lose_link(self):
        self.is_connected = False
        self.on_disconnect(self)

    async def write_gatt_char(self, _char, packet, _response):
        packet = bytes(packet)
        if packet[0] == 0:
            self._length, self._version = packet[1], packet[2] >> 4
            self._buffer = packet[3:]
        else:
            self._buffer += packet[1:]
        if len(self._buffer) == self._length:
            self._handle(self._buffer)

    def _handle(self, message):
        key = LOGIN_KEY if message[0] == 4 else SESSION_KEY
        raw = AES.new(key, AES.MODE_CBC, message[1:17]).decrypt(message[17:])
        seq, _, code, length = unpack(">IIHH", raw[:12])
        payload = raw[12 : 12 + length]
        self.requests.append((code, seq, self._version, payload))
        if code == INFO:
            if self.drop:
                asyncio.get_running_loop().call_soon(self.lose_link)
            elif (self._version, payload) == self.accepts:
                # Reports protocol 3, whatever request shape it wants.
                info = bytes((1, 0, 3, 0, 0, 1)) + SRAND + bytes((1, 0)) + b"A" * 32
                self._reply(LOGIN_KEY, 4, seq, code, info)
        elif code in (PAIR, STATUS):
            self._reply(SESSION_KEY, 5, seq, code, b"\x00")

    def _reply(self, key, flag, seq, code, data):
        raw = pack(">IIHH", 1, seq, code, len(data)) + data
        raw += pack(">H", TuyaBLEDevice._calc_crc16(raw))
        raw += bytes(-len(raw) % 16)
        iv = hashlib.md5(raw).digest()
        message = bytes((flag,)) + iv + AES.new(key, AES.MODE_CBC, iv).encrypt(raw)
        fragments = [bytes((0, len(message), 0x30)) + message[:17]]
        for num, pos in enumerate(range(17, len(message), 19), start=1):
            fragments.append(bytes((num,)) + message[pos : pos + 19])
        loop = asyncio.get_running_loop()
        for fragment in fragments:
            for _ in range(2 if self.duplicate else 1):
                loop.call_soon(self._notify, fragment)

    def _notify(self, fragment):
        if self.handler:
            self.handler(0, bytearray(fragment))


@pytest.fixture(name="make")
def fixture_make(monkeypatch):
    """Return a factory for a device whose connections are FakeClients."""
    monkeypatch.setattr(MODULE, "DEVICE_INFO_WAIT_TIMEOUT", 0.05, raising=False)

    def make(options):
        clients = []

        async def establish(_cls, _dev, _name, on_disconnect, **_kwargs):
            index = min(len(clients), len(options) - 1)
            clients.append(FakeClient(on_disconnect, **options[index]))
            return clients[-1]

        monkeypatch.setattr(MODULE, "establish_connection", establish)
        monkeypatch.setattr(MODULE, "global_connect_lock", asyncio.Lock())
        device = TuyaBLEDevice(None, SimpleNamespace(address="AA:BB:CC:DD:EE:FF"))
        device._device_info = SimpleNamespace(uuid="u" * 16, device_id="d" * 20)
        device._local_key = LOCAL_KEY[:6].encode()
        device._login_key = LOGIN_KEY
        return device, clients

    return make


SHAPES = [(2, b""), (2, b"\x00\xf3"), (3, b"")]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_silent_device_gets_the_other_request_shapes(make, shape):
    """A device dropping unknown requests connects with the one it answers."""
    device, clients = make([{"accepts": shape}])

    async with asyncio.timeout(3):
        await device.update()

    assert device._is_paired
    assert len(clients) == SHAPES.index(shape) + 1
    # Failed links are closed, and each connection counts packets from 1.
    assert [client.is_connected for client in clients[:-1]] == [False] * (
        len(clients) - 1
    )
    assert all(client.requests[0][1] == 1 for client in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_reconnect_repeats_the_answered_request_shape(make, shape):
    """The protocol version the device reports must not change the request."""
    device, clients = make([{"accepts": shape}])
    async with asyncio.timeout(3):
        await device.update()
        first = len(clients)

        clients[-1].lose_link()
        await device.update()

    assert device._is_paired
    assert len(clients) == first + 1
    assert clients[-1].requests[0][2:] == shape


@pytest.mark.asyncio
async def test_link_loss_ends_the_wait_for_a_response(make):
    """A dropped link must be retried at once, not after the response timeout."""
    device, clients = make(
        [{"accepts": None, "drop": True}, {"accepts": (2, b"\x00\xf3")}]
    )

    async with asyncio.timeout(3):
        await device.update()

    assert device._is_paired
    assert len(clients) == 2


@pytest.mark.asyncio
async def test_duplicated_notifications_are_reassembled(make):
    """Fragments delivered twice must not discard the response."""
    device, clients = make([{"accepts": (2, b""), "duplicate": True}])

    async with asyncio.timeout(3):
        await device.update()

    assert device._is_paired
    assert len(clients) == 1


@pytest.mark.asyncio
async def test_late_disconnect_of_an_old_client_is_ignored(make):
    """An old client's callback must not drop the connection in use."""
    device, clients = make([{"accepts": None, "drop": True}, {"accepts": SHAPES[1]}])
    async with asyncio.timeout(3):
        await device.update()

    device._disconnected(clients[0])

    assert device.is_connected
    assert device._client is clients[-1]
