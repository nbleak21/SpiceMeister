# Changelog

All notable changes to SpiceMeister are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Clamped-inductive double-pulse bench (`spicemeister/validate/dpt.py`,
  `smeister dpt`). Parasitics and the upper device are inputs. Default devices
  are shareable synthetic models in `examples/dpt/`. The bench extracts E_on,
  E_off, overshoot, ringing frequency, and Q_rr, repeats at half the time step,
  and returns pass / fail / inconclusive. Known-answer checks cover
  ½·V·I·t energy, f = 1/(2π√(L·C_oss)), and diode Q_rr versus transit time.
  `smeister dpt --ngbehavior` selects the ngspice compatibility mode, and
  PSpice `.PARAM name value` cards in the DUT text are rewritten to
  `name=value` before ngspice sees them. `--upper-kind fet` instantiates
  the high-side device with gate shorted to source. `--gmin`,
  `--rloop-damp`, `--cshunt`, and `--abstol` are fixture inputs for stiff
  high-side body-diode runs. Extra thermal subckt pins (`Tj`, `Tcase`,
  `Ttop`, `Tbottom`) are instantiated automatically.
- Injected-fault checks for the double-pulse bench
  (`spicemeister/validate/dpt_faults.py`): C_rss × 1.3, dropped body-diode
  transit time, dropped temperature coefficient, and a coarse time step.
  A wrong translation must fail. The upper device may be a FET with its gate
  shorted to source so body-diode recovery is exercised. DC validate can
  target a named `.subckt` and a `.temp`.

### Fixed
- **PSpice `VALUE {expr}` (no equals) is now translated.** Some vendor
  libraries write `E … VALUE {…}` without `=`. The reader previously left
  those cards as raw E/G sources, and native ngspice then rejected them.
- **Compact `TABLE={ctrl} (x,y)` sources are now translated.** The reader
  required `TABLE {ctrl} = (x,y)`. Libraries that write `TABLE={ctrl}`
  followed by pairs were emitted unchanged, and ngspice reported a
  malformed E-source.
- **PSpice `TEMP` is remapped for native ngspice.** Circuit temperature is
  `TEMP` in PSpice and LTspice, and `temper` in native ngspice. The ngspice
  profile now emits `temper`; the LTspice profile keeps `temp`.
- **DPT instantiates extra thermal subckt terminals.** A 5-pin FET
  (`drain gate source Tj Tcase`) is no longer driven as a 3-node instance.
  `Tcase`/`Ttop`/`Tbottom` are held at the bench ambient; `Tj` is left for
  the model thermal network.
- **PSpice `.PARAM name value` (no equals) is now translated.** The reader
  previously kept only `name=value` pairs, so those cards became empty
  `.param` lines and ngspice failed with undefined parameter names. Both
  `.PARAM name value` and `.PARAM name=value` are accepted; output is
  loadable `.param name=value`.
- **ngspice source runs rewrite PSpice `.PARAM name value` to `name=value`.**
  ngspice-47 rejects the space form even in `psa`, so the cached vendor
  library could not be the DPT/validate oracle. The rewrite is applied only
  to the in-memory deck; the cached vendor file is left unchanged.
- **PSpice BSIM3 `LEVEL=7` is remapped to `LEVEL=8`.** PSpice numbers BSIM3v3
  as 7; LTspice and native ngspice number it as 8. Leaving 7 in the LTspice
  profile made native ngspice reject the MOSFET with "could not find a valid
  modelname". Compatibility modes `psa`/`ltpsa` still accept 7. The remap
  warns, as with the existing HSPICE 49/53/54 remaps.
- **`LIMIT(x,lo,hi)` remap is now order-insensitive.** The rewrite was
  `max(lo,min(hi,x))`, which is wrong when the vendor writes the bounds reversed.
  PSpice, LTspice and ngspice all treat the bounds as order-insensitive
  (`limit(0.1,7.5,0)` = 0.1); the old rewrite gave 7.5. The remap now emits
  `max(min(lo,hi), min(max(lo,hi), x))`.

### Planned (v0.2) — see [docs/ROADMAP.md](docs/ROADMAP.md)
- Simulated double-pulse test (DPT) for power semiconductors: dynamic equivalence of
  switching energies, overshoot, ringing and reverse recovery between the source and
  translated models, plus a measurement mode that takes circuit parasitics as inputs.
- AC / transient / noise equivalence metrics (current validation is a DC operating
  point only).
- Automated port-role inference.
- Expanded Spectre (Cadence) coverage beyond the current structural best-effort.

## [0.1.0] — 2026-11-19

Initial release.

### Added
- Parse → IR → transform → emit pipeline for **PSpice/OrCAD**, **HSPICE/Synopsys**
  and generic **SPICE3** (first-class), plus **Spectre/Cadence** (structural
  best-effort).
- LTspice-compatible and ngspice-native emitters, with a provenance banner and a
  change log.
- ngspice round-trip **DC operating-point equivalence** validator with conservative
  PASS / INCONCLUSIVE / NOT-VERIFIED outcomes.
- Data-driven function / model-level / behavioural-source mappings in `rules/*.json`.
- Zero-dependency stdio MCP server exposing the same capabilities to coding agents.
- REA bridge for characterising opaque **binary** model containers (entropy +
  embedded SPICE-marker scan); detects and reports vendor encryption, never
  circumvents it.
- CLI: `detect`, `translate`, `validate`, `inspect`, `scan`, `batch`, `mcp`.
- 40-test suite including adversarial regressions and TABLE→PWL ground-truth checks.

[Unreleased]: https://github.com/nbleak21/SpiceMeister/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/nbleak21/SpiceMeister/releases/tag/v0.1.0
