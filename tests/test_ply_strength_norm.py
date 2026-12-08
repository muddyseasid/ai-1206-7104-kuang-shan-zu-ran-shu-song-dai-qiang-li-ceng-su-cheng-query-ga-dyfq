"""Unit tests for ply_strength_norm conveyor belt specification normalizer."""

from __future__ import annotations

import unittest

from conveyor_belt_query.belt_term_lexer import BeltTermLexer
from conveyor_belt_query.ply_strength_norm import (
    CARCASS_FABRIC_EP,
    CARCASS_FABRIC_NN,
    CARCASS_PVC_SOLID,
    CARCASS_PVG_SOLID,
    CARCASS_STEEL_CORD,
    GRADE_GB_ORDINARY,
    GRADE_HEAT_T3,
    GRADE_MT668,
    GRADE_MT914,
    GRADE_PVG,
    BeltSpecParseError,
    PlyStrengthNormalizer,
)


class TestPlyStrengthNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = BeltTermLexer()
        self.normalizer = PlyStrengthNormalizer()

    def test_steel_cord_st2500_with_explicit_cover_and_mt668(self) -> None:
        lexed = self.lexer.lex("ST\u200b2500 钢丝带 上8下6 MT668")
        spec = self.normalizer.normalize(lexed)
        self.assertEqual(spec.carcass_type, CARCASS_STEEL_CORD)
        self.assertEqual(spec.ply_count, 1)
        self.assertEqual(spec.tensile_strength_n_mm, 2500.0)
        self.assertEqual(spec.cover_thickness.top_mm, 8.0)
        self.assertEqual(spec.cover_thickness.bottom_mm, 6.0)
        self.assertFalse(spec.cover_thickness.inferred)
        self.assertEqual(spec.flame_grade, GRADE_MT668)
        self.assertTrue(spec.is_flame_retardant)

    def test_nylon_fabric_6_ply_nn200_computes_total_strength(self) -> None:
        lexed = self.lexer.lex("\ufeff６层ＮＮ２００阻燃输送带 6+4㎜")
        spec = self.normalizer.normalize(lexed)
        self.assertEqual(spec.carcass_type, CARCASS_FABRIC_NN)
        self.assertEqual(spec.ply_count, 6)
        self.assertEqual(spec.single_ply_n_mm, 200.0)
        self.assertEqual(spec.tensile_strength_n_mm, 1200.0)
        self.assertEqual(spec.cover_thickness.top_mm, 6.0)
        self.assertEqual(spec.cover_thickness.bottom_mm, 4.0)
        self.assertEqual(spec.flame_grade, GRADE_MT914)

    def test_polyester_ep300_chinese_numeral_plies_and_non_fr_detection(self) -> None:
        spec = self.normalizer.normalize("五层聚酯300 丁苯普通胶 5+3")
        self.assertEqual(spec.carcass_type, CARCASS_FABRIC_EP)
        self.assertEqual(spec.ply_count, 5)
        self.assertEqual(spec.tensile_strength_n_mm, 1500.0)
        self.assertEqual(spec.flame_grade, GRADE_GB_ORDINARY)
        self.assertFalse(spec.is_flame_retardant)
        self.assertFalse(self.normalizer.is_underground_compliant_grade(spec))

    def test_solid_woven_pvg_and_pvc_grades(self) -> None:
        pvg_spec = self.normalizer.normalize("PVG整芯1400")
        self.assertEqual(pvg_spec.carcass_type, CARCASS_PVG_SOLID)
        self.assertEqual(pvg_spec.tensile_strength_n_mm, 1400.0)
        self.assertEqual(pvg_spec.flame_grade, GRADE_PVG)
        self.assertTrue(pvg_spec.cover_thickness.inferred)

        pvc_spec = self.normalizer.normalize("PVC1250 10^8")
        self.assertEqual(pvc_spec.carcass_type, CARCASS_PVC_SOLID)
        self.assertEqual(pvc_spec.surface_resistance_ohm, 1e8)

    def test_epdm_heat_resistant_t3_non_flame_retardant(self) -> None:
        spec = self.normalizer.normalize("EP300x5 三元乙丙耐热胶 T3 6+4")
        self.assertEqual(spec.carcass_type, CARCASS_FABRIC_EP)
        self.assertEqual(spec.ply_count, 5)
        self.assertEqual(spec.flame_grade, GRADE_HEAT_T3)
        self.assertFalse(spec.is_flame_retardant)

    def test_empty_spec_and_kn_unit_conversion(self) -> None:
        kn_spec = self.normalizer.normalize("1.6 kN/mm 井下阻燃")
        self.assertEqual(kn_spec.tensile_strength_n_mm, 1600.0)
        with self.assertRaises(BeltSpecParseError):
            self.normalizer.normalize("   ")


if __name__ == "__main__":
    unittest.main()
