"""Put a unit back to a settings snapshot read from it earlier, byte for byte.

The normal write path can't do this for every block. A disabled factory
compressor or limiter reads back values outside the ranges the encoders
enforce (threshold +340 dB, ratio 0), and a factory limiter keeps 0x0080 in
its unused ratio slot, which a normal write sends as 0. So `restore_snapshot`
compares and re-sends each control's stored bytes instead of its decoded
value. The bytes always come from a snapshot that decodes, and headers are
still built in the one sanctioned place, `Client._write_param`.

FIR coefficient blocks and program slots are not part of a snapshot; see
`service.restore_fir_coefficients` for the former.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from . import codecs
from .blobdiff import diff_blobs
from .client import Client
from .registry import (
    DELAY_IN,
    DELAY_OUT,
    FIR_IN,
    FIR_OUT,
    FREQ_SHIFTER_IN,
    INPUT_SOURCE_IN,
    MIX_ROUTE,
    MUTE_IN,
    MUTE_OUT,
    PHASE_IN,
    PHASE_OUT,
    VOLUME_IN,
    VOLUME_OUT,
    ChannelType,
    ParamSpec,
    compressor_struct_spec,
    dyneq_struct_spec,
    eq_band_struct_spec,
    expander_struct_spec,
    limiter_struct_spec,
    xover_struct_spec,
)
from .service import ControlKey, controls
from .settings import DeviceSettings, decode_settings

_RAW: codecs.Codec[bytes] = codecs.Codec(encode=bytes, decode=bytes)

# Where a channel's base block holds each control that has no block of its own.
_BASE_FIELDS = {"mute": slice(0, 1), "polarity": slice(1, 2), "gain": slice(4, 6), "delay": slice(6, 8)}


class RestoreIncomplete(RuntimeError):
    """Every write was acknowledged, but the unit's snapshot still differs.

    `controls` are the ones that differ. It is empty when only bytes that no
    control covers do, such as a channel name. `readback` is what the unit
    holds now.
    """

    def __init__(self, message: str, *, controls: tuple[ControlKey, ...], readback: bytes) -> None:
        super().__init__(message)
        self.controls = controls
        self.readback = readback


def restore_snapshot(client: Client, snapshot: DeviceSettings | bytes) -> tuple[ControlKey, ...]:
    """Make the unit hold `snapshot` again, and confirm it with a fresh readback.

    `snapshot` is what `read_settings()` or `read_group()` returned earlier
    for the same unit; nothing identifies the unit, so that is up to the
    caller. Only controls whose stored bytes differ are written, with exactly
    the bytes in the snapshot. Mutes go first and unmutes last, but an output
    that is on both now and in the snapshot stays on while its other settings
    change. Returns the controls written; an empty tuple means nothing differed.

    Before anything is written, raises ValueError for a snapshot that doesn't
    decode, was edited after it was read, or holds a gain above the allowed
    range, and PermissionError if the unit is locked. Raises RestoreIncomplete
    if the final readback isn't byte-identical to the snapshot. A lost link
    raises as for any other request and can leave the restore half done;
    calling this again writes whatever still differs.
    """
    wanted = _as_read(snapshot)
    target = _stored_bytes(wanted)
    current = client.read_settings(profile=wanted.profile)
    if current.raw == wanted.raw:
        return ()
    pending = _differing(current, target)
    for key in pending:
        if key.block == "gain":
            # The one control the decoder accepts at any value: refuse here, not halfway through.
            codecs.volume_u16.encode(codecs.volume_u16.decode(target[key]))
    if pending and client.read_lock_state().locked:
        raise PermissionError("device is locked; writes are disabled")
    for key in sorted(pending, key=lambda key: _write_order(key, target[key])):
        _write_stored(client, key, target[key])

    readback = client.read_settings(profile=wanted.profile) if pending else current
    if readback.raw != wanted.raw:
        remaining = _differing(readback, target)
        raise RestoreIncomplete(_what_differs(remaining, wanted.raw, readback.raw),
                                controls=remaining, readback=readback.raw)
    return pending


def byte_difference(wanted: bytes, found: bytes) -> str:
    offsets = [d.offset for d in diff_blobs(wanted, found)]
    count = len(offsets) + abs(len(wanted) - len(found))
    first = offsets[0] if offsets else min(len(wanted), len(found))
    return f"{count} byte{'' if count == 1 else 's'} of the snapshot differ, first at offset {first}"


def _as_read(snapshot: DeviceSettings | bytes) -> DeviceSettings:
    if not isinstance(snapshot, DeviceSettings):
        return decode_settings(snapshot)
    # Editing a DeviceSettings leaves its raw bytes as they were, so the two would disagree on what to restore.
    as_read = decode_settings(snapshot.raw, profile=snapshot.profile)
    if as_read != snapshot:
        raise ValueError("these settings were edited after they were read; only a snapshot as read can be restored")
    return as_read


def _stored_bytes(settings: DeviceSettings) -> dict[ControlKey, bytes]:
    """Each control's bytes as the unit stores them, in the form a write sends."""
    result: dict[ControlKey, bytes] = {}
    for key, value in controls(settings).items():
        if key.block == "route":
            # Stored as (output, input, value) but written as (input, output, value).
            connected = settings.mix_matrix[key.channel][key.index]
            result[key] = MIX_ROUTE.codec.encode((key.channel, key.index, connected))
        elif key.block in _BASE_FIELDS:
            channel = (settings.outputs if key.output else settings.inputs)[key.channel]
            result[key] = channel.base.raw[_BASE_FIELDS[key.block]]
        else:
            result[key] = value.raw  # type: ignore[attr-defined]
    return result


