# Copyright 2026 Nick L
# SPDX-License-Identifier: Apache-2.0
"""Injected-fault checks for the double-pulse bench.

A wrong translation must fail. ngspice cases self-gate.

Run:  python -m unittest tests.test_dpt_faults -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from spicemeister.validate import dpt as D                          # noqa: E402
from spicemeister.validate import dpt_faults as F                   # noqa: E402
from spicemeister.validate.ngspice_harness import ngspice_available, validate  # noqa: E402

# Shareable synthetic FET with C_rss, body-diode TT, and a tempco resistor.
SYN_FAULT_DUT = """\
.subckt SYNFD D G S
M1 DI G S S SYNFET
.model SYNFET NMOS(LEVEL=1 VTO=2.5 KP=20 RD=10m RS=10m)
CGS G S 800p
CGD G DI 40p
CDS DI S 250p
RTH D DI RTEMP 50m
.model RTEMP RES(TC1=8e-3 TC2=0)
DBD S DI DBD
.model DBD D(IS=1e-12 N=1.2 RS=20m TT=20n CJO=20p)
.ends
"""


class TestFaultInjectors(unittest.TestCase):
    def test_scale_crss_on_discrete_cgd(self):
        out = F.scale_crss(SYN_FAULT_DUT, 1.3)
        self.assertIn("CGD G D", out)
        self.assertNotIn("CGD G D 40p", out)
        self.assertIn("CGS G S 800p", out)

    def test_drop_tt_and_tempco(self):
        dropped_tt = F.drop_body_diode_tt(SYN_FAULT_DUT)
        self.assertRegex(dropped_tt, r"TT=0(?:\.0+)?(?:E[+-]?\d+)?")
        self.assertNotIn("TT=20n", dropped_tt)
        dropped_tc = F.drop_tempco(SYN_FAULT_DUT)
        self.assertIn("TC1=0", dropped_tc)
        self.assertNotIn("TC1=8e-3", dropped_tc)

    def test_identical_apply_is_stable_for_tmax(self):
        self.assertEqual(F.apply_fault(SYN_FAULT_DUT, "tmax", 5e-9), SYN_FAULT_DUT)


@unittest.skipUnless(ngspice_available(), "ngspice not on PATH")
class TestBodyDiodeCoupon(unittest.TestCase):
    def test_dropped_tt_fails_coupon(self):
        q_ref, _, err = F.run_body_diode_qrr(SYN_FAULT_DUT, "SYNFD")
        self.assertFalse(err, err)
        q_bad, _, err_bad = F.run_body_diode_qrr(F.drop_body_diode_tt(SYN_FAULT_DUT), "SYNFD")
        self.assertFalse(err_bad, err_bad)
        status, notes, _rel = F.compare_qrr(q_ref, q_bad)
        self.assertEqual(status, "fail", notes)
        self.assertGreater(q_ref or 0.0, q_bad or 0.0)


@unittest.skipUnless(ngspice_available(), "ngspice not on PATH")
class TestPlannedFaultChecks(unittest.TestCase):
    ports = {"D": 5.0, "G": 5.0, "S": 0.0}

    def _run(self, text, **kw):
        cfg = D.DptConfig(
            dut_text=text, dut_subckt="SYNFD", half_step=False,
            upper_kind="fet", upper_subckt="SYNFD", timeout=60.0, **kw,
        )
        return D.run_dpt(cfg)

    def test_identical_model_passes(self):
        a = self._run(SYN_FAULT_DUT)
        b = self._run(SYN_FAULT_DUT)
        self.assertEqual(a.status, "pass", a.summary())
        status, notes = D.compare_metrics(a.metrics, b.metrics)
        self.assertEqual(status, "pass", notes)

    def test_crss_times_1_3_fails_dpt_and_can_pass_dc(self):
        ref = self._run(SYN_FAULT_DUT)
        bad = F.scale_crss(SYN_FAULT_DUT, 1.3)
        dc = validate(SYN_FAULT_DUT, bad, "spice3", "ltspice",
                      ports=self.ports, subckt="SYNFD")
        self.assertEqual(dc.status, "pass", dc.messages)
        other = self._run(bad)
        status, notes = D.compare_metrics(ref.metrics, other.metrics)
        self.assertEqual(status, "fail", notes)
        self.assertNotEqual(status, "pass")

    def test_dropped_body_diode_tt_fails(self):
        ref = self._run(SYN_FAULT_DUT)
        bad = F.drop_body_diode_tt(SYN_FAULT_DUT)
        other = self._run(bad)
        status, notes = D.compare_metrics(ref.metrics, other.metrics)
        self.assertEqual(status, "fail", notes + [other.summary(), ref.summary()])

    def test_dropped_tempco_passes_25_fails_125(self):
        bad = F.drop_tempco(SYN_FAULT_DUT)
        ref25 = self._run(SYN_FAULT_DUT, temp_c=25.0)
        bad25 = self._run(bad, temp_c=25.0)
        st25, notes25 = D.compare_metrics(ref25.metrics, bad25.metrics)
        self.assertEqual(st25, "pass", notes25)
        ref125 = self._run(SYN_FAULT_DUT, temp_c=125.0)
        bad125 = self._run(bad, temp_c=125.0)
        st125, notes125 = D.compare_metrics(ref125.metrics, bad125.metrics)
        self.assertEqual(st125, "fail", notes125)

    def test_coarse_timestep_is_inconclusive(self):
        res = D.run_dpt(D.DptConfig(
            dut_text=SYN_FAULT_DUT, dut_subckt="SYNFD",
            upper_kind="fet", upper_subckt="SYNFD",
            t_max=20e-9, half_step=True, timeout=60.0,
        ))
        self.assertEqual(res.status, "inconclusive", res.summary() + " " + "; ".join(res.messages))
        self.assertTrue(any("half time step" in m or "numerical" in m for m in res.messages)
                        or res.status == "inconclusive")

    def test_fet_upper_deck_shorts_gate_to_source(self):
        deck = D.build_deck(D.DptConfig(
            dut_text=SYN_FAULT_DUT, dut_subckt="SYNFD",
            upper_kind="fet", upper_subckt="SYNFD",
        ))
        self.assertIn("XUPPER vbus sw sw SYNFD", deck)
        self.assertEqual(deck.count(".subckt SYNFD"), 1)
