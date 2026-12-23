"""Offline checks of hardware_test.write_check against a fake unit - no
device. The fake applies writes to an in-memory settings snapshot the way a
well-behaved unit would; each test then breaks it in one specific way."""

import os
import signal
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from hardware_test import restore, write_check
from sinbosen_la548 import usb
from sinbosen_la548.service import ControlKey, changes, controls, normalize_control, replace_control
from sinbosen_la548.settings import DeviceSettings, decode_settings

FIXTURE = Path(__file__).parent / "fixtures" / "read_group_sample.bin"

Hook = Callable[["FakeUnit", ControlKey, object], bool]


def _plain(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return tuple(getattr(value, f.name) for f in fields(value) if f.name != "raw")
    return value


class FakeUnit:
    def __init__(self, *, locked: bool = False, hook: Hook | None = None) -> None:
        self.settings: DeviceSettings = decode_settings(FIXTURE.read_bytes())
        self.locked = locked
        self.hook = hook
        self.writes: list[tuple[ControlKey, object]] = []
        # Stands in for snapshot bytes no decoded control covers.
        self.undecoded = b"\x00"
        self.group_reads = 0
        self.link_up = True
        self.closed = 0
        # Replies still to be lost; -1 for all of them.
        self.lost_replies = 0

    def answer(self) -> None:
        if self.lost_replies:
            self.lost_replies -= self.lost_replies > 0
            raise TimeoutError("no reply")

    def close(self) -> None:
        self.closed += 1

    def read_settings(self) -> DeviceSettings:
        self.answer()
        return self.settings

    def read_group(self) -> bytes:
        self.answer()
        # Changes exactly when a control's value does.
        self.group_reads += 1
        return repr([(key, _plain(value)) for key, value in controls(self.settings).items()]).encode() + self.undecoded

    def read_lock_state(self) -> SimpleNamespace:
        return SimpleNamespace(locked=self.locked)

    def store(self, key: ControlKey, value: object) -> None:
        self.settings = replace_control(self.settings, key, normalize_control(key, value))


def fake_write(client: FakeUnit, key: ControlKey, value: object) -> None:
    client.answer()
    client.writes.append((key, value))
    if client.hook is None or not client.hook(client, key, value):
        client.store(key, value)


@pytest.fixture(autouse=True)
def _writes_go_to_the_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore, "write_control", fake_write)
    monkeypatch.setattr(usb, "resolve_address", lambda address: address)
    monkeypatch.setattr(write_check, "RETRY_PAUSE_S", 0.0)
    monkeypatch.setattr(write_check, "RESTORE_LIMIT_S", 0.2)


def _apply(settings: DeviceSettings, step: write_check.Step) -> DeviceSettings:
    return replace_control(settings, step.key, normalize_control(step.key, step.value))


def test_candidates_cover_every_kind_of_setting():
    steps = write_check.candidates(FakeUnit().settings)
    assert [(s.key.block, s.key.output, s.key.channel, s.key.index) for s in steps] == [
        ("mute", True, 7, -1), ("gain", True, 7, -1), ("polarity", True, 7, -1), ("delay", True, 7, -1),
        ("route", False, 3, 7),
        ("hp", True, 7, -1), ("hp", True, 7, -1), ("hp", True, 7, -1), ("hp", True, 7, -1),
        ("lp", True, 7, -1), ("lp", True, 7, -1),
        ("eq", True, 7, 14),
    ]


def test_candidates_are_named_for_the_operator():
    names = [s.name for s in write_check.candidates(FakeUnit().settings)]
    assert names[3] == "Out 8 delay"
    assert names[4] == "In D to Out 8 route"
    assert names[5] == "Out 8 high-pass frequency"
    assert names[11] == "Out 8 EQ band 15"


def test_candidates_always_differ_from_current():
    base = FakeUnit().settings
    shifted = base
    for step in write_check.candidates(base):
        shifted = _apply(shifted, step)
    for settings in (base, shifted):
        for step in write_check.candidates(settings):
            assert [c.key for c in changes(settings, _apply(settings, step))] == [step.key], step.name


