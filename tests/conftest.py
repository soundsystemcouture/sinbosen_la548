from pathlib import Path

from sinbosen_la548.client import Client
from sinbosen_la548.protocol import Frame, Opcode
from sinbosen_la548.service import ControlKey

SNAPSHOT = (Path(__file__).parent / "fixtures" / "read_group_sample.bin").read_bytes()


def pytest_addoption(parser):
    group = parser.getgroup("e2e")
    group.addoption("--run-e2e", action="store_true", help="run browser E2E tests")
    group.addoption("--review-videos", action="store_true", help="slow browser E2E tests for review recordings")
    group.addoption("--e2e-artifacts", default="ignore/playwright", help="browser E2E artifact directory")


def pytest_configure(config):
    config.addinivalue_line("markers", "e2e: isolated Chromium UI end-to-end test")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-e2e"):
        return
    import pytest

    skip = pytest.mark.skip(reason="pass --run-e2e to launch browser E2E tests")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip)


class FakeTransport:
    """Stands in for Transport in Client tests - no real socket."""

    is_usb = False

    def __init__(self) -> None:
        self.calls: list[tuple[object, bytes, dict[str, object]]] = []
        self.responses: dict[object, bytes] = {}

    def request(self, opcode: object, payload: bytes = b"", *, timeout: float = 2.0, **kwargs: object) -> Frame:
        self.calls.append((opcode, payload, kwargs))
        return Frame(opcode=Opcode.WRITE_MODULE_ID, payload=self.responses.get(opcode, payload))


def client_with_fake_transport() -> tuple[Client, FakeTransport]:
    client = Client.__new__(Client)
    fake = FakeTransport()
    client._transport = fake  # type: ignore[assignment]
    return client, fake


# (offset in the channel's block, length), from docs/SETTINGS_READBACK.md "Packed offsets".
_BASE = {"mute": (0, 1), "polarity": (1, 1), "gain": (4, 2), "delay": (6, 2)}
_IN_BLOCKS = _BASE | {"input_source": (8, 6), "expander": (14, 10), "dyneq": (24, 18), "eq": (78, 9),
                      "frequency_shifter": (141, 3), "fir": (144, 9)}
_OUT_BLOCKS = _BASE | {"compressor": (8, 10), "limiter": (18, 10), "hp": (28, 5), "lp": (33, 5), "eq": (38, 9),
                       "fir": (173, 9)}


def stored_at(key: ControlKey) -> slice:
    """Where a settings snapshot holds `key`; for a route, only its value byte."""
    if key.block == "route":
        start, length = 2068 + (key.channel * 8 + key.index) * 3 + 2, 1
    else:
        offset, length = (_OUT_BLOCKS if key.output else _IN_BLOCKS)[key.block]
        start = (612 + 182 * key.channel if key.output else 153 * key.channel) + offset + max(key.index, 0) * length
    return slice(start, start + length)


def _addressed(payload: bytes, header: dict[str, object]) -> tuple[ControlKey, bytes]:
    """The control a parameter write addresses, and the bytes a unit stores for it; docs/PROTOCOL.md
    "Implemented controls"."""
    direction, channel, module = (header[name] for name in ("channel_type", "channel_id", "module_id"))
    assert isinstance(direction, int) and isinstance(channel, int) and isinstance(module, int)
    if direction == 2:
        assert (channel, module) == (0, 0)
        return ControlKey(False, payload[0], "route", payload[1]), payload[2:]
    output = direction == 1
    assert header["data_id"] == (module if module < 4 else 0)
    if 4 <= module <= 34:
        return ControlKey(output, channel, "eq", module - 4), payload
    if 35 <= module <= 37:
        return ControlKey(output, channel, "dyneq", module - 35), payload
    block = {0: "mute", 1: "gain", 2: "polarity", 3: "delay", 38: "hp", 39: "lp", 40: "compressor", 41: "limiter",
             42: "expander", 43: "input_source", 48: "frequency_shifter", 49: "fir"}[module]
    return ControlKey(output, channel, block), payload


class SimulatedUnit(FakeTransport):
    """Stores parameter writes in a settings snapshot the way the unit does.

    `ignores` are controls whose writes it acknowledges and drops.
    """

    def __init__(self, snapshot: bytes = SNAPSHOT) -> None:
        super().__init__()
        self.stored = bytearray(snapshot)
        self.locked = False
        self.ignores: set[ControlKey] = set()
        self.writes: list[tuple[ControlKey, bytes]] = []
        self.client = Client.__new__(Client)
        self.client._transport = self  # type: ignore[assignment]

    def request(self, opcode: object, payload: bytes = b"", *, timeout: float = 2.0, **kwargs: object) -> Frame:
        if opcode == Opcode.READ_GROUP:
            return Frame(opcode=Opcode.READ_GROUP, payload=bytes(self.stored))
        if opcode == Opcode.READ_LOCK_STATE:
            return Frame(opcode=Opcode.READ_LOCK_STATE, payload=bytes([self.locked]) + b"0000")
        assert opcode == Opcode.WRITE_MODULE_ID
        key, value = _addressed(payload, kwargs)
        where = stored_at(key)
        assert len(value) == where.stop - where.start, key
        self.writes.append((key, value))
        if key not in self.ignores:
            self.stored[where] = value
        return super().request(opcode, payload, timeout=timeout, **kwargs)
