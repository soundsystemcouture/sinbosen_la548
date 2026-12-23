"""Write-and-readback check for the settings a tuning session changes.

Unlike the rest of this directory it needs no audio loopback, so it can run
against any unit, over the network or USB: each step writes one control with a
changed value, reads the whole settings snapshot back, checks that exactly
that control changed and to the value sent, then undoes it. It plays and
measures nothing, so it says nothing about what a setting does to the audio.

Writes go through `restore.write_control`, the same path the app's Apply
uses, and the unit is put back with `restore.restore_settings` whatever
happens, retrying for `RESTORE_LIMIT_S` if it stops answering. Ctrl-C never
cuts an exchange short (`Interrupts`). `--restore FILE` puts a saved snapshot
back later. Limiters, dynamics, FIR and input-side processing are never
written by the check itself.
"""

from __future__ import annotations

import argparse
import enum
import os
import shlex
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from sinbosen_la548 import usb
from sinbosen_la548.client import Client
from sinbosen_la548.service import ControlKey, changes, controls, normalize_control, replace_control
from sinbosen_la548.settings import CrossoverSettings, DeviceSettings, EQBandSettings, decode_settings

from . import restore

OK = "ok"
NOT_RUN = "not run"
INPUTS = "ABCD"
DEFAULT_BACKUP = "hardware_test/captures/write-check-baseline.bin"
USB_HINT = "USB support needs the usb extra: uv run --extra usb python -m hardware_test.write_check usb --amps-off"
RESTORE_LIMIT_S = 60.0  # how long to keep trying to put the unit back
RETRY_PAUSE_S = 2.0
MAX_REFUSALS = 3  # attempts the unit answered without ending up as it was found
KEYPRESS_GAP_S = 1.0  # signals closer together than this are one key press


@dataclass(frozen=True)
class Step:
    name: str
    key: ControlKey
    value: object


@dataclass(frozen=True)
class StepResult:
    step: Step
    outcome: str
    detail: str = ""


class Final(enum.Enum):
    """What is known about the unit at the end."""

    AS_FOUND = "yes"
    CHANGED = "no"
    UNCONFIRMED = "could not confirm"


@dataclass(frozen=True)
class Restoration:
    final: Final
    detail: str = ""
    # The last snapshot that did get through was as found, and nothing was written after it.
    last_seen_as_found: bool = False


@dataclass(frozen=True)
class Report:
    results: tuple[StepResult, ...]
    restoration: Restoration

    @property
    def restored(self) -> bool:
        return self.restoration.final is Final.AS_FOUND

    @property
    def passed(self) -> bool:
        return self.restored and all(r.outcome == OK for r in self.results)


def _say(text: str) -> None:
    """Print to stderr. Usable in a signal handler, and never raises: a closed
    terminal must not end a restore."""
    with suppress(OSError):
        os.write(2, f"{text}\n".encode())


class Interrupts:
    """Ctrl-C, SIGTERM and a closed terminal, while the unit may be changed.

    Stopping on the spot would leave a write in place, so none of them raises.
    During the steps, one ends the run once the current step is undone. During
    the restore, the first only says what is going on and the second gives up.
    """

    def __init__(self) -> None:
        self.stop = False
        self.give_up = False
        self._restoring = False
        self._warned = False
        self._last = float("-inf")

    @contextmanager
    def installed(self) -> Iterator[None]:
        names = ("SIGINT", "SIGTERM", "SIGHUP")  # Windows has no SIGHUP
        previous = {number: signal.signal(number, self._received)
                    for number in (getattr(signal, name, None) for name in names) if number is not None}
        try:
            yield
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)

    def _received(self, *_: object) -> None:
        # `uv run` can pass on a Ctrl-C that the terminal also sent here directly.
        now = time.monotonic()
        if now - self._last >= KEYPRESS_GAP_S:
            self._last = now
            self.press()

    def press(self) -> None:
        self.stop = True
        if not self._restoring:
            _say("Stopping: undoing the current step, then checking the unit is back as it was found.")
        elif not self._warned:
            self._warned = True
            _say("Still putting the unit back. Press Ctrl-C again to give up and leave it as it is.")
        else:
            self.give_up = True
            _say("Giving up.")

    def begin_restore(self) -> None:
        self._restoring = True

    def pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self.give_up and time.monotonic() < end:
            time.sleep(0.05)


