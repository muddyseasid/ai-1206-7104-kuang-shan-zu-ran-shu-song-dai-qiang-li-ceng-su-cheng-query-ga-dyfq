"""Public contracts for conveyor belt carcass, strength, cover thickness, and grade normalization."""

from __future__ import annotations

from dataclasses import dataclass, field


CARCASS_STEEL_CORD = "STEEL_CORD"
CARCASS_FABRIC_NN = "FABRIC_NN"
CARCASS_FABRIC_EP = "FABRIC_EP"
CARCASS_FABRIC_CC = "FABRIC_CC"
CARCASS_PVG_SOLID = "PVG_SOLID"
CARCASS_PVC_SOLID = "PVC_SOLID"
CARCASS_UNKNOWN = "UNKNOWN"

GRADE_MT668 = "MT668"
GRADE_MT914 = "MT914"
GRADE_PVG = "PVG"
GRADE_PVC = "PVC"
GRADE_HEAT_T1 = "HEAT_T1"
GRADE_HEAT_T2 = "HEAT_T2"
GRADE_HEAT_T3 = "HEAT_T3"
GRADE_HEAT_T4 = "HEAT_T4"
GRADE_GB_ORDINARY = "GB_ORDINARY"
GRADE_UNSPECIFIED = "UNSPECIFIED"

UNDERGROUND_FLAME_GRADES = frozenset({GRADE_MT668, GRADE_MT914, GRADE_PVG, GRADE_PVC})

CHINESE_NUMERAL_MAP = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十二": 12,
}


class BeltSpecParseError(ValueError):
    """Raised when a conveyor belt specification has contradictory or invalid bounds."""


@dataclass(frozen=True)
class CoverThickness:
    """Top and bottom rubber cover gauge in millimeters."""

    top_mm: float
    bottom_mm: float
    inferred: bool = False

    @property
    def total_mm(self) -> float:
        return round(self.top_mm + self.bottom_mm, 3)

    @property
    def label(self) -> str:
        return f"{self.top_mm:g}+{self.bottom_mm:g}mm"


@dataclass(frozen=True)
class NormalizedBeltSpec:
    """Canonical structured specification extracted from vernacular belt query text."""

    raw_text: str
    normalized_text: str
    carcass_type: str
    ply_count: int
    single_ply_n_mm: float
    tensile_strength_n_mm: float
    cover_thickness: CoverThickness
    flame_grade: str
    cover_compound: str
    is_flame_retardant: bool | None
    surface_resistance_ohm: float | None = None
    belt_width_mm: int | None = None
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def signature(self) -> str:
        """Canonical specification signature string."""
        return (
            f"{self.carcass_type}|{int(round(self.tensile_strength_n_mm))}N/mm|"
            f"{self.ply_count}P|{self.cover_thickness.label}|{self.flame_grade}"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "raw_text": self.raw_text,
            "normalized_text": self.normalized_text,
            "carcass_type": self.carcass_type,
            "ply_count": self.ply_count,
            "single_ply_n_mm": self.single_ply_n_mm,
            "tensile_strength_n_mm": self.tensile_strength_n_mm,
            "top_cover_mm": self.cover_thickness.top_mm,
            "bottom_cover_mm": self.cover_thickness.bottom_mm,
            "cover_inferred": self.cover_thickness.inferred,
            "flame_grade": self.flame_grade,
            "cover_compound": self.cover_compound,
            "is_flame_retardant": self.is_flame_retardant,
            "surface_resistance_ohm": self.surface_resistance_ohm,
            "belt_width_mm": self.belt_width_mm,
            "signature": self.signature,
            "reason_codes": list(self.reason_codes),
            "warnings": list(self.warnings),
        }
