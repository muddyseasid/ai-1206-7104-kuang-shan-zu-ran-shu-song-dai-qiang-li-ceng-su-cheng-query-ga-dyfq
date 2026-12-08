"""Unit tests for belt_rank_cal shifted LogSumExp, Decimal parity, ECE, and OOD gate."""

from __future__ import annotations

import math
import unittest

from conveyor_belt_query.belt_rank_cal import (
    BeltRankCalibrator,
    CalibrationInputError,
    compute_ece,
    decimal_reference_softmax_lse,
    stable_log_sum_exp,
    stable_softmax,
)


class TestBeltRankCal(unittest.TestCase):
    def setUp(self) -> None:
        self.calibrator = BeltRankCalibrator(temperature=1.15, ood_energy_threshold=-1.2)

    def test_extreme_logits_parity_and_ood_rejection(self) -> None:
        logits = [500.0, 498.5, -500.0]
        probs, lse = stable_softmax(logits, temperature=0.5)
        ref_probs, ref_lse, ref_energy = decimal_reference_softmax_lse(logits, temperature=0.5)

        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertLess(abs(lse - ref_lse), 1e-6)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)

        ood_res = self.calibrator.calibrate_and_rank(
            [("N1", "咖啡机密封圈", -12.0), ("N2", "蓝牙耳机", -14.5), ("N3", "无关词", -18.0)]
        )
        self.assertTrue(ood_res.is_ood)
        self.assertGreater(ood_res.helmholtz_free_energy, ood_res.ood_energy_threshold)
        self.assertIn("OOD_HELMHOLTZ_FREE_ENERGY_EXCEEDED", ood_res.reason_codes)

        id_res = self.calibrator.calibrate_and_rank(
            [("B1", "6层NN200 MT914", 4.5), ("B2", "6层EP200 MT914", 1.2)]
        )
        self.assertFalse(id_res.is_ood)
        self.assertLess(abs(id_res.helmholtz_free_energy - (-1.15 * id_res.log_sum_exp)), 1e-9)
        self.assertIsInstance(ref_energy, float)

    def test_negative_extreme_underflow_guarded(self) -> None:
        logits = [-500.0, -502.0, -510.0]
        probs, lse = stable_softmax(logits, temperature=0.25)
        ref_probs, ref_lse, _ = decimal_reference_softmax_lse(logits, temperature=0.25)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertLess(abs(lse - ref_lse), 1e-6)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)

    def test_temperature_fitting_reduces_overconfident_ece(self) -> None:
        # Overconfident logits that benefit from temperature scaling T > 1.
        logits_batch = [
            [4.0, 2.2, 0.5],
            [4.2, 2.5, 0.2],
            [3.8, 2.6, 0.1],
            [4.1, 2.3, 0.4],
            [3.9, 2.4, 0.3],
            [4.3, 2.0, 0.6],
        ]
        # Half of predictions match index 0, half match index 1 -> true accuracy 0.5 while T=1 conf ~ 0.85.
        true_indices = [0, 1, 0, 1, 0, 1]
        report = self.calibrator.fit_temperature_grid(logits_batch, true_indices, num_bins=5)
        self.assertGreater(report.fitted_temperature, 1.5)
        self.assertLess(report.calibrated_ece, report.uncalibrated_ece)

    def test_compute_ece_handles_empty_bins_safely(self) -> None:
        ece = compute_ece([0.9, 0.92, 0.12], [1, 1, 0], num_bins=10)
        self.assertGreaterEqual(ece, 0.0)
        self.assertEqual(compute_ece([], [], num_bins=5), 0.0)

    def test_invalid_inputs_raise_calibration_error(self) -> None:
        with self.assertRaises(CalibrationInputError):
            stable_log_sum_exp([])
        with self.assertRaises(CalibrationInputError):
            stable_softmax([1.0, float("nan")], temperature=1.0)
        with self.assertRaises(CalibrationInputError):
            stable_softmax([1.0, 2.0], temperature=0.0)
        with self.assertRaises(CalibrationInputError):
            self.calibrator.calibrate_and_rank([])

    def test_ranking_orders_by_calibrated_prob_and_tie_breaks_deterministically(self) -> None:
        res = self.calibrator.calibrate_and_rank(
            [("SKU-B", "b", 3.0), ("SKU-A", "a", 3.0), ("SKU-C", "c", 1.0)]
        )
        self.assertEqual([c.candidate_id for c in res.candidates], ["SKU-A", "SKU-B", "SKU-C"])
        self.assertEqual([c.rank for c in res.candidates], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
