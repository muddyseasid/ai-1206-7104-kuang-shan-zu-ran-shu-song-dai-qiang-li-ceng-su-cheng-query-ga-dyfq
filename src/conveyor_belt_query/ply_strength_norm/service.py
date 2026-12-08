"""Parser and normalizer for steel-cord, fabric-ply, and solid-woven conveyor belt specs."""

from __future__ import annotations

import re

from conveyor_belt_query.belt_term_lexer.contracts import LexedBeltQuery
from conveyor_belt_query.ply_strength_norm.contracts import (
    CARCASS_FABRIC_CC,
    CARCASS_FABRIC_EP,
    CARCASS_FABRIC_NN,
    CARCASS_PVC_SOLID,
    CARCASS_PVG_SOLID,
    CARCASS_STEEL_CORD,
    CARCASS_UNKNOWN,
    CHINESE_NUMERAL_MAP,
    GRADE_GB_ORDINARY,
    GRADE_HEAT_T1,
    GRADE_HEAT_T2,
    GRADE_HEAT_T3,
    GRADE_HEAT_T4,
    GRADE_MT668,
    GRADE_MT914,
    GRADE_PVC,
    GRADE_PVG,
    GRADE_UNSPECIFIED,
    UNDERGROUND_FLAME_GRADES,
    BeltSpecParseError,
    CoverThickness,
    NormalizedBeltSpec,
)

_STEEL_RE = re.compile(r"\bST(?:[/-]?S)?[-_\s]?(\d{3,4})\b", re.IGNORECASE)
_STEEL_CN_RE = re.compile(r"(?:钢丝绳芯|钢丝带|钢绳芯)\s*[-_ ]?(\d{3,4})")
_FABRIC_RE = re.compile(r"\b(NN|EP|CC)[-_ ]?(\d{2,4})(?:\s*[*xX/]\s*(\d{1,2}))?\b", re.IGNORECASE)
_FABRIC_CN_RE = re.compile(r"(尼龙|锦纶|聚酯|涤锦|棉帆布)\s*(?:帆布|带)?\s*(\d{2,4})")
_SOLID_RE = re.compile(r"\b(PVG|PVC)(?:整芯)?[-_ ]?(\d{3,4})\b", re.IGNORECASE)
_SOLID_CN_RE = re.compile(r"(PVG|PVC)\s*整芯(?:阻燃带|输送带)?\s*(\d{3,4})?", re.IGNORECASE)
_PLY_DIGIT_RE = re.compile(r"(\d{1,2})\s*(?:层|P\b)", re.IGNORECASE)
_PLY_CN_RE = re.compile(r"([一二两三四五六七八九十]{1,2})\s*层")
_COVER_PAIR_RE = re.compile(r"(?:覆胶\s*)?(\d+(?:\.\d+)?)\s*\+\s*(\d+(?:\.\d+)?)\s*(?:mm)?", re.IGNORECASE)
_COVER_TB_RE = re.compile(r"上\s*(\d+(?:\.\d+)?)\s*下\s*(\d+(?:\.\d+)?)\s*(?:mm)?", re.IGNORECASE)
_KN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*kN/mm", re.IGNORECASE)
_N_MM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*N/mm", re.IGNORECASE)
_WIDTH_RE = re.compile(r"(?:带宽|B)\s*[=:]?\s*(\d{3,4})\s*(?:mm)?", re.IGNORECASE)
_RES_EXP_RE = re.compile(r"10\^(\d{1,2})")
_RES_SCI_RE = re.compile(r"(\d+(?:\.\d+)?e\d{1,2})\s*(?:Ω|ohm)?", re.IGNORECASE)
_HEAT_TIER_RE = re.compile(r"\bT([1-4])\b", re.IGNORECASE)

DEFAULT_COVER_BY_CARCASS = {
    CARCASS_STEEL_CORD: CoverThickness(6.0, 6.0, inferred=True),
    CARCASS_FABRIC_EP: CoverThickness(4.5, 1.5, inferred=True),
    CARCASS_FABRIC_NN: CoverThickness(4.5, 1.5, inferred=True),
    CARCASS_FABRIC_CC: CoverThickness(3.0, 1.5, inferred=True),
    CARCASS_PVG_SOLID: CoverThickness(2.0, 2.0, inferred=True),
    CARCASS_PVC_SOLID: CoverThickness(1.0, 1.0, inferred=True),
    CARCASS_UNKNOWN: CoverThickness(4.5, 1.5, inferred=True),
}


