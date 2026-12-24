"""Section Qs, single-precision coefficients and whole-sample delays, against recorded LA548 sweeps."""

import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from sinbosen_la548.response import (  # noqa: E402
    compose_responses,
    crossover_response,
    eq_response,
    played_delay_ms,
)
from sinbosen_la548.settings import CrossoverSettings, EQBandSettings  # noqa: E402

MEASUREMENTS = json.loads((Path(__file__).parent / "fixtures" / "loop_sweep_measurements.json").read_text())

DB_TOLERANCE, PHASE_TOLERANCE = 0.015, 0.15
# The sweep starts at 15 Hz, so the lowest corners carry the method's own error near 20 Hz.
# Bessel low-pass still uses the ideal Bessel, which the device does not quite follow.
LOOSER = {
    "hp-lr2-26": (0.015, 0.45),
    "hp-lr2-43": (0.025, 0.15),
    "hp-lr6-26": (0.015, 0.45),
    "lp-bessel24-1000": (0.06, 0.65),
}


def _model(case, frequencies):
    parts = [crossover_response(CrossoverSettings(*case[edge], True, b""), edge, frequencies)
             for edge in ("hp", "lp") if case[edge]]
    if case["eq"]:
        parts.append(eq_response(EQBandSettings(*case["eq"], True, b""), frequencies))
    return compose_responses(*parts)


@pytest.mark.parametrize("case", MEASUREMENTS["cases"], ids=lambda case: case["id"])
def test_response_matches_recorded_sweep(case):
    points = np.asarray(case["points"], dtype=float)
    response = _model(case, points[:, 0])
    db_tolerance, phase_tolerance = LOOSER.get(case["id"], (DB_TOLERANCE, PHASE_TOLERANCE))
    assert response.complete
    assert np.max(np.abs(response.magnitude_db - points[:, 1])) < db_tolerance
    phase_error = (response.phase_deg - points[:, 2] + 180) % 360 - 180
    assert np.max(np.abs(phase_error)) < phase_tolerance


@pytest.mark.parametrize("setting,measured", MEASUREMENTS["delays_ms"])
def test_delay_plays_as_whole_samples(setting, measured):
    # The unit and the recorder run on different clocks, 17 ppm apart in these captures.
    assert played_delay_ms(setting) == pytest.approx(measured, rel=25e-6, abs=1e-4)