def test_gain_candidate_rises_only_when_it_cannot_fall():
    base = FakeUnit().settings
    key = ControlKey(True, 7, "gain")
    current = controls(base)[key]
    assert write_check.candidates(base)[1].value == pytest.approx(current - 1.0)
    # Walk down to the bottom of the range, where lowering is no longer possible.
    floor = base
    while True:
        value = controls(floor)[key]
        try:
            lower = replace_control(floor, key, normalize_control(key, value - 1.0))
        except ValueError:
            break
        if controls(lower)[key] == value:
            break
        floor = lower
    assert write_check.candidates(floor)[1].value > controls(floor)[key]


def test_clean_run_passes_and_leaves_the_unit_as_found():
    unit = FakeUnit()
    before = unit.read_group()
    report = write_check.run(unit)
    assert report.passed and report.restored
    assert [r.outcome for r in report.results] == ["ok"] * 12
    assert unit.read_group() == before


def test_each_step_is_undone_before_the_next():
    unit = FakeUnit()
    base = unit.settings
    write_check.run(unit)
    keys = [key for key, _ in unit.writes]
    assert keys[0::2] == keys[1::2] == [s.key for s in write_check.candidates(base)]


def test_ack_without_change_stops_the_run():
    unit = FakeUnit(hook=lambda u, key, value: key.block == "delay")
    report = write_check.run(unit)
    assert [r.outcome for r in report.results] == ["ok", "ok", "ok", "no change"] + ["not run"] * 8
    assert not report.passed and report.restored


def test_wrong_value_is_reported_with_what_was_read():
    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        if key.block != "gain" or len(unit.writes) != 3:
            return False
        unit.store(key, value + 0.5)
        return True

    report = write_check.run(FakeUnit(hook=hook))
    assert report.results[1].outcome == "wrong value"
    assert "read back" in report.results[1].detail
    assert report.results[2].outcome == "not run"
    assert not report.passed and report.restored


def test_write_that_touches_another_control_is_reported():
    neighbour = ControlKey(True, 6, "polarity")

    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        if key == ControlKey(True, 7, "polarity") and len(unit.writes) == 5:
            unit.store(neighbour, not controls(unit.settings)[neighbour])
        return False

    unit = FakeUnit(hook=hook)
    before = unit.read_group()
    report = write_check.run(unit)
    assert report.results[2].outcome == "other controls changed"
    assert "Output 7: polarity" in report.results[2].detail
    assert not report.passed and report.restored
    assert unit.read_group() == before


def _applied_but_unanswered(block: str, lost_replies: int) -> Hook:
    """The first write to `block` takes effect, then the unit loses this many replies."""
    seen: list[ControlKey] = []

    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        if key.block != block or seen:
            return False
        seen.append(key)
        unit.store(key, value)
        unit.lost_replies = lost_replies
        raise TimeoutError("no reply")

    return hook


@pytest.mark.parametrize("lost_replies", [0, 5])
def test_a_write_that_took_effect_without_a_reply_is_put_back(lost_replies: int):
    unit = FakeUnit(hook=_applied_but_unanswered("route", lost_replies))
    before = unit.read_group()
    report = write_check.run(unit)
    assert report.results[4].outcome == "error" and "no reply" in report.results[4].detail
    assert report.results[5].outcome == "not run"
    assert len(unit.writes) == 4 * 2 + 1 + 1  # four steps and their undos, the route, the restore
    assert report.restored and unit.read_group() == before


def test_a_unit_that_never_answers_again_is_unconfirmed():
    report = write_check.run(FakeUnit(hook=_applied_but_unanswered("route", -1)))
    assert report.restoration == write_check.Restoration(write_check.Final.UNCONFIRMED, "no reply", False)
    assert not report.restored and not report.passed