def _differing(settings: DeviceSettings, target: dict[ControlKey, bytes]) -> tuple[ControlKey, ...]:
    stored = _stored_bytes(settings)
    return tuple(key for key, raw in target.items() if stored[key] != raw)


def _write_order(key: ControlKey, raw: bytes) -> int:
    if key.block != "mute":
        return 1
    return 0 if codecs.mute_u8.decode(raw) else 2


def _what_differs(remaining: tuple[ControlKey, ...], wanted: bytes, found: bytes) -> str:
    if remaining:
        return (f"{len(remaining)} control{'' if len(remaining) == 1 else 's'} did not come back: "
                + ", ".join(key.label for key in remaining))
    return f"every setting is back, but {byte_difference(wanted, found)}"


def _write_stored(client: Client, key: ControlKey, raw: bytes) -> None:
    spec = _spec_for(key)
    client._write_param(replace(spec, codec=_RAW), 0 if spec is MIX_ROUTE else key.channel, raw)


def _spec_for(key: ControlKey) -> ParamSpec[Any]:
    """The registry spec that writes `key`'s block."""
    direction = ChannelType.OUT if key.output else ChannelType.IN
    fixed: dict[str, tuple[ParamSpec[Any], ParamSpec[Any]]] = {
        "mute": (MUTE_IN, MUTE_OUT), "polarity": (PHASE_IN, PHASE_OUT), "gain": (VOLUME_IN, VOLUME_OUT),
        "delay": (DELAY_IN, DELAY_OUT), "fir": (FIR_IN, FIR_OUT),
    }
    if key.block in fixed:
        return fixed[key.block][key.output]
    if key.block == "route":
        return MIX_ROUTE
    if key.block == "eq":
        return eq_band_struct_spec(direction, key.index)
    if key.block == "dyneq":
        return dyneq_struct_spec(key.index)
    if key.block in ("hp", "lp"):
        return xover_struct_spec("hp" if key.block == "hp" else "lp")
    if key.block == "compressor":
        return compressor_struct_spec(direction)
    if key.block == "limiter":
        return limiter_struct_spec()
    if key.block == "expander":
        return expander_struct_spec()
    if key.block == "input_source":
        return INPUT_SOURCE_IN
    if key.block == "frequency_shifter":
        return FREQ_SHIFTER_IN
    raise ValueError(f"no registry spec for {key.label}")
