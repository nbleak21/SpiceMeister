# Copyright 2026 Nick L
# SPDX-License-Identifier: Apache-2.0
"""Double-pulse bench tests. ngspice cases self-gate.

Run:  python -m unittest tests.test_dpt -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from spicemeister.validate import dpt as D                          # noqa: E402
from spicemeister.validate.ngspice_harness import ngspice_available  # noqa: E402


class TestDptExtractors(unittest.TestCase):
    def test_energy_straight_line_known_answer(self):
        extracted, expected = D.known_answer_energy_waveform(
            v_bus=50.0, i_load=5.0, t_sw=20e-9)
        self.assertAlmostEqual(expected, 0.5 * 50.0 * 5.0 * 20e-9)
        self.assertLess(abs(extracted - expected) / expected, 0.01)

    def test_parasitics_and_upper_device_are_inputs(self):
        cfg = D.DptConfig(
            v_bus=48.0,
            i_test=4.0,
            parasitics=D.Parasitics(
                l_loop=12e-9, l_cs=0.4e-9, l_gate=1.5e-9, r_g=3.3,
                r_shunt=8e-3, l_shunt=0.2e-9,
            ),
            upper_kind="diode",
            upper_tt=7e-9,
        )
        deck = D.build_deck(cfg)
        self.assertIn("LLOOPD", deck)
        self.assertIn("1.2e-08", deck.replace("12e-9", "1.2e-08"))
        self.assertNotIn("RDAMP", deck)
        self.assertIn("LCS", deck)
        self.assertIn("LGATE", deck)
        self.assertIn("RG gdrv", deck)
        self.assertIn("SYNUPPER", deck)
        self.assertIn("TT=7e-09", deck.replace("7e-9", "7e-09"))
        self.assertNotIn("EPC2306", deck)
        self.assertNotIn("CSD19532", deck)

    def test_ideal_upper_device_is_selectable(self):
        deck = D.build_deck(D.DptConfig(upper_kind="ideal"))
        self.assertIn("SYNIDEAL", deck)
        self.assertNotIn("SYNUPPER", deck)

    def test_loop_damper_and_fet_upper_are_inputs(self):
        cfg = D.DptConfig(
            upper_kind="fet",
            upper_subckt="SYNDUT",
            gmin=1e-10,
            cshunt=1e-14,
            parasitics=D.Parasitics(l_loop=8e-9, r_loop_damp=10.0),
        )
        deck = D.build_deck(cfg)
        self.assertIn("XUPPER vbus sw sw SYNDUT", deck)
        self.assertIn("RDAMP", deck)
        self.assertIn("gmin=1e-10", deck.replace(" ", ""))
        self.assertIn("cshunt=1e-14", deck.replace(" ", ""))
        self.assertEqual(deck.count(".subckt SYNDUT"), 1)

    def test_abstol_is_a_fixture_input(self):
        deck = D.build_deck(D.DptConfig(abstol=1e-9))
        self.assertIn("abstol=1e-09", deck.replace(" ", "").replace("1e-9", "1e-09"))
        bare = D.build_deck(D.DptConfig())
        self.assertNotIn("abstol=", bare.replace(" ", ""))

    def test_five_pin_thermal_fet_gets_tcase_drive(self):
        src = (
            ".subckt SYNTH5 D G S Tj Tcase\n"
            "M1 D G S S SYNFET\n"
            ".model SYNFET NMOS(LEVEL=1 VTO=2.5 KP=20 RD=10m RS=10m)\n"
            "Rth Tj Tcase 1k\n"
            "Rtb Tcase 0 1e12\n"
            ".ends\n"
        )
        deck = D.build_deck(D.DptConfig(
            dut_text=src, dut_subckt="SYNTH5",
            upper_kind="fet", upper_subckt="SYNTH5",
        ))
        self.assertIn("XDUT dut_d dut_g dut_s dut_Tj dut_Tcase SYNTH5", deck)
        self.assertIn("XUPPER vbus sw sw upper_Tj upper_Tcase SYNTH5", deck)
        self.assertIn("Vdut_Tcase dut_Tcase 0 25", deck)
        self.assertIn("Vupper_Tcase upper_Tcase 0 25", deck)
        self.assertNotIn("Vdut_Tj", deck)
        self.assertNotIn("Vupper_Tj", deck)

    def test_three_pin_fet_instance_stays_three_nodes(self):
        deck = D.build_deck(D.DptConfig(
            upper_kind="fet", upper_subckt="SYNDUT",
        ))
        self.assertIn("XUPPER vbus sw sw SYNDUT", deck)
        self.assertIn("XDUT dut_d dut_g dut_s SYNDUT", deck)
        self.assertNotIn("dut_Tj", deck)
        self.assertNotIn("Tcase", deck)

    def test_pspice_param_space_form_is_normalized_in_dut(self):
        src = ".subckt DUT 1 2 3\n.PARAM pwidthP 6.55\nR1 1 3 {pwidthP}\n.ends\n"
        deck = D.build_deck(D.DptConfig(dut_text=src, dut_subckt="DUT"))
        self.assertIn("pwidthP=6.55", deck.replace(" ", ""))
        self.assertNotRegex(deck, r"(?im)^\s*\.param\s+pwidthP\s+6\.55\s*$")

    def test_compare_identical_metrics_pass(self):
        m = D.Metrics(e_on=1e-6, e_off=2e-6, v_overshoot=10.0, f_ring=1e8,
                      q_rr=5e-9, switched=True, reached_current=True)
        status, _notes = D.compare_metrics(m, m)
        self.assertEqual(status, "pass")

    def test_compare_diverged_energy_fails(self):
        a = D.Metrics(e_on=1e-6, e_off=2e-6, v_overshoot=10.0, f_ring=1e8,
                      q_rr=5e-9, switched=True, reached_current=True)
        b = D.Metrics(e_on=1.2e-6, e_off=2e-6, v_overshoot=10.0, f_ring=1e8,
                      q_rr=5e-9, switched=True, reached_current=True)
        status, notes = D.compare_metrics(a, b)
        self.assertEqual(status, "fail")
        self.assertTrue(any("E_on" in n for n in notes))

    def test_unswitched_compare_is_inconclusive(self):
        a = D.Metrics(switched=False, reached_current=True)
        b = D.Metrics(switched=True, reached_current=True, e_on=1e-6, e_off=1e-6,
                      v_overshoot=1.0, f_ring=1e8, q_rr=0.0)
        status, _notes = D.compare_metrics(a, b)
        self.assertEqual(status, "inconclusive")


@unittest.skipUnless(ngspice_available(), "ngspice not on PATH")
class TestDptNgspice(unittest.TestCase):
    def test_ringing_known_answer(self):
        res = D.run_ringing_known_answer(l_loop=8e-9, c_oss=250e-12)
        self.assertEqual(res.status, "pass", res.messages)

    def test_qrr_known_answer(self):
        res = D.run_qrr_known_answer(tt=10e-9)
        self.assertEqual(res.status, "pass", res.messages)
        zero = D.run_qrr_known_answer(tt=0.0)
        self.assertEqual(zero.status, "pass", zero.messages)
        self.assertLess(zero.metrics.q_rr or 0.0, 1e-10)

    def test_qrr_scales_with_transit_time(self):
        q1 = D.run_qrr_known_answer(tt=10e-9)
        q2 = D.run_qrr_known_answer(tt=20e-9)
        self.assertEqual(q1.status, "pass", q1.messages)
        self.assertEqual(q2.status, "pass", q2.messages)
        self.assertGreater(q2.metrics.q_rr, 1.4 * q1.metrics.q_rr)

    def test_five_pin_thermal_fet_dpt_runs(self):
        src = (
            ".subckt SYNTH5 D G S Tj Tcase\n"
            "M1 D G S S SYNFET\n"
            ".model SYNFET NMOS(LEVEL=1 VTO=2.5 KP=20 RD=10m RS=10m)\n"
            "CGS G S 800p\n"
            "CGD G D 40p\n"
            "CDS D S 250p\n"
            "Rth Tj Tcase 1k\n"
            ".ends\n"
        )
        cfg = D.DptConfig(
            dut_text=src, dut_subckt="SYNTH5", half_step=False,
            upper_kind="diode", upper_tt=0.0,
        )
        res = D.run_dpt(cfg)
        self.assertEqual(res.status, "pass", res.summary() + " " + "; ".join(res.messages))
        self.assertIn("dut_Tcase", res.deck)

    def test_synthetic_dpt_extracts_metrics(self):
        cfg = D.DptConfig(half_step=True, upper_tt=0.0)
        res = D.run_dpt(cfg)
        self.assertEqual(res.status, "pass", res.summary() + " " + "; ".join(res.messages))
        m = res.metrics
        self.assertIsNotNone(m.e_on)
        self.assertIsNotNone(m.e_off)
        self.assertGreater(m.e_on, 0.0)
        self.assertGreater(m.e_off, 0.0)
        self.assertIsNotNone(m.v_overshoot)
        self.assertGreater(m.v_overshoot, 0.0)
        self.assertIsNotNone(m.f_ring)
        self.assertGreater(m.f_ring, 1e6)
        self.assertIsNotNone(m.q_rr)
        # TT=0 upper diode: recovered charge stays near zero.
        self.assertLess(m.q_rr, 5e-9)

    def test_short_pulse_is_inconclusive(self):
        cfg = D.DptConfig(t_pulse1=50e-9, half_step=False, i_test=5.0)
        res = D.run_dpt(cfg)
        self.assertEqual(res.status, "inconclusive", res.summary())

    def test_known_answer_suite(self):
        res = D.check_known_answers()
        self.assertEqual(res.status, "pass", res.messages)
