# Measured LA548 filter models

The notch and Bessel high-pass previews use models checked against recorded
audio rather than textbook approximations. Bessel high-pass uses an empirical
section table, not a claim that the firmware implements the ideal Bessel
polynomial. A separate shelf measurement set established its slope selection,
frequency convention, and non-minimum-phase behavior.

Twelve input-B band-0 measurements independently confirmed the same models
for types 0–5 at selected slope 0/1 settings, including the
-5.9/-6 dB notch transition. Across 59 tones from 50–15000 Hz, maximum error
was 0.00981 dB / 0.07023 degrees. These captures are retained in
`tests/fixtures/input_eq_measurements.json` and exercised by the measured
response regression test. The full settings snapshot was restored exactly
afterwards; this confirms selected input/output parity, not all bands or ranges.

## Coefficients are single precision

The unit runs each filter as first- and second-order sections whose
coefficients are IEEE single-precision floats, normalized to `a0 = 1`. The
model computes every section in double precision, normalizes it, then rounds
all its coefficients to `float32` before evaluating the response.

This matters at low frequencies, where a section's poles sit close to `z = 1`
and one rounding step of `a1` moves the filter visibly. Without the rounding
the model is off by up to 0.12 dB / 2.3 degrees below about 70 Hz: at 26 Hz
for a Linkwitz–Riley high-pass, at 25 Hz for a second-order allpass. For eight
such curves the rounded coefficients fit the recordings as closely as any of
their neighbors within two rounding steps. Unrounded ones have 6 to 50 times
the error. No fixed-point format with 20 to 30 fractional bits fits the four
Linkwitz–Riley 24 sweeps at 26, 43 and 70 Hz.

First-order sections (the first-order shelves and allpass, Butterworth 6 and 18,
odd Bessel and Linkwitz–Riley) are rounded the same way, but that is an
assumption. It changes them by less than 0.0001 dB, too little to measure.

## Butterworth and even-order Linkwitz–Riley: rounded section Qs

On paper, an even-order Linkwitz–Riley filter is a Butterworth of half the
order applied twice. The unit's section Qs are not quite the textbook values.
Butterworth's are rounded to two decimals:

| Mode | Textbook Q | Unit's Q | At the corner |
| --- | --- | --- | --- |
| Butterworth 12 | 0.7071 | **0.71** | -2.975 dB, not -3.010 |
| Butterworth 24 | 1.3066, 0.5412 | **1.31, 0.54** | -3.007 dB |
| Butterworth 30 | first order, 0.6180, 1.6180 | first order, **0.62, 1.62** | -2.972 dB |
| Butterworth 36 | 0.5176, 0.7071, 1.9319 | **0.52, 0.71, 1.93** | -2.944 dB |
| Butterworth 42 | first order, 0.5550, 0.8019, 2.2470 | first order, **0.55, 0.80, 2.25** | -3.098 dB |
| Butterworth 48 | 0.5098, 0.6013, 0.8999, 2.5629 | **0.51, 0.60, 0.90, 2.56** | -3.036 dB |
| Linkwitz–Riley 24 | 0.7071, twice | **0.71**, twice | -5.950 dB, not -6.021 |
| Linkwitz–Riley 48 | 1.3066, 0.5412, twice | **1.34, 0.54**, twice | -5.620 dB, not -6.021 |
| Linkwitz–Riley 36 | first order and 1.0, twice | **0.5**, and 1.0 twice | -6.021 dB |
| Linkwitz–Riley 12 | first order, twice | **0.5** | -6.021 dB |

Linkwitz–Riley 48 has its own first Q, 1.34. It is not Butterworth 24 squared.

Linkwitz–Riley 12 and 36 have no first-order sections: the two that a textbook
design would have run as one second-order section of Q 0.5. The two are the same
filter on paper, but not in single precision. With two first-order sections the
model was off by up to 0.022 dB / 0.38 degrees near 20 Hz for high-passes at 26
and 43 Hz. With one Q 0.5 section, and nothing fitted, the same sweeps match
within 0.006 dB / 0.03 degrees.

Another consequence of the Qs: the two sides of a Linkwitz–Riley 24 crossover sum to
+0.071 dB at the crossover frequency instead of exactly flat, and those of a
Linkwitz–Riley 48 to +0.401 dB.