def _changes_only(settings: DeviceSettings, key: ControlKey, value: object) -> bool:
    try:
        after = replace_control(settings, key, normalize_control(key, value))
    except ValueError:
        return False
    return [c.key for c in changes(settings, after)] == [key]


def _nudged(settings: DeviceSettings, key: ControlKey, delta: float) -> float:
    """`current + delta`, or `current - delta` at the end of the range."""
    current = controls(settings)[key]
    assert isinstance(current, (int, float))
    return current + delta if _changes_only(settings, key, current + delta) else current - delta


def _other[T](current: T, first: T, second: T) -> T:
    return first if current != first else second


def candidates(settings: DeviceSettings, *, output: int = 7, route_input: int = 3,
               eq_band: int = 14) -> tuple[Step, ...]:
    """One changed value per kind of setting, each different from what the
    unit holds now. The gain steps go down where they can, but the output can
    still get louder: a step may unmute it or switch its high-pass off."""
    now = controls(settings)
    out = f"Out {output + 1}"

    def key(block: str, index: int = -1) -> ControlKey:
        return ControlKey(True, output, block, index)

    route = ControlKey(False, route_input, "route", output)
    hp, lp, eq = now[key("hp")], now[key("lp")], now[key("eq", eq_band)]
    assert isinstance(hp, CrossoverSettings) and isinstance(lp, CrossoverSettings) and isinstance(eq, EQBandSettings)
    return (
        Step(f"{out} mute", key("mute"), not now[key("mute")]),
        Step(f"{out} gain", key("gain"), _nudged(settings, key("gain"), -1.0)),
        Step(f"{out} polarity", key("polarity"), not now[key("polarity")]),
        Step(f"{out} delay", key("delay"), _nudged(settings, key("delay"), 1.0)),
        Step(f"In {INPUTS[route_input]} to {out} route", route, not now[route]),
        Step(f"{out} high-pass frequency", key("hp"), replace(hp, freq_hz=_other(hp.freq_hz, 120, 150))),
        Step(f"{out} high-pass type", key("hp"), replace(hp, filter_type=(hp.filter_type + 1) % 3)),
        Step(f"{out} high-pass slope", key("hp"),
             replace(hp, slope_db_per_oct=_other(hp.slope_db_per_oct, 24, 12))),
        Step(f"{out} high-pass enable", key("hp"), replace(hp, enabled=not hp.enabled)),
        Step(f"{out} low-pass frequency", key("lp"), replace(lp, freq_hz=_other(lp.freq_hz, 8000, 6000))),
        Step(f"{out} low-pass enable", key("lp"), replace(lp, enabled=not lp.enabled)),
        Step(f"{out} EQ band {eq_band + 1}", key("eq", eq_band), replace(
            eq, freq_hz=_other(eq.freq_hz, 1000, 1250), gain_db=_other(eq.gain_db, -3.0, -4.0),
            q=_other(eq.q, 2.0, 3.0), enabled=not eq.enabled)),
    )


def _byte_diff(a: bytes, b: bytes) -> str:
    offsets = [i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y]
    count = len(offsets) + abs(len(a) - len(b))
    first = offsets[0] if offsets else min(len(a), len(b))
    return f"{count} byte{'' if count == 1 else 's'} of the snapshot differ, first at offset {first}"