def test_lost_replies_after_the_last_step_are_not_a_failed_restore():
    # Every step was undone and read back; only the final confirmation is lost.
    def run(lost_replies: int) -> write_check.Report:
        unit = FakeUnit()
        steps = write_check.candidates(unit.settings)

        class Last(FakeUnit):
            def read_group(self) -> bytes:
                raw = super().read_group()
                if self.group_reads == 2 + len(steps):  # two before the first write, one after each undo
                    self.lost_replies = lost_replies
                return raw

        return write_check.run(Last())

    assert run(3).passed
    report = run(-1)
    assert [r.outcome for r in report.results] == ["ok"] * 12
    assert report.restoration.final is write_check.Final.UNCONFIRMED
    assert report.restoration.last_seen_as_found


def _ignores_every_undo(unit: FakeUnit, key: ControlKey, value: object) -> bool:
    return len(unit.writes) > 1


def test_a_unit_that_ignores_the_restore_is_reported_without_retrying_for_long():
    unit = FakeUnit(hook=_ignores_every_undo)
    report = write_check.run(unit)
    assert report.restoration.final is write_check.Final.CHANGED
    assert "Output 8: mute" in report.restoration.detail
    assert len(unit.writes) == 2 + write_check.MAX_REFUSALS


def test_step_that_cannot_be_undone_is_an_error():
    # The second mute write (the undo) is acknowledged but ignored.
    unit = FakeUnit(hook=lambda u, key, value: key.block == "mute" and len(u.writes) == 2)
    report = write_check.run(unit)
    assert report.results[0].outcome == "error" and "could not be undone" in report.results[0].detail
    assert report.results[1].outcome == "not run"


def test_locked_unit_is_refused_before_any_write():
    unit = FakeUnit(locked=True)
    with pytest.raises(RuntimeError, match="locked"):
        write_check.run(unit)
    assert unit.writes == []


def test_on_baseline_gets_the_snapshot_before_the_first_write():
    unit = FakeUnit()
    before = unit.read_group()
    got: list[tuple[bytes, int]] = []
    write_check.run(unit, on_baseline=lambda raw: got.append((raw, len(unit.writes))))
    assert got == [(before, 0)]


def test_the_backup_is_not_saved_when_a_later_read_fails():
    class Undecodable(FakeUnit):
        def read_settings(self) -> DeviceSettings:
            raise ValueError("does not decode")

    with pytest.raises(ValueError):
        write_check.run(Undecodable(), on_baseline=lambda raw: pytest.fail("nothing will be written"))


def test_markdown_has_one_row_per_step_and_a_restore_line():
    text = write_check.markdown(write_check.run(FakeUnit()))
    assert sum(line.startswith("| Out 8") or line.startswith("| In D") for line in text.splitlines()) == 12
    assert "| Out 8 delay |" in text
    assert "Unit back exactly as it was found: yes." in text


def test_markdown_says_when_the_unit_was_not_restored_or_not_confirmed():
    text = write_check.markdown(write_check.run(FakeUnit(hook=_ignores_every_undo)))
    assert "as it was found: no." in text
    text = write_check.markdown(write_check.run(FakeUnit(hook=_applied_but_unanswered("gain", -1))))
    assert "as it was found: could not confirm." in text


def test_every_kind_of_setting_can_be_shown():
    # --restore lists whatever differs, not only what the check writes.
    for key, value in controls(FakeUnit().settings).items():
        assert "raw=b" not in write_check._shown(value), key.label


def test_change_outside_the_decoded_controls_stops_the_run():
    # The first write also flips a snapshot byte that no control decodes.
    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        if len(unit.writes) == 1:
            unit.undecoded = b"\x01"
        return False

    report = write_check.run(FakeUnit(hook=hook))
    assert report.results[0].outcome == "error"
    assert "could not be undone" in report.results[0].detail and "1 byte" in report.results[0].detail
    assert report.results[1].outcome == "not run"
    assert report.restoration.final is write_check.Final.CHANGED
    assert "every setting is back, but 1 byte" in report.restoration.detail


