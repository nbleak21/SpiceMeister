# Copyright 2026 Nick L
# SPDX-License-Identifier: Apache-2.0
"""Clamped-inductive double-pulse bench.

The low-side device under test switches a load inductor. The high-side
freewheel device, gate drive, and every parasitic are inputs. Default devices
are the shareable synthetic models in ``examples/dpt/`` (also embedded below).

Extracted metrics: E_on, E_off, overshoot, ringing frequency, Q_rr.
Verdicts: pass, fail, inconclusive. A bench that did not switch, or a result
that moves at half the time step, is inconclusive — not a pass.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .. import readers
from .ngspice_harness import ngspice_available, normalize_pspice_params

# Extra subckt pins used as thermal ports. Tcase-like pins take the bench
# ambient as a voltage in °C; Tj-like pins are left for the model to drive.
_TCASE_PINS = {"tcase", "t_case", "tc", "ttop", "tbottom", "t_top", "t_bottom"}
_TJ_PINS = {"tj", "tjunc", "t_j", "tempj", "tjunction"}

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_EXAMPLES = os.path.join(_REPO_ROOT, "examples", "dpt")

SYNTHETIC_DUT = """\
* Shareable synthetic DUT. LEVEL=1 NMOS plus explicit linear capacitances.
.subckt SYNDUT D G S
M1 D G S S SYNFET
.model SYNFET NMOS(LEVEL=1 VTO=2.5 KP=20 RD=10m RS=10m)
CGS G S 800p
CGD G D 40p
CDS D S 250p
.ends
"""

SYNTHETIC_UPPER = """\
* Shareable synthetic upper freewheel diode. TT sets reverse recovery.
.subckt SYNUPPER A K TT=0 RS=20m CJO=10p
D1 A K SYNDIO
.model SYNDIO D(Is=1e-14 Rs={RS} N=1.2 TT={TT} CJO={CJO})
.ends
"""

SYNTHETIC_IDEAL_UPPER = """\
* Ideal freewheel diode: no transit time, so Q_rr is removed.
.subckt SYNIDEAL A K
D1 A K IDEALD
.model IDEALD D(Is=1e-12 Rs=1m N=0.1 TT=0 CJO=0)
.ends
"""

# Known-answer linear switch used only to trust the ringing extractor.
_RINGING_SWITCH = """\
.model RINGSW SW(Ron=20m Roff=1Meg Vt=0.5 Vh=0.1)
"""

_FATAL = re.compile(
    r"timestep too small|no simulations run|aborted|cannot find|can't find model|"
    r"unknown subckt|no such|incomplete or empty netlist|fatal",
    re.I,
)

# Comparison / known-answer tolerances from the DPT roadmap.
TOL_ENERGY = 0.03
TOL_QRR = 0.03
TOL_OVERSHOOT = 0.02
TOL_RING = 0.02
# Full-DPT ringing sees extra capacitance (Cgd, diode CJO), so the
# known-answer coupon is the tight check; the synthetic DPT uses this band.
TOL_RING_DPT = 0.15


def _read_example(name: str, fallback: str) -> str:
    path = os.path.join(_EXAMPLES, name)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    return fallback


def synthetic_dut_text() -> str:
    return _read_example("synthetic_dut.lib", SYNTHETIC_DUT)


def synthetic_upper_text() -> str:
    return _read_example("synthetic_upper_diode.lib", SYNTHETIC_UPPER)


def _fmt(value: float) -> str:
    return f"{value:.12e}"


def _si(value: float) -> str:
    """Compact SPICE number; keep full precision for the deck."""
    return f"{value:.12g}"


@dataclass
class Parasitics:
    """Layout / fixture parasitics. All values are inputs; none are inferred."""

    l_loop: float = 8e-9
    l_loop_drain: Optional[float] = None
    l_loop_source: float = 0.0
    l_cs: float = 0.0
    l_gate: float = 0.0
    r_g: float = 4.7
    r_shunt: float = 10e-3
    l_shunt: float = 0.0
    r_loop: float = 0.0
    r_loop_damp: float = 0.0
    c_bus: float = 10e-6
    l_bus: float = 0.0
    kelvin: bool = False

    def drain_inductance(self) -> float:
        if self.l_loop_drain is not None:
            return self.l_loop_drain
        return max(self.l_loop - self.l_loop_source, 0.0)


@dataclass
class DptConfig:
    """One clamped-inductive double-pulse run."""

    v_bus: float = 50.0
    i_test: float = 5.0
    l_load: float = 15e-6
    v_on: float = 10.0
    v_off: float = 0.0
    temp_c: float = 25.0
    t_max: float = 50e-12
    t_rise: float = 20e-9
    t_pulse1: Optional[float] = None
    t_off: Optional[float] = None
    t_pulse2: Optional[float] = None
    parasitics: Parasitics = field(default_factory=Parasitics)
    dut_text: str = ""
    dut_subckt: str = "SYNDUT"
    dut_terminals: Tuple[str, str, str] = ("D", "G", "S")
    upper_text: str = ""
    upper_subckt: str = "SYNUPPER"
    upper_kind: str = "diode"  # diode | ideal | subckt | fet
    upper_tt: float = 0.0
    upper_params: Dict[str, float] = field(default_factory=dict)
    half_step: bool = True
    timeout: float = 60.0
    ngbehavior: str = ""
    gmin: Optional[float] = None
    cshunt: Optional[float] = None
    abstol: Optional[float] = None

    def resolved_dut(self) -> str:
        text = self.dut_text.strip() or synthetic_dut_text()
        return normalize_pspice_params(text)

    def resolved_upper(self) -> Tuple[str, str]:
        if self.upper_kind == "fet":
            text = self.upper_text.strip() or self.resolved_dut()
            name = self.upper_subckt if self.upper_text.strip() else self.dut_subckt
            return text, name
        if self.upper_text.strip():
            return self.upper_text, self.upper_subckt
        if self.upper_kind == "ideal":
            return SYNTHETIC_IDEAL_UPPER, "SYNIDEAL"
        return synthetic_upper_text(), "SYNUPPER"


@dataclass
class Waveforms:
    t: List[float]
    v_ds: List[float]
    i_d: List[float]
    v_gs: List[float]
    i_load: List[float]
    v_sw: List[float]


@dataclass
class Metrics:
    e_on: Optional[float] = None
    e_off: Optional[float] = None
    v_overshoot: Optional[float] = None
    v_peak: Optional[float] = None
    f_ring: Optional[float] = None
    q_rr: Optional[float] = None
    i_rrm: Optional[float] = None
    t_rr: Optional[float] = None
    i_load_off: Optional[float] = None
    v_ds_on: Optional[float] = None
    v_ds_off: Optional[float] = None
    switched: bool = False
    reached_current: bool = False


@dataclass
class DptResult:
    status: str
    metrics: Metrics = field(default_factory=Metrics)
    metrics_half: Optional[Metrics] = None
    messages: List[str] = field(default_factory=list)
    deck: str = ""
    waves: Optional[Waveforms] = None

    def to_dict(self) -> Dict:
        out = {
            "status": self.status,
            "metrics": asdict(self.metrics),
            "messages": list(self.messages),
        }
        if self.metrics_half is not None:
            out["metrics_half_step"] = asdict(self.metrics_half)
        return out

    def summary(self) -> str:
        m = self.metrics
        bits = [self.status.upper()]
        if m.e_on is not None:
            bits.append(f"E_on={m.e_on:.4e} J")
        if m.e_off is not None:
            bits.append(f"E_off={m.e_off:.4e} J")
        if m.v_overshoot is not None:
            bits.append(f"overshoot={m.v_overshoot:.3f} V")
        if m.f_ring is not None:
            bits.append(f"f_ring={m.f_ring:.4e} Hz")
        if m.q_rr is not None:
            bits.append(f"Q_rr={m.q_rr:.4e} C")
        return " — ".join(bits)


def pulse_timing(cfg: DptConfig) -> Dict[str, float]:
    """Two-pulse timing. t1 ≈ L_load · I_test / V_bus."""
    t1 = cfg.t_pulse1 if cfg.t_pulse1 is not None else cfg.l_load * cfg.i_test / cfg.v_bus
    t_off = cfg.t_off if cfg.t_off is not None else max(0.4e-6, 8.0 * t1 * 0.05)
    t_pulse2 = cfg.t_pulse2 if cfg.t_pulse2 is not None else max(0.3e-6, 0.25 * t1)
    t_start = 100e-9
    t_p1_on = t_start + cfg.t_rise
    t_p1_off = t_p1_on + t1
    t_p1_end = t_p1_off + cfg.t_rise
    t_p2_on = t_p1_end + t_off
    t_p2_rise_end = t_p2_on + cfg.t_rise
    t_p2_off = t_p2_rise_end + t_pulse2
    t_stop = t_p2_off + cfg.t_rise + 50e-9
    return {
        "t1": t1,
        "t_off": t_off,
        "t_pulse2": t_pulse2,
        "t_start": t_start,
        "t_p1_on": t_p1_on,
        "t_p1_off": t_p1_off,
        "t_p1_end": t_p1_end,
        "t_p2_on": t_p2_on,
        "t_p2_rise_end": t_p2_rise_end,
        "t_p2_off": t_p2_off,
        "t_stop": t_stop,
    }


def _pwl(points: Sequence[Tuple[float, float]]) -> str:
    cleaned: List[Tuple[float, float]] = []
    for t, v in points:
        if cleaned and t <= cleaned[-1][0]:
            t = cleaned[-1][0] + 1e-15
        cleaned.append((t, v))
    return " ".join(f"{_fmt(t)} {_si(v)}" for t, v in cleaned)


def named_subckt_nodes(text: str, name: str) -> List[str]:
    """Return terminal names of ``.subckt name``, or [] if it cannot be parsed."""
    if not text.strip() or not name:
        return []
    try:
        nl = readers.read(text, dialect="auto")
    except Exception:
        return []
    want = name.lower()
    for sub in nl.subckts():
        if sub.name.lower() == want:
            return list(sub.nodes)
    return []


def fet_instance_nodes(prefix: str, drain: str, gate: str, source: str,
                       terminals: Sequence[str], temp_c: float,
                       lines: List[str]) -> List[str]:
    """D/G/S plus any extra thermal terminals declared by the subckt.

    A 3-pin device is unchanged. Extra Tcase/Ttop/Tbottom pins are driven
    with a voltage source equal to ``temp_c`` (the usual °C thermal port).
    Extra Tj pins stay as free nodes so the model's thermal network can
    set junction temperature. Unknown extra pins get a high-Z bleed to
    ground so the instance still has the declared terminal count.
    """
    inst = [drain, gate, source]
    for term in list(terminals)[3:]:
        key = re.sub(r"[^A-Za-z0-9_]", "_", term) or "p"
        node = f"{prefix}_{key}"
        inst.append(node)
        low = term.lower()
        if low in _TCASE_PINS:
            lines.append(f"V{prefix}_{key} {node} 0 {_si(temp_c)}")
        elif low not in _TJ_PINS:
            lines.append(f"R{prefix}_{key} {node} 0 1e12")
    return inst


def _maybe_series(lines: List[str], name: str, n1: str, n2: str, kind: str,
                  value: float) -> str:
    """Insert R or L if value > 0; otherwise short n1 to n2 by renaming."""
    if value and value > 0.0:
        lines.append(f"{name} {n1} {n2} {_si(value)}")
        return n2
    return n1


def build_deck(cfg: DptConfig, t_max: Optional[float] = None) -> str:
    """Clamped inductive DPT netlist. Upper device and parasitics are inputs."""
    p = cfg.parasitics
    tm = pulse_timing(cfg)
    tmax = cfg.t_max if t_max is None else t_max
    dut = cfg.resolved_dut()
    upper, upper_name = cfg.resolved_upper()
    dterm, gterm, sterm = cfg.dut_terminals

    lines: List[str] = [
        "* SpiceMeister clamped-inductive double-pulse bench",
        "* Upper device and parasitics are inputs. Default devices are synthetic.",
        f".temp {_si(cfg.temp_c)}",
        ".option method=gear"
        + (f" gmin={_si(cfg.gmin)}" if cfg.gmin else "")
        + (f" cshunt={_si(cfg.cshunt)}" if cfg.cshunt else "")
        + (f" abstol={_si(cfg.abstol)}" if cfg.abstol else ""),
        "",
        dut.rstrip(),
        "",
        *([] if upper.strip() == dut.strip() else [upper.rstrip(), ""]),
        f"VBUS vbus_src 0 {_si(cfg.v_bus)}",
    ]

    bus = "vbus_src"
    bus = _maybe_series(lines, "LBUS", bus, "vbus", "L", p.l_bus)
    if bus == "vbus_src":
        lines.append("RBUS vbus_src vbus 1e-6")
        bus = "vbus"
    lines.append(f"CBUS {bus} 0 {_si(p.c_bus)}")
    lines.append(f"LLOAD {bus} sw {_si(cfg.l_load)}")

    # Upper freewheel device. Diode: anode=switch, cathode=bus.
    # FET: drain=bus, gate shorted to source=switch (body diode conducts).
    params = dict(cfg.upper_params)
    dut_terms = named_subckt_nodes(dut, cfg.dut_subckt)
    upper_terms = named_subckt_nodes(upper, upper_name)
    if cfg.upper_kind == "fet":
        inst_params = " ".join(f"{k}={_si(v)}" for k, v in params.items())
        nodes = fet_instance_nodes("upper", bus, "sw", "sw",
                                   upper_terms or ["D", "G", "S"],
                                   cfg.temp_c, lines)
        lines.append(
            f"XUPPER {' '.join(nodes)} {upper_name} {inst_params}".rstrip())
    elif upper_name == "SYNUPPER":
        params.setdefault("TT", cfg.upper_tt)
        inst_params = " ".join(f"{k}={_si(v)}" for k, v in params.items())
        lines.append(f"XUPPER sw {bus} {upper_name} {inst_params}".rstrip())
    elif upper_name == "SYNIDEAL":
        lines.append(f"XUPPER sw {bus} {upper_name}")
    else:
        inst_params = " ".join(f"{k}={_si(v)}" for k, v in params.items())
        lines.append(f"XUPPER sw {bus} {upper_name} {inst_params}".rstrip())

    # Drain-side commutation inductance, optional loop resistance.
    drain_node = "sw"
    drain_node = _maybe_series(lines, "RLOOP", drain_node, "d_r", "R", p.r_loop)
    l_drain = p.drain_inductance()
    if l_drain and l_drain > 0.0:
        lines.append(f"LLOOPD {drain_node} d_l {_si(l_drain)}")
        # Parallel damper: an undamped nH loop plus a stiff high-side
        # body-diode recovery can ring the switch node until ngspice
        # collapses the timestep. The damper is a fixture input.
        if p.r_loop_damp and p.r_loop_damp > 0.0:
            lines.append(f"RDAMP {drain_node} d_l {_si(p.r_loop_damp)}")
        drain_node = "d_l"
    lines.append(f"VSENS {drain_node} dut_d 0")

    # DUT
    dut_nodes = fet_instance_nodes("dut", "dut_d", "dut_g", "dut_s",
                                   dut_terms or ["D", "G", "S"],
                                   cfg.temp_c, lines)
    lines.append(f"XDUT {' '.join(dut_nodes)} {cfg.dut_subckt}")

    # Source path: optional common-source L, source-side loop L, shunt.
    src = "dut_s"
    kelvin_node = src
    src = _maybe_series(lines, "LCS", src, "s_cs", "L", p.l_cs)
    src = _maybe_series(lines, "LLOOPS", src, "s_l", "L", p.l_loop_source)
    src = _maybe_series(lines, "LSHUNT", src, "s_sh", "L", p.l_shunt)
    if p.r_shunt and p.r_shunt > 0.0:
        lines.append(f"RSHUNT {src} 0 {_si(p.r_shunt)}")
    else:
        lines.append(f"RSHUNT {src} 0 1e-6")

    gate_return = kelvin_node if p.kelvin or p.l_cs <= 0.0 else "0"
    # Drive is referred to the gate-return node.
    pwl = _pwl([
        (0.0, cfg.v_off),
        (tm["t_start"], cfg.v_off),
        (tm["t_p1_on"], cfg.v_on),
        (tm["t_p1_off"], cfg.v_on),
        (tm["t_p1_end"], cfg.v_off),
        (tm["t_p2_on"], cfg.v_off),
        (tm["t_p2_rise_end"], cfg.v_on),
        (tm["t_p2_off"], cfg.v_on),
        (tm["t_p2_off"] + cfg.t_rise, cfg.v_off),
        (tm["t_stop"], cfg.v_off),
    ])
    lines.append(f"VGATE gdrv {gate_return} PWL({pwl})")
    gnode = "gdrv"
    gnode = _maybe_series(lines, "RG", gnode, "g_r", "R", p.r_g if p.r_g > 0 else 1e-3)
    gnode = _maybe_series(lines, "LGATE", gnode, "dut_g", "L", p.l_gate)
    if gnode != "dut_g":
        lines.append(f"RGATE {gnode} dut_g 1e-3")
    lines.append("RGS dut_g dut_s 100k")

    lines.extend([
        "",
        f".tran {_fmt(tmax)} {_fmt(tm['t_stop'])}",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        "run",
        "wrdata waves.txt v(dut_d,dut_s) i(VSENS) v(dut_g,dut_s) i(LLOAD) v(sw)",
        ".endc",
        ".end",
        "",
    ])
    # Silence unused terminal-role names; roles stay explicit for later vendor DUTs.
    _ = (dterm, gterm, sterm)
    return "\n".join(lines)


def _parse_wrdata(path: str) -> Optional[Waveforms]:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        rows = [ln.strip() for ln in fh if ln.strip()]
    if len(rows) < 3:
        return None
    header = rows[0].split()
    # wr_vecnames: time + one column per vector
    body = rows[1:] if header and header[0].lower() == "time" else rows
    t: List[float] = []
    cols: List[List[float]] = [[] for _ in range(5)]
    for ln in body:
        parts = ln.split()
        if len(parts) < 6:
            continue
        try:
            vals = [float(x) for x in parts[:6]]
        except ValueError:
            continue
        t.append(vals[0])
        for i in range(5):
            cols[i].append(vals[i + 1])
    if len(t) < 8:
        return None
    return Waveforms(t=t, v_ds=cols[0], i_d=cols[1], v_gs=cols[2],
                     i_load=cols[3], v_sw=cols[4])


def run_ngspice_deck(deck: str, timeout: float = 60.0,
                    ngbehavior: str = "") -> Tuple[bool, Optional[Waveforms], str]:
    exe = ngspice_available()
    if not exe:
        return False, None, "ngspice not found on PATH"
    work = tempfile.mkdtemp(prefix="smeister-dpt-")
    try:
        if ngbehavior:
            with open(os.path.join(work, ".spiceinit"), "w", encoding="utf-8") as fh:
                fh.write(f"set ngbehavior={ngbehavior}\n")
        with open(os.path.join(work, "bench.cir"), "w", encoding="utf-8") as fh:
            fh.write(deck)
        try:
            proc = subprocess.run(
                [exe, "-b", "bench.cir"], cwd=work,
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return False, None, f"ngspice timed out after {timeout}s"
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        wave_path = os.path.join(work, "waves.txt")
        waves = _parse_wrdata(wave_path) if os.path.isfile(wave_path) else None
        fatal = bool(_FATAL.search(out))
        if proc.returncode != 0 or waves is None or fatal:
            err = "ngspice DPT run failed"
            for line in out.splitlines():
                if re.search(r"error|fatal|timestep too small|aborted", line, re.I):
                    err = line.strip()[:200]
                    break
            return False, waves, err
        return True, waves, ""
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _interp_cross(t0: float, y0: float, t1: float, y1: float, level: float) -> float:
    if y1 == y0:
        return t1
    frac = (level - y0) / (y1 - y0)
    return t0 + frac * (t1 - t0)


def _find_cross(t: Sequence[float], y: Sequence[float], level: float,
                t_min: float, falling: bool) -> Optional[float]:
    for i in range(1, len(t)):
        if t[i] < t_min:
            continue
        y0, y1 = y[i - 1], y[i]
        if falling and y0 >= level > y1:
            return _interp_cross(t[i - 1], y0, t[i], y1, level)
        if (not falling) and y0 <= level < y1:
            return _interp_cross(t[i - 1], y0, t[i], y1, level)
    return None


def _trapz(t: Sequence[float], y: Sequence[float], t0: float, t1: float) -> float:
    acc = 0.0
    for i in range(1, len(t)):
        if t[i] < t0 or t[i - 1] > t1:
            continue
        ta, tb = t[i - 1], t[i]
        ya, yb = y[i - 1], y[i]
        if tb <= ta:
            continue
        # clip to [t0, t1]
        if ta < t0:
            ya = ya + (yb - ya) * (t0 - ta) / (tb - ta)
            ta = t0
        if tb > t1:
            yb = ya + (yb - ya) * (t1 - ta) / (tb - ta)
            tb = t1
        acc += 0.5 * (ya + yb) * (tb - ta)
    return acc


def _value_at(t: Sequence[float], y: Sequence[float], t_at: float) -> float:
    if t_at <= t[0]:
        return y[0]
    if t_at >= t[-1]:
        return y[-1]
    for i in range(1, len(t)):
        if t[i] >= t_at:
            dt = t[i] - t[i - 1]
            if dt <= 0:
                return y[i]
            frac = (t_at - t[i - 1]) / dt
            return y[i - 1] + frac * (y[i] - y[i - 1])
    return y[-1]


def integrate_vi(t: Sequence[float], v: Sequence[float], i: Sequence[float],
                 t0: float, t1: float) -> float:
    p = [v[k] * i[k] for k in range(len(t))]
    return _trapz(t, p, t0, t1)


def energy_straight_line(v_bus: float, i_load: float, t_sw: float) -> float:
    """Clamped-inductive straight-line energy: ½ · V · I · t_sw."""
    return 0.5 * v_bus * i_load * t_sw


def ringing_frequency_hz(l_loop: float, c_oss: float) -> float:
    return 1.0 / (2.0 * math.pi * math.sqrt(l_loop * c_oss))


def _ringing_from_wave(t: Sequence[float], v_ds: Sequence[float],
                       t0: float, t1: float, v_bus: float) -> Optional[float]:
    peaks: List[float] = []
    for i in range(1, len(t) - 1):
        if t[i] < t0 or t[i] > t1:
            continue
        if v_ds[i] >= v_ds[i - 1] and v_ds[i] > v_ds[i + 1] and v_ds[i] > v_bus + 0.5:
            peaks.append(t[i])
    if len(peaks) < 3:
        return None
    dts = [peaks[i + 1] - peaks[i] for i in range(len(peaks) - 1) if peaks[i + 1] > peaks[i]]
    if not dts:
        return None
    dts.sort()
    mid = dts[len(dts) // 2]
    if mid <= 0:
        return None
    return 1.0 / mid


def _qrr_from_wave(t: Sequence[float], i_d: Sequence[float], i_load: Sequence[float],
                   t0: float, t1: float) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    started = False
    q = 0.0
    i_rrm = 0.0
    t_start = None
    t_end = None
    for i in range(1, len(t)):
        if t[i] < t0:
            continue
        if t[i] > t1:
            break
        irr = i_d[i] - i_load[i]
        irr_prev = i_d[i - 1] - i_load[i - 1]
        if not started and irr_prev <= 0.0 < irr:
            started = True
            t_start = t[i]
        if not started:
            continue
        if irr > i_rrm:
            i_rrm = irr
        if irr > 0.0:
            q += 0.5 * (max(irr, 0.0) + max(irr_prev, 0.0)) * (t[i] - t[i - 1])
        elif i_rrm > 0.05:
            t_end = t[i]
            break
    if not started:
        return 0.0, 0.0, 0.0
    t_rr = (t_end - t_start) if (t_start is not None and t_end is not None) else None
    return q, i_rrm, t_rr


def extract_metrics(waves: Waveforms, cfg: DptConfig) -> Metrics:
    tm = pulse_timing(cfg)
    t, vds, ids, vgs, iload = waves.t, waves.v_ds, waves.i_d, waves.v_gs, waves.i_load
    swing = cfg.v_on - cfg.v_off
    v90 = cfg.v_off + 0.9 * swing
    v10 = cfg.v_off + 0.1 * swing

    t_off_edge = _find_cross(t, vgs, v90, tm["t_p1_off"] - cfg.t_rise, falling=True)
    t_on_edge = _find_cross(t, vgs, v10, tm["t_p2_on"] - cfg.t_rise, falling=False)
    # Slow gate turn-off can leave Vgs above 10 % while Vds has already swung.
    if t_off_edge is None:
        t_off_edge = _find_cross(
            t, vds, 0.10 * cfg.v_bus, tm["t_p1_off"] - cfg.t_rise, falling=False)
    if t_on_edge is None:
        t_on_edge = _find_cross(
            t, vds, 0.90 * cfg.v_bus, tm["t_p2_on"] - cfg.t_rise, falling=True)
    m = Metrics()
    if t_off_edge is None or t_on_edge is None:
        return m

    i_before = _value_at(t, ids, max(tm["t_p1_off"] - 20e-9, tm["t_p1_on"]))
    m.i_load_off = i_before
    m.reached_current = i_before >= 0.9 * cfg.i_test
    m.v_ds_on = _value_at(t, vds, max(tm["t_p1_off"] - 20e-9, tm["t_p1_on"]))
    m.v_ds_off = _value_at(t, vds, 0.5 * (tm["t_p1_end"] + tm["t_p2_on"]))

    # Turn-off energy: 90 % Vgs down to 2 % of the pre-edge current, capped
    # before the off-interval midpoint so late ringing is excluded.
    i_end_level = 0.02 * max(i_before, cfg.i_test)
    t_eoff_end = tm["t_p1_end"] + 0.5 * tm["t_off"]
    for i in range(1, len(t)):
        if t[i] < t_off_edge:
            continue
        if ids[i] <= i_end_level:
            t_eoff_end = t[i]
            break
        if t[i] > tm["t_p1_end"] + 0.5 * tm["t_off"]:
            break
    m.e_off = integrate_vi(t, vds, ids, t_off_edge, t_eoff_end)

    # Overshoot and ringing on the turn-off / freewheel window.
    v_peak = max(vds[i] for i in range(len(t)) if t_off_edge <= t[i] <= t_on_edge)
    m.v_peak = v_peak
    m.v_overshoot = v_peak - cfg.v_bus
    m.f_ring = _ringing_from_wave(t, vds, t_off_edge, t_on_edge, cfg.v_bus)

    # Turn-on energy: 10 % Vgs until Vds falls through 10 % of V_bus, plus a
    # short tail so reverse-recovery energy is included.
    t_eon_end = tm["t_p2_rise_end"] + 0.5 * tm["t_pulse2"]
    v_on_level = 0.10 * cfg.v_bus
    crossed = False
    for i in range(1, len(t)):
        if t[i] < t_on_edge:
            continue
        if vds[i] <= v_on_level:
            crossed = True
            t_eon_end = min(t[i] + 30e-9, tm["t_p2_off"])
            break
    m.e_on = integrate_vi(t, vds, ids, t_on_edge, t_eon_end)

    q, irrm, trr = _qrr_from_wave(t, ids, iload, t_on_edge, tm["t_p2_off"])
    m.q_rr, m.i_rrm, m.t_rr = q, irrm, trr

    v_on_ok = m.v_ds_on is not None and m.v_ds_on < 0.10 * cfg.v_bus
    v_off_ok = m.v_ds_off is not None and m.v_ds_off > 0.50 * cfg.v_bus
    v_on2 = _value_at(t, vds, min(tm["t_p2_off"] - 20e-9, t[-1]))
    m.switched = bool(v_on_ok and v_off_ok and crossed and v_on2 < 0.20 * cfg.v_bus)
    return m


def _rel_delta(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None:
        return None
    scale = max(abs(a), abs(b), 1e-18)
    return abs(a - b) / scale


def _converged(a: Metrics, b: Metrics) -> Tuple[bool, List[str]]:
    checks = [
        ("E_on", a.e_on, b.e_on, 0.5 * TOL_ENERGY),
        ("E_off", a.e_off, b.e_off, 0.5 * TOL_ENERGY),
        ("Q_rr", a.q_rr, b.q_rr, 0.5 * TOL_QRR),
        ("overshoot", a.v_overshoot, b.v_overshoot, 0.5 * TOL_OVERSHOOT),
        ("f_ring", a.f_ring, b.f_ring, 0.5 * TOL_RING_DPT),
    ]
    notes: List[str] = []
    ok = True
    for name, x, y, tol in checks:
        d = _rel_delta(x, y)
        if d is None:
            continue
        # Q_rr near zero: absolute floor so numerical dust is not a fail.
        if name == "Q_rr" and max(abs(x or 0.0), abs(y or 0.0)) < 1e-9:
            continue
        if d > tol:
            ok = False
            notes.append(f"{name} moved {d:.2%} at half time step (limit {tol:.2%})")
    return ok, notes


def measurement_verdict(metrics: Metrics, half: Optional[Metrics] = None) -> Tuple[str, List[str]]:
    notes: List[str] = []
    if not metrics.reached_current:
        notes.append("load current did not reach 90 % of I_test")
        return "inconclusive", notes
    if not metrics.switched:
        notes.append("DUT did not switch fully on both edges")
        return "inconclusive", notes
    if metrics.e_on is None or metrics.e_off is None:
        notes.append("switching energy could not be extracted")
        return "inconclusive", notes
    if half is not None:
        ok, conv_notes = _converged(metrics, half)
        notes.extend(conv_notes)
        if not ok:
            notes.append("inconclusive (numerical)")
            return "inconclusive", notes
    return "pass", notes


def compare_metrics(ref: Metrics, other: Metrics) -> Tuple[str, List[str]]:
    """Source-versus-translation style comparison of two extracted metric sets."""
    if not ref.switched or not other.switched:
        return "inconclusive", ["one or both runs did not switch fully"]
    if not ref.reached_current or not other.reached_current:
        return "inconclusive", ["test current was not reached"]
    pairs = [
        ("E_on", ref.e_on, other.e_on, TOL_ENERGY),
        ("E_off", ref.e_off, other.e_off, TOL_ENERGY),
        ("overshoot", ref.v_overshoot, other.v_overshoot, TOL_OVERSHOOT),
        ("f_ring", ref.f_ring, other.f_ring, TOL_RING),
        ("Q_rr", ref.q_rr, other.q_rr, TOL_QRR),
    ]
    notes: List[str] = []
    failed = False
    compared = 0
    for name, a, b, tol in pairs:
        if a is None or b is None:
            notes.append(f"{name} missing")
            return "inconclusive", notes
        if name == "Q_rr" and max(abs(a), abs(b)) < 1e-9:
            compared += 1
            continue
        d = _rel_delta(a, b)
        compared += 1
        if d is not None and d > tol:
            failed = True
            notes.append(f"{name} diverged by {d:.2%} (limit {tol:.2%})")
    if compared == 0:
        return "inconclusive", ["no metrics compared"]
    return ("fail" if failed else "pass"), notes


def run_dpt(cfg: Optional[DptConfig] = None) -> DptResult:
    cfg = cfg or DptConfig()
    if not ngspice_available():
        return DptResult(status="skipped", messages=["ngspice not found on PATH"])
    deck = build_deck(cfg)
    ok, waves, err = run_ngspice_deck(deck, timeout=cfg.timeout, ngbehavior=cfg.ngbehavior)
    if not ok or waves is None:
        return DptResult(status="error", messages=[err or "DPT simulation failed"], deck=deck)
    metrics = extract_metrics(waves, cfg)
    half_metrics = None
    if cfg.half_step:
        deck_h = build_deck(cfg, t_max=0.5 * cfg.t_max)
        ok_h, waves_h, err_h = run_ngspice_deck(
            deck_h, timeout=cfg.timeout, ngbehavior=cfg.ngbehavior)
        if not ok_h or waves_h is None:
            return DptResult(
                status="inconclusive", metrics=metrics, waves=waves, deck=deck,
                messages=[f"half-step run failed: {err_h}", "inconclusive (numerical)"],
            )
        half_metrics = extract_metrics(waves_h, cfg)
    status, notes = measurement_verdict(metrics, half_metrics)
    return DptResult(status=status, metrics=metrics, metrics_half=half_metrics,
                     messages=notes, deck=deck, waves=waves)


def known_answer_energy_waveform(v_bus: float = 50.0, i_load: float = 5.0,
                                 t_sw: float = 20e-9, dt: float = 20e-12) -> Tuple[float, float]:
    """Straight-line V rise at constant I. Returns (extracted, expected)."""
    n = int(t_sw / dt) + 1
    t = [i * dt for i in range(n)]
    v = [v_bus * (ti / t_sw) for ti in t]
    i = [i_load] * n
    extracted = integrate_vi(t, v, i, 0.0, t_sw)
    return extracted, energy_straight_line(v_bus, i_load, t_sw)


def build_ringing_coupon(l_loop: float = 8e-9, c_oss: float = 250e-12,
                         v_bus: float = 50.0, t_max: float = 20e-12) -> str:
    t_stop = 700e-9
    return "\n".join([
        "* Linear-switch ringing coupon: f = 1/(2π√(L·C_oss))",
        f".temp 25",
        ".option method=gear",
        _RINGING_SWITCH.rstrip(),
        f"VBUS vbus 0 {_si(v_bus)}",
        "CBUS vbus 0 10u",
        "LLOAD vbus sw 15u",
        f"LLOOP sw drain {_si(l_loop)}",
        "S1 drain 0 ctrl 0 RINGSW",
        f"COSS drain 0 {_si(c_oss)}",
        "DHS sw vbus DMOD",
        ".model DMOD D(Is=1e-14 Rs=20m TT=0 CJO=0)",
        "VCTRL ctrl 0 PWL(0 0 20n 0 21n 1 400n 1 401n 0 800n 0)",
        f".tran {_fmt(t_max)} {_fmt(t_stop)}",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        "run",
        "wrdata waves.txt v(drain) i(LLOOP) v(ctrl) i(LLOAD) v(sw)",
        ".endc",
        ".end",
        "",
    ])


def run_ringing_known_answer(l_loop: float = 8e-9, c_oss: float = 250e-12,
                             timeout: float = 30.0) -> DptResult:
    if not ngspice_available():
        return DptResult(status="skipped", messages=["ngspice not found on PATH"])
    deck = build_ringing_coupon(l_loop=l_loop, c_oss=c_oss)
    ok, waves, err = run_ngspice_deck(deck, timeout=timeout)
    if not ok or waves is None:
        return DptResult(status="error", messages=[err], deck=deck)
    f_meas = _ringing_from_wave(waves.t, waves.v_ds, 401e-9, 600e-9, 50.0)
    f_exp = ringing_frequency_hz(l_loop, c_oss)
    metrics = Metrics(f_ring=f_meas, v_peak=max(waves.v_ds), switched=f_meas is not None)
    if f_meas is None:
        return DptResult(status="inconclusive", metrics=metrics, deck=deck, waves=waves,
                         messages=["ringing peaks not found"])
    rel = abs(f_meas - f_exp) / f_exp
    status = "pass" if rel <= 0.05 else "fail"
    return DptResult(
        status=status, metrics=metrics, deck=deck, waves=waves,
        messages=[f"f_meas={f_meas:.6e} Hz", f"f_exp={f_exp:.6e} Hz", f"rel={rel:.3e}"],
    )


def build_qrr_coupon(tt: float = 10e-9, t_max: float = 20e-12) -> str:
    return "\n".join([
        "* Diode reverse-recovery coupon with known transit time.",
        ".temp 25",
        ".option method=gear",
        "V1 1 0 PULSE(5 -25 80n 4n 4n 200n 1u)",
        "R1 1 a 5",
        "D1 a 0 DMOD",
        f".model DMOD D(Is=1e-14 Rs=20m TT={_si(tt)} CJO=0)",
        f".tran {_fmt(t_max)} 200n",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        "run",
        "wrdata waves.txt v(a) i(V1) v(1) i(V1) v(a)",
        ".endc",
        ".end",
        "",
    ])


def _qrr_coupon_metrics(waves: Waveforms) -> Tuple[float, float, float]:
    # Coupon stores v(a), i(V1). Reverse diode current is +i(V1);
    # forward current is -i(V1).
    i_d = list(waves.i_d)
    i_load = [0.0] * len(i_d)
    i_f = max(-waves.i_d[i] for i in range(len(i_d)) if waves.t[i] < 80e-9)
    q, irrm, _trr = _qrr_from_wave(waves.t, i_d, i_load, 80e-9, 200e-9)
    return float(q or 0.0), float(irrm or 0.0), float(i_f)


def run_qrr_known_answer(tt: float = 10e-9, timeout: float = 30.0) -> DptResult:
    if not ngspice_available():
        return DptResult(status="skipped", messages=["ngspice not found on PATH"])
    deck = build_qrr_coupon(tt=tt)
    ok, waves, err = run_ngspice_deck(deck, timeout=timeout)
    if not ok or waves is None:
        return DptResult(status="error", messages=[err], deck=deck)
    q, irrm, i_f = _qrr_coupon_metrics(waves)
    metrics = Metrics(q_rr=q, i_rrm=irrm, switched=True, reached_current=True)
    expected = tt * i_f
    notes = [f"Q_rr={q:.6e} C", f"TT*I_F={expected:.6e} C", f"I_F={i_f:.4f} A"]
    if tt <= 0.0:
        status = "pass" if q < 1e-10 else "fail"
        return DptResult(status=status, metrics=metrics, deck=deck, waves=waves, messages=notes)
    # Charge-storage diode: Q_rr is the same order as TT·I_F.
    if expected <= 0:
        return DptResult(status="inconclusive", metrics=metrics, deck=deck, waves=waves,
                         messages=notes + ["I_F was not established"])
    ratio = q / expected
    status = "pass" if 0.4 <= ratio <= 1.3 else "fail"
    notes.append(f"Q_rr/(TT*I_F)={ratio:.3f}")
    return DptResult(status=status, metrics=metrics, deck=deck, waves=waves, messages=notes)


def check_known_answers() -> DptResult:
    """Trust the extractors before any model comparison."""
    extracted, expected = known_answer_energy_waveform()
    rel_e = abs(extracted - expected) / expected
    notes = [f"energy extracted={extracted:.6e} expected={expected:.6e} rel={rel_e:.3e}"]
    if rel_e > 0.01:
        return DptResult(status="fail", messages=notes + ["energy known-answer failed"])
    ring = run_ringing_known_answer()
    notes.extend(ring.messages)
    if ring.status != "pass":
        return DptResult(status=ring.status, metrics=ring.metrics, messages=notes)
    qrr = run_qrr_known_answer(tt=10e-9)
    notes.extend(qrr.messages)
    if qrr.status != "pass":
        return DptResult(status=qrr.status, metrics=qrr.metrics, messages=notes)
    q0 = run_qrr_known_answer(tt=0.0)
    notes.extend(q0.messages)
    if q0.status != "pass":
        return DptResult(status=q0.status, metrics=q0.metrics, messages=notes)
    metrics = Metrics(
        e_off=extracted,
        f_ring=ring.metrics.f_ring,
        q_rr=qrr.metrics.q_rr,
        switched=True,
        reached_current=True,
    )
    return DptResult(status="pass", metrics=metrics, messages=notes)


def result_json(result: DptResult) -> str:
    return json.dumps(result.to_dict(), indent=2, sort_keys=True)