def _attempt(client: Client, baseline: DeviceSettings, raw_before: bytes, step: Step) -> StepResult:
    try:
        expected = normalize_control(step.key, step.value)
        restore.write_control(client, step.key, step.value)
        after = client.read_settings()
        diff = changes(baseline, after)
        if not diff:
            return StepResult(step, "no change", "acknowledged, but the readback is unchanged")
        others = [c.key.label for c in diff if c.key != step.key]
        if others:
            return StepResult(step, "other controls changed", ", ".join(others))
        if changes(replace_control(baseline, step.key, expected), after):
            return StepResult(step, "wrong value", f"wrote {expected!r}, read back {controls(after)[step.key]!r}")
        restore.write_control(client, step.key, controls(baseline)[step.key])
        # Compared as raw bytes, not decoded controls: a write that disturbed
        # bytes no control decodes cannot be put back by any write we have.
        raw = client.read_group()
        if raw != raw_before:
            return StepResult(step, "error", f"could not be undone: {_byte_diff(raw_before, raw)}")
    except Exception as exc:  # a dropped link or a refused write is a result, not a crash
        return StepResult(step, "error", str(exc) or type(exc).__name__)
    return StepResult(step, OK)


def _put_back(live: Callable[[], Client], baseline: DeviceSettings, raw_before: bytes, interrupts: Interrupts,
              *, seen_as_found: bool) -> Restoration:
    """Make the unit's snapshot `raw_before` again and confirm it, retrying while it doesn't answer."""
    interrupts.begin_restore()
    deadline = time.monotonic() + RESTORE_LIMIT_S
    refusals = 0
    told = False
    while True:
        try:
            client = live()
            if client.read_group() == raw_before:
                return Restoration(Final.AS_FOUND)
            seen_as_found = False
            restore.restore_settings(client, baseline)
            raw = client.read_group()
            if raw == raw_before:
                return Restoration(Final.AS_FOUND)
            found = Restoration(Final.CHANGED, f"every setting is back, but {_byte_diff(raw_before, raw)}")
            refusals += 1
        except restore.RestoreIncomplete as exc:
            found = Restoration(Final.CHANGED, str(exc))
            refusals += 1
        except OSError as exc:  # no answer, or the USB unit is unplugged: keep trying
            found = Restoration(Final.UNCONFIRMED, str(exc) or type(exc).__name__, seen_as_found)
        except Exception as exc:  # e.g. a reply that doesn't decode, or a value the client refuses to write
            found = Restoration(Final.UNCONFIRMED, str(exc) or type(exc).__name__, seen_as_found)
            refusals += 1
        if refusals >= MAX_REFUSALS or interrupts.give_up or time.monotonic() >= deadline:
            return found
        if not told:
            told = True
            _say(f"The unit is not confirmed back as it was found yet ({found.detail}). Retrying for up to "
                 f"{RESTORE_LIMIT_S:.0f} s; leave it connected and powered.")
        interrupts.pause(RETRY_PAUSE_S)


def _refuse_if_locked(client: Client) -> None:
    if client.read_lock_state().locked:
        raise RuntimeError("the unit is locked; unlock it on the front panel and run again")


def run(client: Client, steps: Sequence[Step] | None = None, *, output: int = 7, route_input: int = 3,
        eq_band: int = 14, on_baseline: Callable[[bytes], None] | None = None,
        live: Callable[[], Client] | None = None, interrupts: Interrupts | None = None) -> Report:
    """Run the steps and put the unit back. `live` returns the client to
    restore through, reopening the link if it was lost. Raises only before
    the first write."""
    interrupts = interrupts or Interrupts()
    _refuse_if_locked(client)
    raw_before = client.read_group()
    if client.read_group() != raw_before:
        raise RuntimeError("the unit's snapshot is not stable: two reads with no write between them differ, "
                           "so a write could not be told from the unit changing on its own")
    baseline = client.read_settings()
    if steps is None:
        steps = candidates(baseline, output=output, route_input=route_input, eq_band=eq_band)
    if on_baseline is not None:
        on_baseline(raw_before)

    results: list[StepResult] = []
    for step in steps:
        # After a failure the unit's write behaviour is unknown: send nothing more.
        if interrupts.stop or any(r.outcome != OK for r in results):
            results.append(StepResult(step, NOT_RUN))
        else:
            results.append(_attempt(client, baseline, raw_before, step))
    # An ok step ends with the snapshot read back as it was found.
    seen_as_found = all(r.outcome in (OK, NOT_RUN) for r in results)
    return Report(tuple(results), _put_back(live or (lambda: client), baseline, raw_before, interrupts,
                                            seen_as_found=seen_as_found))