def test_snapshot_that_changes_on_its_own_is_refused_before_any_write():
    class Drifting(FakeUnit):
        def read_group(self) -> bytes:
            return super().read_group() + bytes([self.group_reads])

    unit = Drifting()
    with pytest.raises(RuntimeError, match="not stable"):
        write_check.run(unit)
    assert unit.writes == []


def _signals_itself(block: str, number: int) -> Hook:
    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        if key.block == block:
            unit.store(key, value)
            os.kill(os.getpid(), number)
            return True
        return False

    return hook


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_mid_write_lets_the_step_finish_and_undo(tmp_path, capfd, number):
    unit = FakeUnit(hook=_signals_itself("delay", number))
    before = unit.read_group()
    previous = signal.getsignal(number)
    code, _ = _main(unit, tmp_path)
    captured = capfd.readouterr()
    assert code == 1 and unit.read_group() == before
    assert len(unit.writes) == 4 * 2
    assert "Stopping" in captured.err and "as it was found: yes." in captured.out
    assert captured.out.count("not run") == 8
    assert signal.getsignal(number) is previous


def test_only_a_second_ctrl_c_during_the_restore_gives_up(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(write_check, "RESTORE_LIMIT_S", 30.0)
    monkeypatch.setattr(write_check, "KEYPRESS_GAP_S", 0.0)
    reads_at_press: list[int] = []

    class Interrupted(FakeUnit):
        lost = 0

        def answer(self) -> None:
            if self.lost_replies:
                self.lost += 1
                if self.lost in (3, 6):
                    reads_at_press.append(self.lost)
                    os.kill(os.getpid(), signal.SIGINT)
            super().answer()

    unit = Interrupted(hook=_applied_but_unanswered("mute", -1))
    code, backup = _main(unit, tmp_path)
    err = capfd.readouterr().err
    assert code == 3 and reads_at_press == [3, 6] and unit.lost == 6
    assert "Press Ctrl-C again to give up" in err
    assert "Could not confirm" in err and str(backup) in err


def test_a_signal_delivered_twice_counts_as_one_key_press():
    interrupts = write_check.Interrupts()
    interrupts.begin_restore()
    interrupts._received()
    interrupts._received()
    assert interrupts.stop and not interrupts.give_up


class _Connected:
    """Stands in for `Client(address)` used as a context manager."""

    def __init__(self, unit: FakeUnit, opened: list[str]) -> None:
        self.unit, self.opened = unit, opened

    def __call__(self, address: str) -> "_Connected":
        self.opened.append(address)
        return self

    def __enter__(self) -> FakeUnit:
        return self.unit

    def __exit__(self, *exc: object) -> None:
        return None


def _main(unit: FakeUnit, tmp_path: Path, *extra: str) -> tuple[int, Path]:
    backup = tmp_path / "deep" / "b.bin"
    code = write_check.main(["usb", "--amps-off", "--backup", str(backup), *extra], connect=_Connected(unit, []))
    return code, backup


def test_main_refuses_without_amps_off(capsys):
    opened: list[str] = []
    code = write_check.main(["usb"], connect=_Connected(FakeUnit(), opened))
    assert code == 2 and opened == []
    assert "--amps-off" in capsys.readouterr().err


def test_main_clean_run_prints_the_table_and_exits_0(tmp_path, capsys):
    unit = FakeUnit()
    before = unit.read_group()
    code, backup = _main(unit, tmp_path)
    assert code == 0
    assert "| Out 8 delay |" in capsys.readouterr().out
    assert backup.read_bytes() == before


def test_main_defaults_to_the_usb_address(tmp_path):
    opened: list[str] = []
    write_check.main(["--amps-off", "--backup", str(tmp_path / "b.bin")], connect=_Connected(FakeUnit(), opened))
    assert opened == ["usb"]


def test_main_backup_is_written_before_the_first_write(tmp_path):
    backup = tmp_path / "deep" / "b.bin"
    seen: list[bool] = []

    def hook(unit: FakeUnit, key: ControlKey, value: object) -> bool:
        seen.append(backup.exists())
        return False

    _main(FakeUnit(hook=hook), tmp_path)
    assert seen and all(seen)


def test_main_step_failure_exits_1(tmp_path, capsys):
    code, _ = _main(FakeUnit(hook=lambda u, key, value: key.block == "delay"), tmp_path)
    captured = capsys.readouterr()
    assert code == 1
    assert "| Out 8 delay |" in captured.out and "no change" in captured.out
    assert "Out 8 delay" in captured.err


def test_failed_restore_exits_2_and_gives_the_command_that_puts_it_back(tmp_path, capsys):
    code, backup = _main(FakeUnit(hook=_ignores_every_undo), tmp_path)
    err = capsys.readouterr().err
    assert code == 2 and backup.exists()
    assert "NOT restored" in err
    assert (f"uv run --extra usb python -m hardware_test.write_check usb --amps-off --restore {backup}") in err


def test_an_unanswered_restore_exits_3_and_says_what_is_known(tmp_path, capsys):
    code, backup = _main(FakeUnit(hook=_applied_but_unanswered("gain", -1)), tmp_path)
    err = capsys.readouterr().err
    assert code == 3 and backup.exists()
    assert "Could not confirm" in err and "A change may still be in place." in err
    assert "NOT restored" not in err and f"--restore {backup}" in err


def test_a_replugged_usb_unit_is_reopened_by_serial_and_put_back(tmp_path, monkeypatch):
    monkeypatch.setattr(usb, "resolve_address", lambda address: "usb:SERIAL")
    unplugged = FakeUnit(hook=_applied_but_unanswered("polarity", -1))
    before = FakeUnit().read_group()
    opened: list[str] = []

    def connect(address: str) -> _Connected:
        opened.append(address)
        if len(opened) == 1:
            return _Connected(unplugged, [])
        assert unplugged.closed == len(opened) - 1  # never two handles on one unit
        if len(opened) < 4:
            raise usb.USBSetupError("no LA448 found on USB")
        unplugged.lost_replies, unplugged.link_up = 0, True
        return _Connected(unplugged, [])

    original = unplugged.answer

    def answer() -> None:
        unplugged.link_up = not unplugged.lost_replies
        original()

    unplugged.answer = answer  # type: ignore[method-assign]
    code = write_check.main(["usb", "--amps-off", "--backup", str(tmp_path / "b.bin")], connect=connect)
    assert code == 1
    assert opened == ["usb:SERIAL"] * 4
    assert unplugged.read_group() == before


def test_a_network_unit_is_never_reopened(tmp_path):
    # Its socket survives a dropout, and quick new sessions have upset the unit before.
    opened: list[str] = []
    unit = FakeUnit(hook=_applied_but_unanswered("gain", 5))
    unit.link_up = False
    code = write_check.main(["192.0.2.1", "--amps-off", "--backup", str(tmp_path / "b.bin")],
                            connect=_Connected(unit, opened))
    assert code == 1 and opened == ["192.0.2.1"]


class SnapshotUnit(FakeUnit):
    """Reads back a snapshot that decodes, as --restore needs."""

    def read_group(self) -> bytes:
        self.answer()
        found = decode_settings(FIXTURE.read_bytes())
        return found.raw if not changes(found, self.settings) else found.raw[:-1] + b"\xff"


def _restore_file(unit: FakeUnit, path: Path, *extra: str) -> int:
    return write_check.main(["192.0.2.1", "--restore", str(path), *extra], connect=_Connected(unit, []))


def test_restore_option_writes_a_backup_back(tmp_path, capsys):
    backup = tmp_path / "b.bin"
    backup.write_bytes(FIXTURE.read_bytes())
    unit = SnapshotUnit()
    unit.store(ControlKey(True, 7, "delay"), 7.0)
    unit.store(ControlKey(False, 3, "route", 7), not controls(unit.settings)[ControlKey(False, 3, "route", 7)])
    assert _restore_file(unit, backup) == 2 and unit.writes == []  # not without --amps-off
    capsys.readouterr()

    assert _restore_file(unit, backup, "--amps-off") == 0
    out = capsys.readouterr().out
    assert not changes(decode_settings(FIXTURE.read_bytes()), unit.settings) and len(unit.writes) == 2
    assert "| Output 8: delay | `7.0` |" in out and "byte-identical" in out
    assert backup.exists()


def test_restore_option_reports_a_unit_that_ignores_it(tmp_path, capsys):
    backup = tmp_path / "b.bin"
    backup.write_bytes(FIXTURE.read_bytes())
    unit = SnapshotUnit(hook=lambda u, key, value: True)
    unit.store(ControlKey(True, 7, "delay"), 7.0)
    assert _restore_file(unit, backup, "--amps-off") == 2
    assert "NOT restored" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, b"short"])
