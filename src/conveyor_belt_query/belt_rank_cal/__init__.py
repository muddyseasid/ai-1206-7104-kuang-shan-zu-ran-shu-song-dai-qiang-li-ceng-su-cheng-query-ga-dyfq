"""Numerically stable ranking calibration and Helmholtz OOD rejection module."""

from conveyor_belt_query.belt_rank_cal.contracts import (
    CalibratedRankResult,
    CalibrationInputError,
    CalibrationMetricsReport,
    RankedBeltCandidate,
)
from conveyor_belt_query.belt_rank_cal.service import (
    BeltRankCalibrator,
    compute_ece,
    decimal_reference_softmax_lse,
    stable_log_sum_exp,
    stable_softmax,
)

__all__ = [
    "BeltRankCalibrator",
    "CalibratedRankResult",
    "CalibrationInputError",
    "CalibrationMetricsReport",
    "RankedBeltCandidate",
    "compute_ece",
    "decimal_reference_softmax_lse",
    "stable_log_sum_exp",
    "stable_softmax",
]