def _shown(value: object) -> str:
    raw = getattr(value, "raw", None)
    text = repr(value if raw is None else replace(value, raw=b""))  # type: ignore[type-var]
    return text.replace(", raw=b''", "").replace("|", "\\|")


def markdown(report: Report) -> str:
    lines = ["| Control | Wrote | Result | Detail |", "|---|---|---|---|"]
    for result in report.results:
        detail = result.detail.replace("|", "\\|")
        lines.append(f"| {result.step.name} | `{_shown(result.step.value)}` | {result.outcome} | {detail} |")
    return "\n".join([*lines, "", f"Unit back exactly as it was found: {report.restoration.final.value}."])


class _Session:
    """The connection to one unit. A USB link dies with its cable, so it is
    reopened by serial number; a network one recovers by itself."""

    def __init__(self, connect: Callable[[str], AbstractContextManager[Client]], address: str) -> None:
        self._connect = connect
        self.address = usb.resolve_address(address)
        self._usb = usb.parse_address(self.address)[0]
        self._stack = ExitStack()
        self.client = self._stack.enter_context(connect(self.address))

    def live(self) -> Client:
        if self._usb and not self.client.link_up:
            self.client.close()
            self.client = self._stack.enter_context(self._connect(self.address))
        return self.client

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hardware_test.write_check",
        description="Write each setting a tuning session changes with a changed value, read it back and undo it. "
                    "Plays no audio. Turn the amplifiers off first: one output is briefly unmuted, re-routed "
                    "and re-filtered.")
    parser.add_argument("address", nargs="?", default="usb",
                        help="`usb`, `usb:<serial>` or an IP address (default: usb)")
    parser.add_argument("--amps-off", action="store_true",
                        help="confirm the amplifiers are off or the unit's outputs are unplugged (required)")
    parser.add_argument("--output", type=int, choices=range(1, 9), default=8, metavar="1-8",
                        help="output to write to (default: 8)")
    parser.add_argument("--input", choices=tuple(INPUTS), default="D",
                        help="input whose route to that output is toggled (default: D)")
    parser.add_argument("--eq-band", type=int, choices=range(1, 16), default=15, metavar="1-15",
                        help="EQ band on that output to write to (default: 15)")
    parser.add_argument("--backup", type=Path,
                        help="where to save the unit's snapshot before the first write, and keep it (default: "
                             f"{DEFAULT_BACKUP}, removed once the unit is confirmed back as it was found)")
    parser.add_argument("--restore", type=Path, metavar="FILE",
                        help="run no check; write the settings in FILE (a backup of an earlier run) to the unit")
    return parser


