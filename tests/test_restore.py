"""restore_snapshot against a simulated unit that stores writes byte for byte."""

from dataclasses import replace

import pytest
from conftest import SNAPSHOT, SimulatedUnit, stored_at

from sinbosen_la548.protocol import Opcode
from sinbosen_la548.restore import RestoreIncomplete, restore_snapshot
from sinbosen_la548.service import ControlKey, controls, replace_control
from sinbosen_la548.settings import decode_settings

FACTORY_COMPRESSOR = bytes.fromhex("20030900320000000000")
FACTORY_LIMITER = bytes.fromhex("20030900320080000000")
# A byte whose change still decodes: the enable flag of a block, or the value itself.
CHANGEABLE = {"compressor": 8, "limiter": 8, "expander": 8, "hp": 4, "lp": 4, "eq": 8, "dyneq": 17,
              "input_source": 5, "frequency_shifter": 2, "fir": 0, "mute": 0, "polarity": 0, "route": 0,
              "gain": 0, "delay": 0}


def _changed(unit: SimulatedUnit, *keys: ControlKey) -> None:
    for key in keys:
        unit.stored[stored_at(key).start + CHANGEABLE[key.block]] ^= 1


def _factory_dynamics(*outputs: int) -> bytes:
    snapshot = bytearray(SNAPSHOT)
    for output in outputs:
        snapshot[stored_at(ControlKey(True, output, "compressor"))] = FACTORY_COMPRESSOR
        snapshot[stored_at(ControlKey(True, output, "limiter"))] = FACTORY_LIMITER
    return bytes(snapshot)


def test_every_control_goes_back_to_its_own_bytes():
    keys = list(controls(decode_settings(SNAPSHOT)))
    assert {key.block for key in keys} == set(CHANGEABLE)
    for key in keys:
        unit = SimulatedUnit()
        _changed(unit, key)
        assert unit.stored != SNAPSHOT
        assert restore_snapshot(unit.client, SNAPSHOT) == (key,)
        assert unit.writes == [(key, SNAPSHOT[stored_at(key)])], key.label
        assert unit.stored == SNAPSHOT


def test_factory_dynamics_come_back_after_normal_writes():
    as_delivered = _factory_dynamics(0, 1)
    unit = SimulatedUnit(as_delivered)
    snapshot = unit.client.read_settings()
    assert snapshot.outputs[0].limiter.threshold_db == snapshot.outputs[0].compressor.threshold_db == 340
    for output in (0, 1):
        unit.client.set_limiter(output, threshold_db=-20.0, start_time_ms=1.0, release_time_ms=100.0, enabled=True,
                                detection_type=1)
        unit.client.set_compressor(output, threshold_db=-30.0, start_time_ms=5.0, release_time_ms=200.0, ratio=4.0,
                                   enabled=True, output=True)
    unit.writes.clear()

    written = restore_snapshot(unit.client, snapshot)

    assert set(written) == {ControlKey(True, o, block) for o in (0, 1) for block in ("limiter", "compressor")}
    assert {raw for _, raw in unit.writes} == {FACTORY_LIMITER, FACTORY_COMPRESSOR}
    assert unit.stored == as_delivered


def test_a_block_that_differs_only_in_an_unused_byte_is_written():
    # A normal write zeroes the limiter's ratio slot, which no decoded value shows.
    key = ControlKey(True, 0, "limiter")
    snapshot = bytearray(SNAPSHOT)
    snapshot[stored_at(key).start + 6] = 0x80
    unit = SimulatedUnit()
    assert decode_settings(bytes(snapshot)).outputs[0].limiter.threshold_db == 0
    assert restore_snapshot(unit.client, bytes(snapshot)) == (key,)
    assert unit.stored == snapshot


def test_nothing_is_written_when_nothing_differs():
    unit = SimulatedUnit()
    assert restore_snapshot(unit.client, decode_settings(SNAPSHOT)) == ()
    assert unit.writes == []


