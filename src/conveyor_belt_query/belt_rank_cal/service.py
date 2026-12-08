"""Shifted LogSumExp, temperature-scaled Softmax, and Helmholtz energy OOD detector."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Sequence

from conveyor_belt_query.belt_rank_cal.contracts import (
    CalibratedRankResult,
    CalibrationInputError,
    CalibrationMetricsReport,
    RankedBeltCandidate,
)


def stable_log_sum_exp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) via max-shift to prevent overflow/underflow."""
    if not values:
        raise CalibrationInputError("values must not be empty")
    for val in values:
        if not math.isfinite(val):
            raise CalibrationInputError(f"Non-finite logit encountered: {val}")
    max_v = max(values)
    shifted_sum = math.fsum(math.exp(v - max_v) for v in values)
    return max_v + math.log(shifted_sum)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], float]:
    """Compute temperature-scaled softmax probabilities and shifted LogSumExp."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise CalibrationInputError(f"temperature must be finite and > 0, got {temperature}")
    if not logits:
        raise CalibrationInputError("logits must not be empty")
    for val in logits:
        if not math.isfinite(val):
            raise CalibrationInputError(f"Non-finite logit encountered: {val}")

    scaled = [float(z) / temperature for z in logits]
    lse = stable_log_sum_exp(scaled)
    probs = [math.exp(s - lse) for s in scaled]
    return probs, lse


def decimal_reference_softmax_lse(
    logits: Sequence[float | str | Decimal],
    temperature: float | str | Decimal = 1.0,
    precision: int = 60,
) -> tuple[list[float], float, float]:
    """High-precision Decimal reference oracle for shifted Softmax, LSE, and free energy."""
    if not logits:
        raise CalibrationInputError("logits must not be empty")
    with localcontext() as ctx:
        ctx.prec = precision
        t_dec = Decimal(str(temperature))
        if t_dec <= Decimal("0"):
            raise CalibrationInputError("temperature must be > 0")
        scaled = [Decimal(str(z)) / t_dec for z in logits]
        max_s = max(scaled)
        exp_shifted = [(s - max_s).exp() for s in scaled]
        sum_exp = sum(exp_shifted, Decimal("0"))
        lse_dec = max_s + sum_exp.ln()
        probs = [float((s - lse_dec).exp()) for s in scaled]
        energy_dec = -t_dec * lse_dec
        return probs, float(lse_dec), float(energy_dec)


def compute_ece(
    confidences: Sequence[float],
    correctness: Sequence[int | bool],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across equal-width confidence bins."""
    if len(confidences) != len(correctness):
        raise CalibrationInputError("confidences and correctness must have equal length")
    if not confidences:
        return 0.0
    if num_bins < 1:
        raise CalibrationInputError("num_bins must be >= 1")

    n = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            idx
            for idx, conf in enumerate(confidences)
            if (low <= conf < high) or (b == num_bins - 1 and conf == 1.0)
        ]
        if not indices:
            continue
        bin_acc = sum(1.0 if correctness[idx] else 0.0 for idx in indices) / len(indices)
        bin_conf = sum(confidences[idx] for idx in indices) / len(indices)
        ece += (len(indices) / n) * abs(bin_acc - bin_conf)
    return ece


class BeltRankCalibrator:
    """Calibrates retrieval logits and rejects out-of-distribution terms via free energy."""

    def __init__(
        self,
        temperature: float = 1.15,
        ood_energy_threshold: float = -1.2,
        min_confidence: float = 0.25,
    ) -> None:
        if temperature <= 0.0 or not math.isfinite(temperature):
            raise CalibrationInputError("temperature must be finite and > 0")
        self.temperature = temperature
        self.ood_energy_threshold = ood_energy_threshold
        self.min_confidence = min_confidence

    def calibrate_and_rank(
        self,
        candidate_items: Sequence[tuple[str, str, float]],
        temperature: float | None = None,
        ood_energy_threshold: float | None = None,
    ) -> CalibratedRankResult:
        """Calibrate candidate logits, rank descending, and evaluate Helmholtz OOD gate."""
        if not candidate_items:
            raise CalibrationInputError("candidate_items must not be empty")

        temp = self.temperature if temperature is None else temperature
        threshold = self.ood_energy_threshold if ood_energy_threshold is None else ood_energy_threshold
        logits = [item[2] for item in candidate_items]
        probs, lse = stable_softmax(logits, temperature=temp)
        free_energy = -temp * lse

        combined = [
            (cid, label, float(raw_z), float(prob))
            for (cid, label, raw_z), prob in zip(candidate_items, probs)
        ]
        combined.sort(key=lambda row: (-row[3], -row[2], row[0]))

        ranked = tuple(
            RankedBeltCandidate(
                candidate_id=cid,
                label=label,
                raw_logit=raw_z,
                calibrated_prob=prob,
                rank=idx + 1,
            )
            for idx, (cid, label, raw_z, prob) in enumerate(combined)
        )

        top_conf = ranked[0].calibrated_prob
        is_ood = free_energy > threshold
        reasons: list[str] = []
        if is_ood:
            reasons.append("OOD_HELMHOLTZ_FREE_ENERGY_EXCEEDED")
        if top_conf < self.min_confidence:
            reasons.append("LOW_CALIBRATED_TOP_CONFIDENCE")
        if not reasons:
            reasons.append("CALIBRATED_IN_DISTRIBUTION")

        return CalibratedRankResult(
            candidates=ranked,
            temperature=temp,
            log_sum_exp=lse,
            helmholtz_free_energy=free_energy,
            ood_energy_threshold=threshold,
            is_ood=is_ood,
            top_confidence=top_conf,
            reason_codes=tuple(reasons),
        )

    def fit_temperature_grid(
        self,
        logits_batch: Sequence[Sequence[float]],
        true_indices: Sequence[int],
        num_bins: int = 10,
    ) -> CalibrationMetricsReport:
        """Grid-search optimal temperature T minimizing NLL on validation logits."""
        if len(logits_batch) != len(true_indices) or not logits_batch:
            raise CalibrationInputError("Non-empty aligned logits_batch and true_indices required")

        uncal_confs: list[float] = []
        correct_flags: list[int] = []
        for logits, gold_idx in zip(logits_batch, true_indices):
            probs, _ = stable_softmax(logits, temperature=1.0)
            pred_idx = max(range(len(probs)), key=lambda i: probs[i])
            uncal_confs.append(probs[pred_idx])
            correct_flags.append(1 if pred_idx == gold_idx else 0)
        uncal_ece = compute_ece(uncal_confs, correct_flags, num_bins=num_bins)

        best_t = 1.0
        best_nll = float("inf")
        for step in range(5, 81):
            cand_t = step * 0.1
            nll = 0.0
            for logits, gold_idx in zip(logits_batch, true_indices):
                probs, _ = stable_softmax(logits, temperature=cand_t)
                p = max(probs[gold_idx], 1e-15)
                nll -= math.log(p)
            if nll < best_nll:
                best_nll = nll
                best_t = cand_t

        cal_confs: list[float] = []
        for logits in logits_batch:
            probs, _ = stable_softmax(logits, temperature=best_t)
            cal_confs.append(max(probs))
        cal_ece = compute_ece(cal_confs, correct_flags, num_bins=num_bins)

        return CalibrationMetricsReport(
            uncalibrated_ece=round(uncal_ece, 6),
            calibrated_ece=round(cal_ece, 6),
            fitted_temperature=round(best_t, 4),
            sample_count=len(logits_batch),
            num_bins=num_bins,
        )