Each Q was fitted separately to every Linkwitz–Riley sweep with a corner at
1 kHz or above, high-pass and low-pass, and to Butterworth low-passes at 1 kHz.
Every fit came out within 0.0005 of the value above. Butterworth high-passes at
100 Hz and Linkwitz–Riley corners down to 26 Hz fit the same values. Earlier
recordings of Butterworth 12 and 24 and Linkwitz–Riley 24 at 1 kHz, from
another main board and another audio interface, agree.

Butterworth 18 is a first-order section and one of Q 1.0, as in the textbook.
Butterworth 30 to 48 were checked as low-passes at 1 kHz and high-passes at
100 Hz, with nothing fitted. **Butterworth 6 has not been measured**; the model
uses the textbook first-order section.

`tests/fixtures/loop_sweep_measurements.json` retains 125 sweeps: high-passes
from 26 Hz to 5 kHz, low-passes from 70 Hz to 10 kHz, second-order allpasses
down to 25 Hz, bells, shelves and notches. Between 20 Hz and 20 kHz, wherever
the filter passes more than -20 dB, the model matches every one within
0.011 dB / 0.05 degrees.

## Delay: whole samples

A delay is stored in 0.01 ms steps below 50 ms, but plays as the nearest whole
sample at 96 kHz, 1/96 ms apart:

| Set | Measured | Samples |
| --- | --- | --- |
| 0.01 ms | 0.0104 ms | 1 |
| 0.37 ms | 0.3750 ms | 36 |
| 20 ms | 20.0003 ms | 1920 |
| 49.99 ms | 49.9904 ms | 4799 (49.9896 ms) |

The remaining error is a clock difference of about 17 parts per million between
the unit and the recorder. `response.played_delay_ms` gives the delay that
plays. No setting falls halfway between two samples, so how the unit would
round one is unknown and does not matter. These were output delays; input
delays are assumed to round the same way.

## Notch: a bandwidth switch at -6 dB

Let `g` be the configured gain in dB, `Q` the decoded wire Q, and
`L = 10**(g/20)` the linear center amplitude. In the standard RBJ peaking
topology, use:

| Gain | Effective RBJ Q |
| --- | --- |
| `g >= 0` | Unity response; Q is irrelevant |
| `-6 < g < 0` | `Q * sqrt(L)` (same coefficients as LA548 peaking EQ) |
| `g <= -6` | `Q * sqrt(1/L - 2*L)` |

For deep cuts, the normalized analog form is
`H(s) = (s² + D*L*s + 1) / (s² + D*s + 1)`, where
`D = 1 / (Q * sqrt(1 - 2*L²))`. This defines the bandwidth at half power
(approximately -3 dB). Digital prewarping places the center at the requested
frequency. The shallow-cut branch uses `D = 1/(Q*L)` instead.

The change at -6 dB is discontinuous on the actual device. At fc=1 kHz,
requested Q=1, the measured response at 500 Hz changes from -2.764 dB for
a -5.9 dB cut to -1.897 dB for a -6 dB cut. Smoothing that transition or
extrapolating a linear Q fit produces an incorrect preview. Positive-gain
unity behavior is established by the device captures.

The tracked fixture includes 22 notch responses spanning -0.1 to -20 dB,
requested Q 0.5/1/2/4, and centers at 500/1000/2000/4000 Hz. These are
selected combinations, not a full Cartesian sweep. All 59 measured
frequencies (50–15000 Hz) are retained per response. Maximum error is
0.017 dB / 0.190 degrees. Two initial shallow-cut recordings had transient
noise and were repeated; the fixture uses the repeat recordings for those
settings.

Slope 0/1 have the same measured notch behavior; other slope values remain
explicitly unresolved in the preview. Wire serialization has not changed.

## Bessel high-pass: calibrated sections

An ideal `scipy.signal.bessel(..., norm="mag")` high-pass matches the device's
cutoff attenuation but has the wrong transition shape and phase. Shifting
that prototype's cutoff cannot correct both at once.

The implemented model cascades first- and second-order high-pass sections.
Each second-order section uses `H(s) = s²/(s² + w0/Q*s + w0²)`.
Even orders share a section frequency but have distinct section Q values;
odd orders additionally use a first-order section at a different frequency.
For each section, multiply the configured frequency by its table scale
**before** digital prewarping. Scaling an already-prewarped frequency
introduces avoidable errors at higher cutoffs.

