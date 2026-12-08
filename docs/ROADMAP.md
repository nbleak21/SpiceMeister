# SpiceMeister roadmap

## v0.2: dynamic validation with a simulated double-pulse test (DPT)

### Why

The v0.1 validator compares the source and translated models at a DC operating point (plus small-signal AC for bare `.model` cards). For power semiconductors, that misses the behaviour that decides switching:
- the voltage-dependent capacitances (C<sub>iss</sub>, C<sub>oss</sub>, C<sub>rss</sub>) and gate charge;
- body-diode reverse recovery;
- temperature dependence.

A translation can get every one of these wrong and still pass a DC check.

The double-pulse test is the standard way to characterise power switches. Simulating it on both the source and the translated model gives a **dynamic equivalence check** that looks at exactly those quantities.

The same bench, run on one model with given circuit parasitics, is also a **measurement tool**. It gives the overshoot, ringing and switching energy a layout's parasitics will produce.

### Bench (`validate/dpt.py`)

**Circuit:** a clamped inductive load. The device under test (DUT) is the low-side switch; the freewheeling device is the high-side one.

- **DC bus:** source V<sub>bus</sub> with a bus capacitor (capacitance and ESL are parameters).
- **Load:** inductor L<sub>load</sub> between V<sub>bus</sub> and the switch node, across the freewheeling device.
- **Freewheeling device:** one of
  - a second instance of the same model with its gate held off (its body diode conducts), the default for FETs;
  - a diode model;
  - an ideal diode, which removes reverse recovery when the DUT alone is being compared.
- **Gate drive:** a pulse source (V<sub>on</sub> / V<sub>off</sub>), external gate resistor R<sub>g</sub>, and optional gate-loop inductance.
- **Parasitics, all parameters:**
  - commutation-loop inductance, split between the drain and source sides;
  - common-source inductance;
  - gate-loop inductance.
- **Timing:**
  - Pulse 1 lasts long enough to ramp the load current to the test current (t<sub>1</sub> ≈ L<sub>load</sub>·I<sub>test</sub>/V<sub>bus</sub>).
  - A short off time follows, during which the current stays nearly constant.
  - Then pulse 2.
  - Turn-off is measured at the end of pulse 1. Turn-on is measured at the start of pulse 2 and includes the freewheeling diode's reverse recovery.
- **Thermal pins:** models with T<sub>j</sub> / T<sub>case</sub> nodes get them tied to a fixed-temperature source. Temperature is set with `.temp`, or through a model parameter where the model uses one.

**Terminal roles:** drain, gate and source, plus an optional Kelvin source and thermal nodes.
- Inferred from `.subckt` terminal names (`D`, `G`, `S`, `KS`/`SS`, `TJ`, `TC`, …) and the model type. This is the "automated port-role inference" item, now shared with the DPT.
- Ambiguous cases need an explicit `--roles D=1,G=2,S=3,...`. This is separate from the DC bias map `--ports`.
- Bare `VDMOS` / `NMOS` / `PMOS` `.model` cards have known roles.

**Operating points (default sweep):**
- V<sub>bus</sub> at 50 % and 67 % of the rated V<sub>DS</sub>.
- I<sub>test</sub> at 50 % and 100 % of the rated current.
- 25 °C and 125 °C, when the model depends on temperature.

Ratings come from `--vbus` / `--irated`, or from the model where it states them. If no rating is known, the verdict is `inconclusive`; the bench never guesses a rating.

### What it measures (both edges)

All definitions are for the clamped-inductive-load waveforms.

- **Turn-off:**
  - E<sub>off</sub> = ∫ v<sub>DS</sub>·i<sub>D</sub> dt over the transition window;
  - peak v<sub>DS</sub> overshoot above V<sub>bus</sub>;
  - dv/dt and di/dt (10–90 %);
  - ringing frequency and damping, from the decay of the first oscillation peaks after the edge. The ringing is the loop inductance resonating with the device's output capacitance.
- **Turn-on:**
  - E<sub>on</sub>;
  - peak drain current;
  - the freewheeling diode's reverse recovery: recovered charge Q<sub>rr</sub>, recovery time t<sub>rr</sub>, peak reverse current I<sub>rrm</sub>, and softness S = (t<sub>4</sub> − t<sub>2</sub>)/(t<sub>2</sub> − t<sub>0</sub>);
  - dv/dt and di/dt.
  - Reverse recovery adds roughly V<sub>bus</sub>·Q<sub>rr</sub> + t<sub>rr</sub>·V<sub>bus</sub>·I to the turn-on energy. That is why the diode model matters to E<sub>on</sub>.
- **Gate:** Miller plateau voltage and duration, as a gate-charge proxy.
- **Waveforms:** normalised RMS error of v<sub>DS</sub>, i<sub>D</sub> and v<sub>GS</sub> over each edge window, after aligning the edges.