class PlyStrengthNormalizer:
    """Extracts and normalizes belt carcass, strength, cover gauge, and safety grades."""

    def normalize(self, query_input: str | LexedBeltQuery) -> NormalizedBeltSpec:
        """Normalize raw text or lexed query into canonical belt specifications."""
        if isinstance(query_input, LexedBeltQuery):
            raw_text = query_input.raw_query
            text = query_input.normalized_query
        elif isinstance(query_input, str):
            raw_text = query_input
            text = " ".join(query_input.split())
        else:
            raise TypeError("query_input must be str or LexedBeltQuery")

        if not text.strip():
            raise BeltSpecParseError("EMPTY_QUERY_SPEC")

        reasons: list[str] = []
        warnings: list[str] = []

        carcass_type, ply_count, single_ply, total_strength, c_reasons = self._parse_carcass(text)
        reasons.extend(c_reasons)

        explicit_kn = _KN_RE.search(text)
        explicit_n = _N_MM_RE.search(text)
        if explicit_kn and total_strength == 0.0:
            total_strength = float(explicit_kn.group(1)) * 1000.0
            single_ply = total_strength / max(ply_count, 1)
            reasons.append("STRENGTH_CONVERTED_FROM_KN_MM")
        elif explicit_n and total_strength == 0.0:
            total_strength = float(explicit_n.group(1))
            single_ply = total_strength / max(ply_count, 1)
            reasons.append("STRENGTH_PARSED_N_MM")

        cover = self._parse_cover(text, carcass_type, reasons)
        flame_grade, compound, is_fr, g_reasons = self._parse_grade_and_cover(text, carcass_type)
        reasons.extend(g_reasons)

        if carcass_type == CARCASS_STEEL_CORD and flame_grade == GRADE_MT914:
            warnings.append("STEEL_CORD_UPGRADED_CHECK_MT668")
        if total_strength > 0 and ply_count > 12:
            warnings.append("UNUSUALLY_HIGH_PLY_COUNT")

        resistance_ohm = self._parse_resistance(text)
        width_match = _WIDTH_RE.search(text)
        belt_width = int(width_match.group(1)) if width_match else None

        return NormalizedBeltSpec(
            raw_text=raw_text,
            normalized_text=text,
            carcass_type=carcass_type,
            ply_count=ply_count,
            single_ply_n_mm=round(single_ply, 2),
            tensile_strength_n_mm=round(total_strength, 2),
            cover_thickness=cover,
            flame_grade=flame_grade,
            cover_compound=compound,
            is_flame_retardant=is_fr,
            surface_resistance_ohm=resistance_ohm,
            belt_width_mm=belt_width,
            reason_codes=tuple(dict.fromkeys(reasons)),
            warnings=tuple(warnings),
        )

    def _parse_ply_hint(self, text: str) -> int | None:
        m_digit = _PLY_DIGIT_RE.search(text)
        if m_digit:
            return max(1, int(m_digit.group(1)))
        m_cn = _PLY_CN_RE.search(text)
        if m_cn:
            val = CHINESE_NUMERAL_MAP.get(m_cn.group(1))
            if val is not None:
                return val
        return None

    def _parse_carcass(self, text: str) -> tuple[str, int, float, float, list[str]]:
        reasons: list[str] = []
        m_steel = _STEEL_RE.search(text) or _STEEL_CN_RE.search(text)
        if m_steel:
            strength = float(m_steel.group(1))
            reasons.append("CARCASS_STEEL_CORD_PARSED")
            return CARCASS_STEEL_CORD, 1, strength, strength, reasons

        m_solid = _SOLID_RE.search(text)
        if m_solid:
            kind = m_solid.group(1).upper()
            strength = float(m_solid.group(2))
            carcass = CARCASS_PVG_SOLID if kind == "PVG" else CARCASS_PVC_SOLID
            reasons.append(f"CARCASS_{kind}_SOLID_PARSED")
            return carcass, 1, strength, strength, reasons

        m_solid_cn = _SOLID_CN_RE.search(text)
        if m_solid_cn:
            kind = m_solid_cn.group(1).upper()
            strength = float(m_solid_cn.group(2)) if m_solid_cn.group(2) else 1000.0
            carcass = CARCASS_PVG_SOLID if kind == "PVG" else CARCASS_PVC_SOLID
            reasons.append(f"CARCASS_{kind}_SOLID_CN_PARSED")
            return carcass, 1, strength, strength, reasons

        m_fab = _FABRIC_RE.search(text)
        if m_fab:
            code = m_fab.group(1).upper()
            single_ply = float(m_fab.group(2))
            ply_count = int(m_fab.group(3)) if m_fab.group(3) else (self._parse_ply_hint(text) or 4)
            carcass_map = {
                "NN": CARCASS_FABRIC_NN,
                "EP": CARCASS_FABRIC_EP,
                "CC": CARCASS_FABRIC_CC,
            }
            reasons.append(f"CARCASS_FABRIC_{code}_PARSED")
            return carcass_map[code], ply_count, single_ply, single_ply * ply_count, reasons

        m_fab_cn = _FABRIC_CN_RE.search(text)
        if m_fab_cn:
            cn_kind = m_fab_cn.group(1)
            single_ply = float(m_fab_cn.group(2))
            ply_count = self._parse_ply_hint(text) or 4
            if cn_kind in ("尼龙", "锦纶"):
                carcass = CARCASS_FABRIC_NN
            elif cn_kind in ("聚酯", "涤锦"):
                carcass = CARCASS_FABRIC_EP
            else:
                carcass = CARCASS_FABRIC_CC
            reasons.append("CARCASS_FABRIC_CN_PARSED")
            return carcass, ply_count, single_ply, single_ply * ply_count, reasons

        ply_only = self._parse_ply_hint(text) or 1
        reasons.append("CARCASS_UNSPECIFIED")
        return CARCASS_UNKNOWN, ply_only, 0.0, 0.0, reasons

    def _parse_cover(self, text: str, carcass_type: str, reasons: list[str]) -> CoverThickness:
        m_pair = _COVER_PAIR_RE.search(text)
        if m_pair:
            top = float(m_pair.group(1))
            bottom = float(m_pair.group(2))
            reasons.append("COVER_GAUGE_EXPLICIT")
            return CoverThickness(top, bottom, inferred=False)

        m_tb = _COVER_TB_RE.search(text)
        if m_tb:
            top = float(m_tb.group(1))
            bottom = float(m_tb.group(2))
            reasons.append("COVER_GAUGE_TB_EXPLICIT")
            return CoverThickness(top, bottom, inferred=False)

        reasons.append("COVER_GAUGE_INFERRED_DEFAULT")
        return DEFAULT_COVER_BY_CARCASS.get(carcass_type, DEFAULT_COVER_BY_CARCASS[CARCASS_UNKNOWN])

    def _parse_grade_and_cover(
        self, text: str, carcass_type: str
    ) -> tuple[str, str, bool | None, list[str]]:
        upper = text.upper()
        reasons: list[str] = []

        if "非阻燃" in text or "普通胶" in text or "普通型" in text or "丁苯" in text or "SBR" in upper:
            reasons.append("NON_FLAME_RETARDANT_DETECTED")
            return GRADE_GB_ORDINARY, "SBR普通非阻燃覆胶", False, reasons

        if "三元乙丙" in text or "EPDM" in upper or "耐高温" in text or "耐热" in text:
            if "阻燃" not in text and "MT914" not in upper and "MT668" not in upper:
                tier_m = _HEAT_TIER_RE.search(text)
                tier = tier_m.group(1) if tier_m else "3"
                grade_map = {"1": GRADE_HEAT_T1, "2": GRADE_HEAT_T2, "3": GRADE_HEAT_T3, "4": GRADE_HEAT_T4}
                reasons.append("HEAT_RESISTANT_NON_FR_DETECTED")
                return grade_map[tier], "EPDM耐高温覆胶", False, reasons

        if "MT668" in upper or "MT/T668" in upper or "MT/T 668" in upper or "ST/S" in upper:
            reasons.append("GRADE_MT668_EXPLICIT")
            return GRADE_MT668, "CR/SBR矿用钢绳芯阻燃覆胶", True, reasons

        if "MT914" in upper or "MT/T914" in upper or "MT/T 914" in upper:
            reasons.append("GRADE_MT914_EXPLICIT")
            return GRADE_MT914, "CR氯丁阻燃抗静电覆胶", True, reasons

        if carcass_type == CARCASS_PVG_SOLID:
            reasons.append("GRADE_PVG_FROM_CARCASS")
            return GRADE_PVG, "PVG双面覆盖阻燃覆胶", True, reasons

        if carcass_type == CARCASS_PVC_SOLID:
            reasons.append("GRADE_PVC_FROM_CARCASS")
            return GRADE_PVC, "PVC阻燃抗静电覆胶", True, reasons

        if "氯丁" in text or "CR" in upper or "阻燃" in text or "抗静电" in text or "井下" in text:
            if carcass_type == CARCASS_STEEL_CORD:
                reasons.append("GRADE_MT668_INFERRED_UNDERGROUND")
                return GRADE_MT668, "ST/S阻燃钢丝绳芯覆胶", True, reasons
            reasons.append("GRADE_MT914_INFERRED_UNDERGROUND")
            return GRADE_MT914, "CR氯丁阻燃抗静电覆胶", True, reasons

        if carcass_type == CARCASS_STEEL_CORD:
            reasons.append("GRADE_UNSPECIFIED_STEEL_CORD")
            return GRADE_UNSPECIFIED, "未标注覆胶配方", None, reasons

        reasons.append("GRADE_UNSPECIFIED")
        return GRADE_UNSPECIFIED, "未标注覆胶配方", None, reasons

    def _parse_resistance(self, text: str) -> float | None:
        m_exp = _RES_EXP_RE.search(text)
        if m_exp:
            return float(10 ** int(m_exp.group(1)))
        m_sci = _RES_SCI_RE.search(text)
        if m_sci:
            return float(m_sci.group(1))
        return None

    def is_underground_compliant_grade(self, spec: NormalizedBeltSpec) -> bool:
        """Check whether the parsed flame grade satisfies underground mine safety standards."""
        return spec.flame_grade in UNDERGROUND_FLAME_GRADES
