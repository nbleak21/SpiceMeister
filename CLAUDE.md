# CLAUDE.md: SpiceMeister

Translate vendor SPICE models (PSpice, HSPICE, Spectre, SPICE3) into clean
LTspice-/ngspice-compatible models and verify behaviour at a DC operating point via
ngspice. CLI + MCP server in the REA toolkit style. See `README.md`.

## Research library
A read-only MCP server (`research-library`, registered at user scope) exposes our
textbooks and papers in `~/librarian` (e.g. Erickson & Maksimovic, *Fundamentals of
Power Electronics*) through the tools `search_library`, `read_passage`, and
`list_sources`.
- Before making device-modeling, converter-behaviour, or expected-operating-point
  decisions, search the library and ground the choice in a source rather than memory.
  Useful for checking what a translated model *should* do (device physics, loss terms,
  small-signal behaviour) when a DC bias-point comparison alone is not conclusive.
- Apply what you find to the modeling/analysis itself; no need to cite it. Use it
  correctly: respect each result's Conventions line, and mind when a source's
  conventions differ from ours (e.g. Erickson states ripple Δ as the PEAK deviation,
  peak-to-peak = 2Δ; peak vs RMS).
