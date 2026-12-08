"""Public contracts for numerically stable ranking calibration and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field


class CalibrationInputError(ValueError):
    """Raised when logits or temperature parameters are invalid or non-finite."""


@dataclass(frozen=True)
class RankedBeltCandidate:
    """Single calibrated rewrite or SKU candidate with logit and probability."""

    candidate_id: str
    label: str
    raw_logit: float
    calibrated_prob: float
    rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "label": self.label,
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "rank": self.rank,
        }


@dataclass(frozen=True)
class CalibratedRankResult:
    """Calibrated ranking distribution with Helmholtz free energy and OOD decision."""

    candidates: tuple[RankedBeltCandidate, ...]
    temperature: float
    log_sum_exp: float
    helmholtz_free_energy: float
    ood_energy_threshold: float
    is_ood: bool
    top_confidence: float
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "candidates": [c.to_dict() for c in self.candidates],
            "temperature": self.temperature,
            "log_sum_exp": round(self.log_sum_exp, 8),
            "helmholtz_free_energy": round(self.helmholtz_free_energy, 8),
            "ood_energy_threshold": self.ood_energy_threshold,
            "is_ood": self.is_ood,
            "top_confidence": round(self.top_confidence, 8),
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class CalibrationMetricsReport:
    """Calibration validation summary comparing uncalibrated vs temperature-scaled ECE."""

    uncalibrated_ece: float
    calibrated_ece: float
    fitted_temperature: float
    sample_count: int
    num_bins: int