def test_restore_option_refuses_an_unusable_file_without_connecting(tmp_path, capsys, content):
    path = tmp_path / "b.bin"
    if content is not None:
        path.write_bytes(content)
    code = write_check.main(["192.0.2.1", "--amps-off", "--restore", str(path)],
                            connect=lambda address: pytest.fail("must not connect"))
    assert code == 2 and "not a usable snapshot" in capsys.readouterr().err


def test_main_locked_unit_exits_2(tmp_path, capsys):
    unit = FakeUnit(locked=True)
    code, _ = _main(unit, tmp_path)
    assert code == 2 and unit.writes == []
    assert "locked" in capsys.readouterr().err


def test_main_uses_the_chosen_channel(tmp_path, capsys):
    code, _ = _main(FakeUnit(), tmp_path, "--output", "7", "--input", "C", "--eq-band", "14")
    out = capsys.readouterr().out
    assert code == 0
    assert "| In C to Out 7 route |" in out and "| Out 7 EQ band 14 |" in out


@pytest.mark.parametrize("bad", [("--output", "9"), ("--output", "0"), ("--input", "E"), ("--eq-band", "16")])
def test_main_rejects_out_of_range_choices(tmp_path, bad):
    with pytest.raises(SystemExit) as raised:
        _main(FakeUnit(), tmp_path, *bad)
    assert raised.value.code == 2