The table in `response.py` was fitted solely to the 1 kHz captures for
6–48 dB/oct. It minimizes real and imaginary complex-log transfer errors,
using normalized frequencies between 0.5 and 8. The first-order case uses
the standard analytic coefficients without fitting. Independent cutoffs
were reserved for validation; they did not adjust the table.

| Slopes | Independent validation cutoffs |
| --- | --- |
| 12 dB/oct | 200, 500, 2000, 5000, 6000 Hz |
| 24 dB/oct | 200, 5000, 6000 Hz |
| 18, 30, 36, 42, 48 dB/oct | 3000 Hz |

The fixture retains 23 high-pass responses, including calibration and
validation recordings. Error is checked between `fc/2` and
`min(8*fc, 15000 Hz)`: maximum 0.018 dB / 0.147 degrees. Deep-stopband bins
are excluded because their noise-dominated phase cannot validate filter
coefficients. These bounds do not certify other sample rates, every cutoff,
or different hardware/firmware. The model uses 96 kHz.

## Bessel low-pass: rounded, and two ways of scaling

Each section is `1 / (1 + a*s + b*s²)`, where `s = 1` at the cutoff times the
slope's scale. The poles are those of a Bessel filter that is about -3 dB at the
cutoff, with rounded constants:

| Slope | Scale | `a, b` of each section |
| --- | --- | --- |
| 6 dB/oct | 1 | 1, 0 |
| 12 dB/oct | 1/1.3616541287 | 1, 0.3333333333 |
| 18 dB/oct | 1/1.75567236868 | 0.5693712514, 0.154812441; 0.430628846, 0 |
| 24 dB/oct | 1/2.1139176749 | 0.369, 0.087858766; 0.6278294896, 0.109408 |
| 30 dB/oct | 1 | 0.6656, 0; 1.1402, 0.4128; 0.6216, 0.3245 |
| 36 dB/oct | 1 | 1.2217, 0.3887; 0.9686, 0.3505; 0.5131, 0.2756 |
| 42 dB/oct | 1 | 0.5937, 0; 1.0944, 0.3395; 0.8304, 0.3011; 0.4332, 0.2381 |
| 48 dB/oct | 1/3.17961723751 | 0.117235677, 0.02064747; 0.226516664, 0.0259273886; 0.3067559, 0.0294683265; 0.3494916166, 0.031272257 |

Two things set it apart from a textbook digital Bessel:

- **The scale applies before prewarping.** Multiply the cutoff by the scale, then
  prewarp: `k = tan(pi * fc * scale / fs)`. A textbook design prewarps `fc` and
  scales the result. The two agree at 1 kHz, but at 8 kHz the textbook one is off
  by 0.16, 0.37, 0.58 and 0.97 dB for 12, 18, 24 and 48 dB/oct. The slopes with
  no scale have no such difference.
- **24 dB/oct uses 0.369** where the exact figure is 0.3708. That alone moves it
  by 0.05 dB / 0.55 degrees at any cutoff, and puts the cutoff at -2.96 dB.

Nothing was fitted to the recordings. Every slope at 1 kHz, 12 to 48 dB/oct at
8 kHz, and 24 and 48 dB/oct at 100 Hz match within 0.011 dB / 0.05 degrees.
The high-pass is not this table mirrored.

## Odd-order Linkwitz–Riley: firmware-specific sections

The LA548 implements all eight slope selections for family 1. Conventional
Linkwitz–Riley crossovers are even order, but live HP/LP sweeps show that the
four odd selections (6, 18, 30, and 42 dB/oct) are active and are
approximately -6 dB at the configured crossover.

The model uses the following constants, checked against simultaneous-reference
audio measurements. The 6 dB mode is a first-order filter whose prewarped pole
is scaled by 1.732 for HP and by its reciprocal for LP, so both sides are -6 dB
at the crossover at any cutoff. Scaling before prewarping would give the same
filter at 1 kHz, the only cutoff measured, but differ by up to 0.4 dB at 8 kHz
and 2.1 dB at 16 kHz: **the 6 dB mode above 1 kHz has not been confirmed**.
Higher odd orders add an unshifted
first-order section and these second-order damping constants, where
`Q = 1/(2*damping)`:

