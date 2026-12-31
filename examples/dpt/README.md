# Synthetic double-pulse bench

This directory holds shareable synthetic devices for the first clamped-inductive
double-pulse test. They are generic SPICE, not vendor models.

- `synthetic_dut.lib` — low-side DUT (`SYNDUT`, terminals D G S)
- `synthetic_upper_diode.lib` — upper freewheel diode (`SYNUPPER`, terminals A K)

The upper device, gate drive, and parasitics are inputs. Nothing here selects a
board top device.

From the repository root, with ngspice on `PATH`:

```bash
python -m unittest tests.test_dpt -v
./bin/smeister dpt --vbus 50 --itest 5 --lloop 8n --rg 4.7 --upper-tt 0
```

`smeister dpt` prints JSON metrics: E_on, E_off, overshoot, ringing frequency,
Q_rr, and a pass / fail / inconclusive verdict.

A same-model high-side FET (`--upper-kind fet`) may need `--gmin 1e-10` and
`--rloop-damp 10` so the undamped commutation loop and body-diode recovery
stay inside ngspice's timestep. A PSpice TABLE capacitance source may also
need `--cshunt 1e-14` so the high-side Cgd internal nodes survive reverse
recovery. OptiMOS-style charge networks may also need `--abstol 1e-9`.
Those are fixture inputs; pass limits stay unchanged.
A DUT whose `.subckt` declares extra thermal pins (`Tj`, `Tcase`,
`Ttop`, `Tbottom`) is instantiated with those pins. Case-like pins are
held at `--temp`; junction pins are left for the model.

Injected-fault checks live in `spicemeister.validate.dpt_faults`. A wrong
translation must fail: C_rss × 1.3, dropped body-diode transit time, dropped
temperature coefficient (checked at 25 °C and 125 °C), and a coarse time step.