def test_main_explains_a_missing_usb_extra(tmp_path, capsys):
    def connect(address: str):
        raise usb.USBSetupError("USB support needs the hidapi package")

    code = write_check.main(["usb", "--amps-off", "--backup", str(tmp_path / "b.bin")], connect=connect)
    err = capsys.readouterr().err
    assert code == 2
    assert "uv run --extra usb python -m hardware_test.write_check usb --amps-off" in err


def test_main_refuses_to_overwrite_an_existing_backup(tmp_path, capsys):
    backup = tmp_path / "b.bin"
    backup.write_bytes(b"the only copy of an earlier run's state")
    opened: list[str] = []
    code = write_check.main(["usb", "--amps-off", "--backup", str(backup)], connect=_Connected(FakeUnit(), opened))
    assert code == 2 and opened == []
    assert backup.read_bytes() == b"the only copy of an earlier run's state"
    assert str(backup) in capsys.readouterr().err


def test_a_backup_file_that_appears_after_the_first_look_is_not_overwritten(tmp_path, capsys):
    backup = tmp_path / "b.bin"
    unit = FakeUnit()

    def connect(address: str) -> _Connected:
        backup.write_bytes(b"someone else's")
        return _Connected(unit, [])

    code = write_check.main(["usb", "--amps-off", "--backup", str(backup)], connect=connect)
    assert code == 2 and unit.writes == []
    assert backup.read_bytes() == b"someone else's"


def test_the_default_backup_is_removed_only_once_the_unit_is_as_found(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    default = Path(write_check.DEFAULT_BACKUP)
    for unit, code in ((FakeUnit(), 0), (FakeUnit(hook=lambda u, key, value: key.block == "delay"), 1)):
        assert write_check.main(["usb", "--amps-off"], connect=_Connected(unit, [])) == code
        assert not default.exists()
    assert write_check.main(["usb", "--amps-off"], connect=_Connected(FakeUnit(hook=_ignores_every_undo), [])) == 2
    assert default.exists()
