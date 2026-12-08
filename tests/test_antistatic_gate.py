"""Unit tests for antistatic_gate UTC half-open policy windows and safety blocking."""

from __future__ import annotations

import unittest

from conveyor_belt_query.antistatic_gate import (
    ACTION_ALLOW,
    ACTION_BLOCK,
    ACTION_DOWNGRADE_REJECTED,
    AntistaticSafetyGate,
    PolicyWindowTimestampError,
    SafetyPolicyWindow,
)
from conveyor_belt_query.ply_strength_norm import PlyStrengthNormalizer


class TestAntistaticGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = AntistaticSafetyGate()
        self.normalizer = PlyStrengthNormalizer()
        self.base_windows = [
            SafetyPolicyWindow(
                window_id="WIN-UG-H1",
                mine_domain="underground_gassy",
                rule_code="UG_FR_H1",
                max_surface_ohm=3.0e8,
                allowed_grades=("MT914", "MT668", "PVG", "PVC"),
                start_utc="2026-06-01T00:00:00Z",
                end_utc="2026-06-15T08:00:00+08:00",  # == 2026-06-15T00:00:00Z
                edition_version=1,
                priority=100,
            ),
            SafetyPolicyWindow(
                window_id="WIN-UG-H2",
                mine_domain="underground_gassy",
                rule_code="UG_FR_H2",
                max_surface_ohm=3.0e8,
                allowed_grades=("MT914", "MT668", "PVG", "PVC"),
                start_utc="2026-06-15T00:00:00Z",
                end_utc="2026-07-01T00:00:00Z",
                edition_version=1,
                priority=100,
            ),
        ]

    def test_blocks_non_fr_ordinary_belt_in_underground_gassy_mine(self) -> None:
        spec = self.normalizer.normalize("5层EP300聚酯帆布 丁苯普通胶 6+3")
        dec = self.gate.evaluate(
            spec=spec,
            mine_domain="underground_gassy",
            windows=self.base_windows,
            eval_timestamp="2026-06-10T12:00:00Z",
            config_hash="cfg-1",
            surface_resistance_ohm=1.0e7,
        )
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.action, ACTION_DOWNGRADE_REJECTED)
        self.assertIn("UNDERGROUND_NON_FR_BELT_BLOCKED", dec.reason_codes)

    def test_blocks_excessive_surface_resistance_over_3e8_ohm(self) -> None:
        spec = self.normalizer.normalize("6层NN200阻燃输送带 MT914 6+4")
        dec = self.gate.evaluate(
            spec=spec,
            mine_domain="underground_gassy",
            windows=self.base_windows,
            eval_timestamp="2026-06-10T12:00:00Z",
            config_hash="cfg-1",
            surface_resistance_ohm=5.0e8,
        )
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.action, ACTION_BLOCK)
        self.assertIn("SURFACE_RESISTANCE_EXCEEDS_3E8_OHM", dec.reason_codes)

    def test_half_open_utc_and_overlap_conflict_detection(self) -> None:
        # Adjacent windows [2026-06-01T00:00Z, 2026-06-15T00:00Z) and [2026-06-15T00:00Z, 2026-07-01T00:00Z) must NOT overlap.
        self.assertEqual(self.gate.detect_window_overlaps(self.base_windows), ())

        spec = self.normalizer.normalize("6层NN200 MT914 6+4")
        # Exactly at boundary 2026-06-15T08:00:00+08:00 (00:00Z), WIN-UG-H1 has ended and WIN-UG-H2 matches.
        boundary_dec = self.gate.evaluate(
            spec=spec,
            mine_domain="underground_gassy",
            windows=self.base_windows,
            eval_timestamp="2026-06-15T08:00:00+08:00",
            config_hash="cfg-adj",
            surface_resistance_ohm=4.5e7,
        )
        self.assertTrue(boundary_dec.allowed)
        self.assertEqual(boundary_dec.matched_window_id, "WIN-UG-H2")

        # Overlapping windows across mixed UTC/+08:00 must be explicitly detected.
        overlapping = [
            self.base_windows[0],
            SafetyPolicyWindow(
                window_id="WIN-UG-OVERLAP",
                mine_domain="underground_gassy",
                rule_code="UG_STRICT",
                max_surface_ohm=1.0e8,
                allowed_grades=("MT668",),
                start_utc="2026-06-10T08:00:00+08:00",
                end_utc="2026-06-20T00:00:00Z",
                edition_version=2,
                priority=200,
            ),
        ]
        ov_dec = self.gate.evaluate(
            spec=spec,
            mine_domain="underground_gassy",
            windows=overlapping,
            eval_timestamp="2026-06-12T00:00:00Z",
            config_hash="cfg-ov",
            surface_resistance_ohm=4.5e7,
        )
        self.assertEqual(len(ov_dec.conflicts), 1)
        self.assertEqual(ov_dec.conflicts[0].winning_window_id, "WIN-UG-OVERLAP")
        self.assertFalse(ov_dec.allowed)

    def test_allows_compliant_mt668_steel_cord_and_blocks_mt914_steel_cord(self) -> None:
        ok_spec = self.normalizer.normalize("ST2500 MT668 8+6")
        ok_dec = self.gate.evaluate(
            spec=ok_spec,
            mine_domain="underground_gassy",
            windows=self.base_windows,
            eval_timestamp="2026-06-10T00:00:00Z",
            config_hash="cfg-1",
            surface_resistance_ohm=2.5e7,
        )
        self.assertTrue(ok_dec.allowed)
        self.assertEqual(ok_dec.action, ACTION_ALLOW)

        bad_steel = self.normalizer.normalize("ST1600 MT914 6+4")
        bad_dec = self.gate.evaluate(
            spec=bad_steel,
            mine_domain="underground_gassy",
            windows=self.base_windows,
            eval_timestamp="2026-06-10T00:00:00Z",
            config_hash="cfg-1",
            surface_resistance_ohm=2.5e7,
        )
        self.assertFalse(bad_dec.allowed)
        self.assertIn("STEEL_CORD_REQUIRES_MT668_NOT_MT914", bad_dec.reason_codes)

    def test_rejects_naive_timestamps_without_timezone(self) -> None:
        spec = self.normalizer.normalize("PVG1000")
        with self.assertRaises(PolicyWindowTimestampError):
            self.gate.evaluate(
                spec=spec,
                mine_domain="underground_gassy",
                windows=self.base_windows,
                eval_timestamp="2026-06-10T12:00:00",
                config_hash="cfg-1",
            )

    def test_cache_invalidation_clears_compiled_windows(self) -> None:
        spec = self.normalizer.normalize("PVG1000")
        d1 = self.gate.evaluate(spec, "underground_gassy", self.base_windows, "2026-06-10T00:00:00Z", "h1")
        d2 = self.gate.evaluate(spec, "underground_gassy", self.base_windows, "2026-06-10T00:00:00Z", "h1")
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        self.gate.invalidate_cache("h2", "lexicon_rollback")
        d3 = self.gate.evaluate(spec, "underground_gassy", self.base_windows, "2026-06-10T00:00:00Z", "h2")
        self.assertFalse(d3.cache_hit)


if __name__ == "__main__":
    unittest.main()