def _save_new(path: Path, raw: bytes) -> None:
    """Write `raw` to a file that must not exist yet."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise


def _explain(restoration: Restoration, address: str, snapshot: Path) -> int:
    """Say on stderr that the unit may differ from `snapshot` and how to put it back; the exit code."""
    if restoration.final is Final.CHANGED:
        code = 2
        print(f"The unit was NOT restored: {restoration.detail}.", file=sys.stderr)
    else:
        code = 3
        print(f"Could not confirm that the unit is back as it was: {restoration.detail}.", file=sys.stderr)
        print("The last snapshot that got through was as it should be, and nothing was written after it."
              if restoration.last_seen_as_found else "A change may still be in place.", file=sys.stderr)
    extra = "--extra usb " if usb.parse_address(address)[0] else ""
    print(f"The snapshot to go back to is {snapshot}. With the amplifiers off, write it back with:\n"
          f"  uv run {extra}python -m hardware_test.write_check {shlex.quote(address)} --amps-off "
          f"--restore {shlex.quote(str(snapshot))}", file=sys.stderr)
    return code


def _failed_to_start(what: str, error: Exception) -> int:
    print(f"{what} did not run: {error}", file=sys.stderr)
    if "hidapi" in str(error):
        print(USB_HINT, file=sys.stderr)
    return 2


def _main_restore(args: argparse.Namespace, connect: Callable[[str], AbstractContextManager[Client]],
                  interrupts: Interrupts) -> int:
    try:
        raw = args.restore.read_bytes()
        wanted = decode_settings(raw)
    except (OSError, ValueError) as exc:
        print(f"Nothing was written. {args.restore} is not a usable snapshot: {exc}", file=sys.stderr)
        return 2
    address, restoration = args.address, None
    try:
        with _Session(connect, args.address) as session:
            address = session.address
            _refuse_if_locked(session.client)
            print("| Control | Now | Writing back |\n|---|---|---|")
            for change in changes(session.client.read_settings(), wanted):
                print(f"| {change.key.label} | `{_shown(change.before)}` | `{_shown(change.after)}` |")
            restoration = _put_back(session.live, wanted, raw, interrupts, seen_as_found=False)
    except Exception as exc:
        if restoration is None:
            return _failed_to_start("The restore", exc)
    if restoration.final is not Final.AS_FOUND:
        return _explain(restoration, address, args.restore)
    print(f"\nThe unit's snapshot is now byte-identical to {args.restore}.")
    return 0


def _main_check(args: argparse.Namespace, connect: Callable[[str], AbstractContextManager[Client]],
                interrupts: Interrupts) -> int:
    backup = args.backup or Path(DEFAULT_BACKUP)
    if backup.exists():
        print(f"Nothing was written. {backup} already exists and may be the only record of how the unit "
              "was before an earlier run. Write it back with --restore, move it away, or name another file "
              "with --backup.", file=sys.stderr)
        return 2
    address, report = args.address, None
    try:
        with _Session(connect, args.address) as session:
            address = session.address
            report = run(session.client, output=args.output - 1, route_input=INPUTS.index(args.input),
                         eq_band=args.eq_band - 1, on_baseline=lambda raw: _save_new(backup, raw),
                         live=session.live, interrupts=interrupts)
    except Exception as exc:
        if report is None:
            return _failed_to_start("The write check", exc)

    print(markdown(report))
    for result in report.results:
        if result.outcome not in (OK, NOT_RUN):
            print(f"FAILED: {result.step.name}: {result.outcome}. {result.detail}".rstrip(), file=sys.stderr)
    if not report.restored:
        return _explain(report.restoration, address, backup)
    if args.backup is None:
        backup.unlink(missing_ok=True)  # the unit itself is the record again
    return 0 if report.passed else 1


def main(argv: Sequence[str] | None = None, *,
         connect: Callable[[str], AbstractContextManager[Client]] = Client) -> int:
    """Exit 0: every step ok and the unit confirmed as found (or `--restore`
    done). 1: a step failed or the run was stopped, and the unit is confirmed
    as found. 2: nothing was run, or the unit is not as found. 3: the unit
    stopped answering, so how it was left is not known."""
    args = _parser().parse_args(argv)
    if not args.amps_off:
        print("Nothing was written. Turn the amplifiers off (or unplug the unit's outputs), then run again "
              "with --amps-off: this briefly unmutes, re-routes and re-filters outputs.", file=sys.stderr)
        return 2
    interrupts = Interrupts()
    with interrupts.installed():
        return (_main_restore if args.restore else _main_check)(args, connect, interrupts)


if __name__ == "__main__":
    raise SystemExit(main())