| Display slope | Damping constants |
| --- | --- |
| 18 dB/oct | 0.70422535211 |
| 30 dB/oct | 0.62, 0.62 |
| 42 dB/oct | 0.453134315, 0.92592592593, 0.453134315 |

`tests/fixtures/odd_lr_measurements.json` retains measured HP and LP points
for every odd slope. Across retained bins above -38 dB, the implementation
matches within 0.2 dB and 1.5 degrees. This evidence is specific to the
96 kHz LA548 firmware; the section shapes should not be generalized from
the Linkwitz–Riley name alone.

## Shelves: order and phase

Output-channel measurements confirm `slope=0` selects a first-order shelf
and `slope=1` a second-order shelf. The stored Q does not affect the shelf
shape (tested at requested Q 0.5/1/2), so a Q-dependent second-order RBJ
shelf mispredicts both orders. For peaking EQ and AllPass1, slope 1 instead
gives the same response as slope 0; the preview models both settings.

Let `G = 10**(abs(gain_db)/20)` and define the normalized digital frequency
variable `s = j*tan(pi*f/fs)/tan(pi*fc/fs)`. For nonzero gain, the measured
first-order transfers are:

| Shelf | Boost | Cut |
| --- | --- | --- |
| Low | `(G-s)/(1+s)` | `(1-s)/(G+s)` |
| High | `(1-G*s)/(1+s)` | `(1-s)/(1+G*s)` |

The zeros are in the right half plane: these are non-minimum-phase shelves.
The code preserves the measured phase rather than substituting a familiar
minimum-phase shelf with similar magnitude. For both signs of gain, phase
approaches -180 degrees at high frequencies. At exactly zero gain, the
device bypasses the filter instead of taking the nonzero-gain limit.
At fc=1 kHz, a ±0.1 dB low shelf measured -89.68 degrees at fc, whereas
the zero-gain setting measured approximately zero degrees.

For second-order boosts, the denominator is `s² + sqrt(2)*s + 1`.
The numerator is `s² + sqrt(2*G)*s + G` for a low shelf, or
`G*s² + sqrt(2*G)*s + 1` for a high shelf. Cuts invert the boost transfer.
Zero gain is unity. These shelves are minimum phase and do not use stored Q.

For either order, fc is the prototype corner, not the half-gain midpoint.
A +12 dB shelf measures about +9.255 dB at fc. For a first-order low shelf
with a 1 kHz setting, the half-gain point is near 2 kHz. Matching only the
asymptotic gains would miss both the frequency and phase errors.

`tests/fixtures/shelf_measurements.json` retains 21 recorded responses:
both shelf types/orders, boosts/cuts, zero/tiny gains, a Q sweep, independent
3 kHz cases after the 1 kHz characterization, and slope-1 peaking/allpass
controls. Across 59 frequencies from 50 to 15000 Hz, the model's
maximum error is 0.022 dB / 0.151 degrees. This is output-channel evidence;
it does not independently characterize input shelves or unsupported slopes.

All three shelf measurement batches restored the complete settings snapshot,
including the original disabled EQ band. A final independent read verified
restoration.

## Reproduction and regression tests

`tests/fixtures/filter_measurements.json` contains the measured frequency,
gain, and phase values, parameters after wire quantization, and explicit
tolerances. No expected value is generated from the production model. Tests
run without a DSP or local capture files.

```sh
.venv/bin/python -m tools.calibrate_bessel_hp
.venv/bin/python -m pytest -q tests/test_filter_measurements.py tests/test_loop_sweep_measurements.py tests/test_shelf_measurements.py tests/test_response.py
```

The calibration command prints the production table from the tracked 1 kHz
measurements, to six decimal places. It never writes files or contacts
hardware. The regression set includes independent cutoff frequencies for
every calibrated slope and tests both sides of the notch's -6 dB boundary.

## Hardware method and restoration

The measurement uses a loopback that drives DSP inputs A/B with the same
signal and captures outputs 1/2 simultaneously. A deterministic 59-tone
multisine at peak amplitude 0.06 is captured at 48 kHz. A stationary two-second spectral
ratio (test/reference), divided by the bypass baseline ratio, removes common
capture timing and the existing reference-channel response.

Only output 2's first EQ or high-pass block was changed, using validated
Client setters. Each write was checked for unexpected snapshot byte changes.
All four probe batches restored the full 2464-byte settings snapshot exactly;
a final independent device read also matched the initial snapshot.