def test_mutes_go_first_and_unmutes_last():
    muted, unmuted, delay = (ControlKey(True, 7, "mute"), ControlKey(True, 0, "mute"), ControlKey(True, 3, "delay"))
    snapshot = bytearray(SNAPSHOT)
    snapshot[stored_at(muted)] = b"\x00"
    unit = SimulatedUnit(bytes(snapshot))
    _changed(unit, unmuted, delay, muted)
    restore_snapshot(unit.client, bytes(snapshot))
    assert [key for key, _ in unit.writes] == [muted, delay, unmuted]


def test_edited_settings_are_refused_before_any_write():
    unit = SimulatedUnit()
    settings = unit.client.read_settings()
    key = ControlKey(True, 0, "limiter")
    louder = replace_control(settings, key, replace(settings.outputs[0].limiter, threshold_db=20.0))
    raw = replace_control(settings, key, replace(settings.outputs[0].limiter, raw=b"\xff" * 10))
    _changed(unit, ControlKey(True, 0, "delay"))
    for edited in (louder, raw):
        with pytest.raises(ValueError, match="edited"):
            restore_snapshot(unit.client, edited)
    assert unit.writes == []


@pytest.mark.parametrize("snapshot", [b"", SNAPSHOT[:-1], bytes(2464)])
def test_bytes_that_do_not_decode_are_refused(snapshot):
    unit = SimulatedUnit()
    with pytest.raises(ValueError):
        restore_snapshot(unit.client, snapshot)
    assert unit.writes == []


def test_a_gain_above_the_limit_is_refused_before_any_write():
    snapshot = bytearray(SNAPSHOT)
    snapshot[stored_at(ControlKey(True, 7, "gain"))] = (921).to_bytes(2, "little")  # +12.1 dB
    unit = SimulatedUnit()
    _changed(unit, ControlKey(False, 0, "mute"))
    with pytest.raises(ValueError, match="volume out of range"):
        restore_snapshot(unit.client, bytes(snapshot))
    assert unit.writes == []


def test_a_locked_unit_is_refused_before_any_write():
    unit = SimulatedUnit()
    _changed(unit, ControlKey(True, 0, "delay"))
    unit.locked = True
    with pytest.raises(PermissionError, match="locked"):
        restore_snapshot(unit.client, SNAPSHOT)
    assert unit.writes == []


def test_a_write_that_does_not_land_is_reported_after_the_others_did():
    stuck, moved = ControlKey(True, 0, "limiter"), ControlKey(True, 5, "delay")
    unit = SimulatedUnit()
    _changed(unit, stuck, moved)
    unit.ignores.add(stuck)
    with pytest.raises(RestoreIncomplete, match="1 control did not come back: Output 1: limiter") as raised:
        restore_snapshot(unit.client, SNAPSHOT)
    assert raised.value.controls == (stuck,)
    assert raised.value.readback == unit.stored
    assert unit.stored[stored_at(moved)] == SNAPSHOT[stored_at(moved)]


@pytest.mark.parametrize("also_a_control", [False, True])
def test_a_difference_outside_the_controls_is_reported(also_a_control):
    unit = SimulatedUnit()
    unit.stored[-1] ^= 1  # the end of output 8's name
    if also_a_control:
        _changed(unit, ControlKey(True, 0, "delay"))
    with pytest.raises(RestoreIncomplete, match="every setting is back, but 1 byte .* offset 2463") as raised:
        restore_snapshot(unit.client, SNAPSHOT)
    assert raised.value.controls == ()
    assert unit.stored[:-1] == SNAPSHOT[:-1]


def test_calling_again_finishes_a_restore_that_lost_its_link():
    unit = SimulatedUnit()
    keys = [ControlKey(True, output, "delay") for output in range(3)]
    _changed(unit, *keys)
    answer = unit.request

    def request(opcode, payload=b"", **kwargs):
        if opcode == Opcode.WRITE_MODULE_ID and len(unit.writes) == 1:
            raise TimeoutError("no reply")
        return answer(opcode, payload, **kwargs)

    unit.request = request
    with pytest.raises(TimeoutError):
        restore_snapshot(unit.client, SNAPSHOT)
    unit.request = answer
    assert restore_snapshot(unit.client, SNAPSHOT) == tuple(keys[1:])
    assert unit.stored == SNAPSHOT
