# Copyright 2026 Nick L
# SPDX-License-Identifier: Apache-2.0
"""Injected translation faults for the double-pulse checker.

A wrong translation must not pass. The planned faults are:
- C_rss scaled (default × 1.3): DC may pass, DPT must fail
- body-diode transit time dropped: DPT must fail through Q_rr / E_on
- temperature coefficient dropped: pass at 25 °C, fail at 125 °C
- time step too coarse: inconclusive (numerical)

Faulted copies are written only by the caller. Vendor cache files are not
modified.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

from . import dpt as D
from .ngspice_harness import validate

# Planned coarse step: well above the default 50 ps, inside the ringing period.
COARSE_TMAX = 5e-9

_SCI = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
_CGD_SUBCKT = re.compile(r"(?is)(\.subckt\s+cgd\b.*?\.ends(?:\s+cgd)?)")
_CGD_ELEM = re.compile(
    r"(?im)^(\s*C\S*\s+\S+\s+\S+\s+)(\S+)"
)
_TT = re.compile(r"(?i)\bTT\s*=\s*([^\s)]+)")
_TEMPCO_KEYS = ("TC1", "TC2", "UTE", "KT1", "KT2", "UA1", "UB1", "TRS1", "XTI")


def _fmt_spice(value: float) -> str:
    return f"{value:.6E}"


def _scale_token(token: str, factor: float) -> str:
    raw = token.strip()
    try:
        if raw.startswith("{") and raw.endswith("}"):
            inner = raw[1:-1]
            return "{" + f"({inner})*{factor:.12g}" + "}"
        # SPICE suffix: 40p, 2e-9, 1.5n
        m = re.fullmatch(
            r"([-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)([a-zA-Z]*)",
            raw,
        )
        if not m:
            return token
        num = float(m.group(1))
        suf = m.group(2)
        scale = {
            "": 1.0, "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
            "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15,
        }.get(suf.lower(), None)
        if scale is None:
            return token
        return _fmt_spice(num * scale * factor)
    except ValueError:
        return token


def scale_crss(text: str, factor: float = 1.3) -> str:
    """Scale reverse-transfer capacitance. C_rss is C_gd on these models."""
    if factor == 1.0:
        return text

    def scale_cgd_block(match: re.Match) -> str:
        block = match.group(1)

        def repl(num: re.Match) -> str:
            raw = num.group(0)
            try:
                value = float(raw)
            except ValueError:
                return raw
            # Capacitance table values; leave sense-C (1e-15) and bleeder R.
            if 1e-13 <= abs(value) <= 1e-8:
                return _fmt_spice(value * factor)
            return raw

        return _SCI.sub(repl, block)

    out = _CGD_SUBCKT.sub(scale_cgd_block, text)

    def scale_cgd_elem(match: re.Match) -> str:
        head, value = match.group(1), match.group(2)
        nodes = head.split()
        names = " ".join(nodes).lower()
        if "cgd" in names or "crss" in names or (
            len(nodes) >= 3 and {nodes[1].lower(), nodes[2].lower()} <= {"g", "d", "gate", "drain"}
        ):
            return head + _scale_token(value, factor)
        return match.group(0)

    return _CGD_ELEM.sub(scale_cgd_elem, out)


def set_body_diode_tt(text: str, tt: float) -> str:
    """Set every diode TT= assignment. tt=0 drops transit time."""
    if not _TT.search(text):
        return text
    return _TT.sub(f"TT={tt:.6E}", text)


def drop_body_diode_tt(text: str) -> str:
    return set_body_diode_tt(text, 0.0)


def scale_body_diode_tt(text: str, factor: float) -> str:
    def repl(match: re.Match) -> str:
        token = match.group(1)
        return "TT=" + _scale_token(token, factor)

    return _TT.sub(repl, text)


def scale_tempco(text: str, factor: float) -> str:
    """Scale temperature-coefficient assignments. factor=0 drops them."""
    out = text
    for key in _TEMPCO_KEYS:
        pat = re.compile(rf"(?i)\b{key}\s*=\s*(\{{[^}}]+\}}|[^\s)]+)")

        def repl(match: re.Match, _factor: float = factor) -> str:
            if _factor == 0.0:
                return f"{key}=0"
            return f"{key}=" + _scale_token(match.group(1), _factor)

        out = pat.sub(repl, out)
    return out


def drop_tempco(text: str) -> str:
    return scale_tempco(text, 0.0)


def apply_fault(text: str, kind: str, size: float) -> str:
    if kind == "crss":
        return scale_crss(text, size)
    if kind == "tt":
        return scale_body_diode_tt(text, size)
    if kind == "tempco":
        return scale_tempco(text, size)
    if kind == "tmax":
        return text
    raise ValueError(f"unknown fault kind: {kind}")


def _loss_error(ref: D.Metrics, other: D.Metrics) -> Dict[str, Optional[float]]:
    def rel(a: Optional[float], b: Optional[float]) -> Optional[float]:
        if a is None or b is None:
            return None
        return abs(a - b) / max(abs(a), abs(b), 1e-18)

    e_ref = None if ref.e_on is None or ref.e_off is None else ref.e_on + ref.e_off
    e_oth = None if other.e_on is None or other.e_off is None else other.e_on + other.e_off
    return {
        "e_on": rel(ref.e_on, other.e_on),
        "e_off": rel(ref.e_off, other.e_off),
        "e_total": rel(e_ref, e_oth),
        "q_rr": rel(ref.q_rr, other.q_rr),
        "overshoot": rel(ref.v_overshoot, other.v_overshoot),
        "f_ring": rel(ref.f_ring, other.f_ring),
    }


# TI high-side body-diode DPT needs gmin and a drain-loop damper to finish.
# Rg stays at the bench default; slowing the gate to 22 ohm kept the DUT
# on the Miller plateau and hid reverse recovery. The cached PSpice source
# also needs a small cshunt so TABLE Cgd internal nodes survive recovery.
FET_UPPER_GMIN = 1e-10
FET_UPPER_RDAMP = 10.0
FET_UPPER_CSHUNT = 1e-14


def _dpt_cfg(text: str, subckt: str, ngbehavior: str, **kw) -> D.DptConfig:
    cfg = D.DptConfig(
        dut_text=text,
        dut_subckt=subckt,
        ngbehavior=ngbehavior,
        timeout=kw.pop("timeout", 120.0),
        **kw,
    )
    return cfg


def highside_kwargs(subckt: str) -> Dict:
    """Fixture knobs that let a same-model high-side FET DPT finish."""
    return {
        "upper_kind": "fet",
        "upper_subckt": subckt,
        "gmin": FET_UPPER_GMIN,
        "cshunt": FET_UPPER_CSHUNT,
        "parasitics": D.Parasitics(r_loop_damp=FET_UPPER_RDAMP),
    }


def _run(text: str, subckt: str, ngbehavior: str, **kw) -> D.DptResult:
    return D.run_dpt(_dpt_cfg(text, subckt, ngbehavior, **kw))


def _dc(source: str, other: str, dialect: str, profile: str, subckt: str,
        ports: Dict[str, float], temp_c: float) -> str:
    res = validate(
        source, other, source_dialect=dialect, translated_profile=profile,
        ports=ports, timeout=60.0, subckt=subckt, temp_c=temp_c,
    )
    return res.status


@dataclass
class FaultOutcome:
    name: str
    kind: str
    size: float
    expected: str
    caught: bool
    dc_25: Optional[str] = None
    dc_125: Optional[str] = None
    dpt_25: Optional[str] = None
    dpt_125: Optional[str] = None
    dpt_notes_25: List[str] = field(default_factory=list)
    dpt_notes_125: List[str] = field(default_factory=list)
    loss_25: Dict[str, Optional[float]] = field(default_factory=dict)
    loss_125: Dict[str, Optional[float]] = field(default_factory=dict)
    measurement_status: Optional[str] = None
    messages: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return asdict(self)


def run_body_diode_qrr(text: str, subckt: str, ngbehavior: str = "",
                      timeout: float = 60.0) -> Tuple[Optional[float], Optional[float], str]:
    """Gate-source shorted body-diode reverse-recovery coupon. Returns Q_rr, I_rrm."""
    deck = "\n".join([
        "* Body-diode reverse-recovery coupon. Gate shorted to source.",
        ".temp 25",
        ".option method=gear gmin=1e-10",
        D.normalize_pspice_params(text).rstrip(),
        f"XDUT d 0 0 {subckt}",
        "VPULSE n 0 PULSE(0 -10 50n 5n 5n 80n 400n)",
        "R1 n d 2",
        ".tran 20p 250n",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        "run",
        "wrdata waves.txt v(d) i(VPULSE) v(d) i(VPULSE) v(d)",
        ".endc",
        ".end",
        "",
    ])
    ok, waves, err = D.run_ngspice_deck(deck, timeout=timeout, ngbehavior=ngbehavior)
    if not ok or waves is None:
        return None, None, err or "body-diode coupon failed"
    q, irrm, _trr = D._qrr_from_wave(
        waves.t, [-x for x in waves.i_d], [0.0] * len(waves.t), 130e-9, 200e-9)
    return q, irrm, ""


def compare_qrr(ref_q: Optional[float], other_q: Optional[float]) -> Tuple[str, List[str], Optional[float]]:
    if ref_q is None or other_q is None:
        return "error", ["body-diode Q_rr missing"], None
    rel = abs(ref_q - other_q) / max(abs(ref_q), abs(other_q), 1e-18)
    if rel > D.TOL_QRR:
        return "fail", [f"Q_rr diverged by {rel:.2%} (limit {D.TOL_QRR:.2%})"], rel
    return "pass", [], rel


def _compare_run(ref: D.DptResult, other: D.DptResult) -> Tuple[str, List[str], Dict]:
    if ref.status == "error" or other.status == "error":
        return "error", list(ref.messages) + list(other.messages), {}
    status, notes = D.compare_metrics(ref.metrics, other.metrics)
    # A translation check fails if either leg is inconclusive? Keep compare
    # verdict; also surface a non-pass measurement as not a pass.
    if other.status == "inconclusive" and status == "pass":
        status = "inconclusive"
        notes = list(other.messages) + notes
    if other.status not in ("pass", "inconclusive") and status == "pass":
        status = other.status
        notes = list(other.messages)
    return status, notes, _loss_error(ref.metrics, other.metrics)


def check_planned_faults(
    model_text: str,
    subckt: str,
    *,
    source_text: Optional[str] = None,
    ngbehavior: str = "",
    source_ngbehavior: str = "",
    dialect: str = "spice3",
    profile: str = "ltspice",
    ports: Optional[Dict[str, float]] = None,
    upper_fet: bool = False,
    half_step: bool = False,
    coarse_tmax: float = COARSE_TMAX,
) -> List[FaultOutcome]:
    """Run the four planned injected-fault checks on one model library."""
    ports = ports or {"1": 10.0, "2": 10.0, "3": 0.0, "D": 10.0, "G": 10.0, "S": 0.0}
    src = source_text if source_text is not None else model_text
    # Bench-default DPT (synthetic upper diode) for C_rss, tempco, and timestep.
    # Body-diode TT uses the DPT Q_rr metric when a same-model high-side FET
    # is requested; otherwise the gate-shorted recovery coupon is the fallback.
    upper_kw = {}
    if upper_fet:
        upper_kw = highside_kwargs(subckt)

    ref_25 = _run(model_text, subckt, ngbehavior, temp_c=25.0, half_step=half_step, **upper_kw)
    outcomes: List[FaultOutcome] = []

    # Identical model must pass.
    same = _run(model_text, subckt, ngbehavior, temp_c=25.0, half_step=half_step, **upper_kw)
    st, notes, loss = _compare_run(ref_25, same)
    outcomes.append(FaultOutcome(
        name="identical", kind="none", size=1.0, expected="pass",
        caught=(st == "pass"), dpt_25=st, dpt_notes_25=notes, loss_25=loss,
        measurement_status=same.status,
    ))

    # C_rss × 1.3
    faulted = scale_crss(model_text, 1.3)
    dc = _dc(src, faulted, dialect, profile, subckt, ports, 25.0)
    run = _run(faulted, subckt, ngbehavior, temp_c=25.0, half_step=half_step, **upper_kw)
    st, notes, loss = _compare_run(ref_25, run)
    outcomes.append(FaultOutcome(
        name="crss_x1.3", kind="crss", size=1.3, expected="fail",
        caught=(st == "fail"), dc_25=dc, dpt_25=st, dpt_notes_25=notes,
        loss_25=loss, measurement_status=run.status,
        messages=["DC should stay pass; DPT must fail"],
    ))

    # Dropped body-diode TT. Prefer the clamped-inductive DPT Q_rr metric
    # when the high-side FET fixture is in use.
    faulted = drop_body_diode_tt(model_text)
    if upper_fet:
        run = _run(faulted, subckt, ngbehavior, temp_c=25.0, half_step=half_step, **upper_kw)
        st, notes, loss = _compare_run(ref_25, run)
        q_ref, q_bad = ref_25.metrics.q_rr, run.metrics.q_rr
        outcomes.append(FaultOutcome(
            name="drop_tt", kind="tt", size=0.0, expected="fail",
            caught=(st == "fail"), dpt_25=st, dpt_notes_25=notes,
            loss_25=loss, measurement_status=run.status,
            messages=[f"DPT Q_rr ref={q_ref} faulted={q_bad}"],
        ))
    else:
        q_ref, _, err_ref = run_body_diode_qrr(model_text, subckt, ngbehavior)
        q_bad, _, err_bad = run_body_diode_qrr(faulted, subckt, ngbehavior)
        st, notes, rel = compare_qrr(q_ref, q_bad)
        if err_ref or err_bad:
            st, notes = "error", [err_ref or err_bad]
        outcomes.append(FaultOutcome(
            name="drop_tt", kind="tt", size=0.0, expected="fail",
            caught=(st == "fail"), dpt_25=st, dpt_notes_25=notes,
            loss_25={"q_rr": rel, "e_on": None, "e_off": None, "e_total": None,
                     "overshoot": None, "f_ring": None},
            measurement_status=st,
            messages=[f"coupon Q_rr ref={q_ref} faulted={q_bad}"],
        ))

    # Dropped temperature coefficient: pass at 25 °C, fail at 125 °C.
    faulted = drop_tempco(model_text)
    dc25 = _dc(src, faulted, dialect, profile, subckt, ports, 25.0)
    dc125 = _dc(src, faulted, dialect, profile, subckt, ports, 125.0)
    run25 = _run(faulted, subckt, ngbehavior, temp_c=25.0, half_step=half_step, **upper_kw)
    ref_125 = _run(model_text, subckt, ngbehavior, temp_c=125.0, half_step=half_step, **upper_kw)
    run125 = _run(faulted, subckt, ngbehavior, temp_c=125.0, half_step=half_step, **upper_kw)
    st25, notes25, loss25 = _compare_run(ref_25, run25)
    st125, notes125, loss125 = _compare_run(ref_125, run125)
    caught = st25 == "pass" and st125 == "fail"
    outcomes.append(FaultOutcome(
        name="drop_tempco", kind="tempco", size=0.0, expected="fail",
        caught=caught, dc_25=dc25, dc_125=dc125, dpt_25=st25, dpt_125=st125,
        dpt_notes_25=notes25, dpt_notes_125=notes125, loss_25=loss25,
        loss_125=loss125, measurement_status=run125.status,
        messages=["pass at 25 C and fail at 125 C counts as caught"],
    ))

    # Coarse time step: measurement must be inconclusive (numerical).
    coarse = _run(
        model_text, subckt, ngbehavior, temp_c=25.0, half_step=True,
        t_max=coarse_tmax, **upper_kw,
    )
    caught = coarse.status == "inconclusive"
    outcomes.append(FaultOutcome(
        name="coarse_tmax", kind="tmax", size=coarse_tmax, expected="inconclusive",
        caught=caught, dpt_25=coarse.status, dpt_notes_25=list(coarse.messages),
        measurement_status=coarse.status, loss_25=_loss_error(ref_25.metrics, coarse.metrics),
    ))
    _ = source_ngbehavior
    return outcomes


SWEEP_CRSS = (1.0, 1.05, 1.1, 1.2, 1.3, 1.5, 2.0)
SWEEP_TT = (1.0, 0.5, 0.25, 0.0)
SWEEP_TEMPCO = (1.0, 0.5, 0.0)
SWEEP_TMAX = (50e-12, 200e-12, 1e-9, 2e-9, 5e-9, 10e-9, 20e-9)


def run_fault_sweep(
    model_text: str,
    subckt: str,
    out_dir: str,
    *,
    source_text: Optional[str] = None,
    ngbehavior: str = "",
    dialect: str = "spice3",
    profile: str = "ltspice",
    ports: Optional[Dict[str, float]] = None,
    half_step: bool = False,
) -> Dict:
    """Small fault-size sweep. Writes JSON under out_dir; no vendor text."""
    os.makedirs(out_dir, exist_ok=True)
    ports = ports or {"1": 10.0, "2": 10.0, "3": 0.0}
    src = source_text if source_text is not None else model_text

    planned = check_planned_faults(
        model_text, subckt, source_text=src, ngbehavior=ngbehavior,
        dialect=dialect, profile=profile, ports=ports, upper_fet=False,
        half_step=half_step,
    )

    with open(os.path.join(out_dir, "planned.json"), "w", encoding="utf-8") as fh:
        json.dump([p.to_dict() for p in planned], fh, indent=2, sort_keys=True)
        fh.write("\n")

    ref_25 = _run(model_text, subckt, ngbehavior, temp_c=25.0, half_step=half_step)
    ref_125 = _run(model_text, subckt, ngbehavior, temp_c=125.0, half_step=half_step)
    q_ref, _, _ = run_body_diode_qrr(model_text, subckt, ngbehavior)

    rows: List[Dict] = []

    def add_row(kind: str, size: float, ref: D.DptResult, text: str, temp_c: float,
                dc: Optional[str], tmax: Optional[float] = None, half: bool = False):
        kw = {"temp_c": temp_c, "half_step": half}
        if tmax is not None:
            kw["t_max"] = tmax
            kw["half_step"] = True
        if kind == "tt":
            q, irrm, err = run_body_diode_qrr(text, subckt, ngbehavior)
            status, notes, rel = compare_qrr(q_ref, q)
            if err:
                status, notes, rel = "error", [err], None
            rows.append({
                "kind": kind, "size": size, "temp_c": temp_c, "dc": dc,
                "dpt": status, "measurement": status, "notes": notes,
                "loss": {"q_rr": rel}, "e_on": None, "e_off": None, "q_rr": q,
                "i_rrm": irrm,
            })
            return
        run = _run(text, subckt, ngbehavior, **kw)
        if kind == "tmax":
            status = run.status
            notes = list(run.messages)
            loss = _loss_error(ref.metrics, run.metrics)
        else:
            status, notes, loss = _compare_run(ref, run)
        rows.append({
            "kind": kind,
            "size": size,
            "temp_c": temp_c,
            "dc": dc,
            "dpt": status,
            "measurement": run.status,
            "notes": notes,
            "loss": loss,
            "e_on": run.metrics.e_on,
            "e_off": run.metrics.e_off,
            "q_rr": run.metrics.q_rr,
        })

    for size in SWEEP_CRSS:
        text = scale_crss(model_text, size)
        dc = _dc(src, text, dialect, profile, subckt, ports, 25.0)
        add_row("crss", size, ref_25, text, 25.0, dc)

    for size in SWEEP_TT:
        text = scale_body_diode_tt(model_text, size)
        add_row("tt", size, ref_25, text, 25.0, None)

    for size in SWEEP_TEMPCO:
        text = scale_tempco(model_text, size)
        dc25 = _dc(src, text, dialect, profile, subckt, ports, 25.0)
        dc125 = _dc(src, text, dialect, profile, subckt, ports, 125.0)
        add_row("tempco", size, ref_25, text, 25.0, dc25)
        add_row("tempco", size, ref_125, text, 125.0, dc125)

    for size in SWEEP_TMAX:
        add_row("tmax", size, ref_25, model_text, 25.0, None, tmax=size, half=True)

    payload = {
        "subckt": subckt,
        "planned": [p.to_dict() for p in planned],
        "sweep": rows,
    }
    with open(os.path.join(out_dir, "sweep.json"), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    with open(os.path.join(out_dir, "planned.json"), "w", encoding="utf-8") as fh:
        json.dump([p.to_dict() for p in planned], fh, indent=2, sort_keys=True)
        fh.write("\n")
    return payload