Recovered charge depends on di/dt. So a comparison is valid only when both models are driven identically: same R<sub>g</sub>, drive voltages, parasitics and solver settings. The bench enforces that.

### Equivalence and verdicts (same meaning as v0.1)

The source model (native `ngbehavior`) and the translated model (target mode) run on the identical bench and solver settings. Each metric must agree within its relative tolerance; initial defaults to tune are 3 % for energies and Q<sub>rr</sub>, and 2 % for overshoot and ringing frequency. Each edge's waveform error must stay under its threshold.

| Verdict | Meaning |
|---|---|
| `pass` | Both simulated. Both edges happened: the current reached ≥ 90 % of I<sub>test</sub>, and the DUT switched fully (v<sub>DS</sub> < 10 % of V<sub>bus</sub> when on, > 90 % when off). The results are numerically converged, and every metric agrees |
| `fail` | A metric or waveform diverged |
| `inconclusive` | The bench didn't exercise the device (no switching, test current not reached, no rating known), or the result isn't numerically converged. **Not** a pass |
| `not-verified` | The source can't be simulated natively. **Not** a pass |
| `error` / `skipped` | As in v0.1 |

### Numerical hygiene

The goal is to separate real model differences from solver artefacts.
- **Shared settings:** both runs use the same `reltol`/`abstol`, integration method (gear by default, because trapezoidal integration can add artificial ringing), and a maximum time step well below the expected ringing period (start at 100 ps).
- **Convergence check:** every bench is re-run at half the maximum time step. If any metric moves by more than half its tolerance, the verdict is `inconclusive (numerical)`.

### Adversarial regressions

Same rule as v0.1: a wrong translation must not pass.

1. A capacitance parameter or curve scaled (e.g. C<sub>rss</sub> × 1.3) → DC check `pass`, DPT `fail`.
2. The body-diode transit time dropped → `fail` through Q<sub>rr</sub> / E<sub>on</sub>.
3. A temperature coefficient dropped → `pass` at 25 °C, `fail` at 125 °C, so `fail` overall.
4. A bench too slow to reach the test current → `inconclusive`.
5. A time step too coarse → `inconclusive (numerical)`.
6. An identical model → `pass` (sanity check).

### Ground truth for the bench itself

These check the metric extractors against known answers before any model comparison is trusted.
- **Ringing:** a linear switch with a fixed C<sub>oss</sub> and a known loop inductance must ring at f = 1/(2π√(L·C<sub>oss</sub>)).
- **Energy:** a piecewise-linear switching transition under a clamped inductive load must give E = ½·V<sub>bus</sub>·I·t<sub>sw</sub>.
- **Reverse recovery:** a diode with a known transit time must give the expected Q<sub>rr</sub>.

### Surfaces

- **CLI, validation:** `smeister validate SRC OUT --bench dpt [--roles ...] [--vbus V] [--irated A] [--temps 25,125]`.
- **CLI, measurement mode:** `smeister dpt MODEL --roles ... --vbus V --itest A --lloop 5n --lcs 0.5n --rg 2.2 --vdrive 12,0 [-o result.json] [--csv waves.csv]`. One model and one parasitic set in; metrics as JSON out, optionally the waveforms as CSV. It depends on no layout tool: plain numbers in, JSON out. That lets any layout flow pass in field-solver-extracted loop and common-source inductance and get overshoot, ringing and switching energy per layout.
- **MCP:** `validate_translation` gains `bench: "dc" | "dpt"`; a new `run_double_pulse_test` tool.

### Checking the reference simulator (optional)

For a sample of models, run the source in real LTspice (batch mode, where the platform supports it) and compare its DPT metrics with the ngspice runs. This measures how far the compatibility-mode reference (`psa` / `ltpsa`) is from the real tool. Record the results in `DIALECTS.md` → *Validator oracle caveats*.

### Out of scope for v0.2

- Encrypted models: detected and reported, never decrypted.
- Dedicated IGBT tail-current regressions: such models run if they load; regressions come later.
- EMI.

### Milestones

1. Bench generator, metric extraction, and the ground-truth tests above.
2. Role inference, operating-point selection, verdict logic and the convergence check.
3. The adversarial regressions behave as specified.
4. CLI and MCP surfaces; docs (`ARCHITECTURE.md` §7, README scope).
5. A batch run over public vendor power-device models (Si, SiC and GaN, where unencrypted), with each verdict recorded.
6. Optional: the real-LTspice comparison.

**Exit:** all ground-truth tests and adversarial regressions pass, and the batch run completes with a verdict for every model.

## Other v0.2 items

- AC and noise equivalence for small-signal parts (op-amps, references).
- Automated port-role inference: now shared with the DPT terminal roles.
- A validation loop over every `.subckt` in a multi-model library, not just the first.
- Deeper Spectre coverage.
