"""Offline retrieval probe computing MRR, NDCG@k, and Recall@k with empty-positive safety."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from conveyor_belt_query.conveyor_recall_probe.contracts import (
    STATUS_ALL_EMPTY_POSITIVE,
    STATUS_EVALUATED,
    STATUS_NO_RELEVANT_GROUND_TRUTH,
    BeltEvalCase,
    QueryMetricDetail,
    RecallProbeReport,
)


def _dedup_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def compute_mrr(ranked_ids: Sequence[str], relevant: Mapping[str, float]) -> float | None:
    """Compute Mean Reciprocal Rank for a single query, or None when relevant is empty."""
    positive = {doc_id for doc_id, rel in relevant.items() if rel > 0.0}
    if not positive:
        return None
    deduped = _dedup_preserve_order(ranked_ids)
    for idx, doc_id in enumerate(deduped, start=1):
        if doc_id in positive:
            return 1.0 / idx
    return 0.0


def compute_recall_at_k(
    ranked_ids: Sequence[str], relevant: Mapping[str, float], k: int
) -> float | None:
    """Compute Recall@k for a single query, returning None if relevant ground truth is empty."""
    if k < 1:
        raise ValueError("k must be >= 1")
    positive = {doc_id for doc_id, rel in relevant.items() if rel > 0.0}
    if not positive:
        return None
    top_k = set(_dedup_preserve_order(ranked_ids)[:k])
    return len(top_k & positive) / len(positive)


def compute_ndcg_at_k(
    ranked_ids: Sequence[str], relevant: Mapping[str, float], k: int
) -> float | None:
    """Compute NDCG@k with exponential gain, returning None when IDCG@k is zero."""
    if k < 1:
        raise ValueError("k must be >= 1")
    positive_gains = [float(rel) for rel in relevant.values() if rel > 0.0]
    if not positive_gains:
        return None

    ideal_gains = sorted(positive_gains, reverse=True)[:k]
    idcg = sum(((2.0 ** rel) - 1.0) / math.log2(idx + 1) for idx, rel in enumerate(ideal_gains, start=1))
    if idcg <= 0.0:
        return None

    deduped = _dedup_preserve_order(ranked_ids)[:k]
    dcg = 0.0
    for idx, doc_id in enumerate(deduped, start=1):
        rel = float(relevant.get(doc_id, 0.0))
        if rel > 0.0:
            dcg += ((2.0 ** rel) - 1.0) / math.log2(idx + 1)
    return dcg / idcg


class ConveyorRecallProbe:
    """Evaluates retrieval ranking uplift safely across normal and empty-positive queries."""

    def evaluate_cases(
        self,
        cases: Sequence[BeltEvalCase | Mapping[str, object]],
        k: int = 5,
    ) -> RecallProbeReport:
        """Compute aggregate MRR, NDCG@k, and Recall@k across evaluation cases."""
        if k < 1:
            raise ValueError("k must be >= 1")
        if not cases:
            raise ValueError("cases must not be empty")

        parsed_cases: list[BeltEvalCase] = []
        for item in cases:
            if isinstance(item, BeltEvalCase):
                parsed_cases.append(item)
            else:
                raw_rel = item.get("relevant") or {}
                if not isinstance(raw_rel, Mapping):
                    raise ValueError("case.relevant must be a mapping")
                parsed_cases.append(
                    BeltEvalCase(
                        query_id=str(item["query_id"]),
                        raw_query=str(item.get("raw_query", "")),
                        baseline_ranked=tuple(str(x) for x in (item.get("baseline_ranked") or ())),
                        rewritten_ranked=tuple(str(x) for x in (item.get("rewritten_ranked") or ())),
                        relevant={str(doc): float(score) for doc, score in raw_rel.items()},
                    )
                )

        details: list[QueryMetricDetail] = []
        b_mrrs: list[float] = []
        r_mrrs: list[float] = []
        b_ndcgs: list[float] = []
        r_ndcgs: list[float] = []
        b_recalls: list[float] = []
        r_recalls: list[float] = []
        empty_pos_count = 0

        for case in parsed_cases:
            has_pos = any(score > 0.0 for score in case.relevant.values())
            if not has_pos:
                empty_pos_count += 1
                details.append(
                    QueryMetricDetail(
                        query_id=case.query_id,
                        has_relevant=False,
                        status=STATUS_NO_RELEVANT_GROUND_TRUTH,
                        baseline_mrr=None,
                        rewritten_mrr=None,
                        baseline_ndcg_at_k=None,
                        rewritten_ndcg_at_k=None,
                        baseline_recall_at_k=None,
                        rewritten_recall_at_k=None,
                    )
                )
                continue

            b_mrr = compute_mrr(case.baseline_ranked, case.relevant) or 0.0
            r_mrr = compute_mrr(case.rewritten_ranked, case.relevant) or 0.0
            b_ndcg = compute_ndcg_at_k(case.baseline_ranked, case.relevant, k) or 0.0
            r_ndcg = compute_ndcg_at_k(case.rewritten_ranked, case.relevant, k) or 0.0
            b_rec = compute_recall_at_k(case.baseline_ranked, case.relevant, k) or 0.0
            r_rec = compute_recall_at_k(case.rewritten_ranked, case.relevant, k) or 0.0

            b_mrrs.append(b_mrr)
            r_mrrs.append(r_mrr)
            b_ndcgs.append(b_ndcg)
            r_ndcgs.append(r_ndcg)
            b_recalls.append(b_rec)
            r_recalls.append(r_rec)

            details.append(
                QueryMetricDetail(
                    query_id=case.query_id,
                    has_relevant=True,
                    status=STATUS_EVALUATED,
                    baseline_mrr=b_mrr,
                    rewritten_mrr=r_mrr,
                    baseline_ndcg_at_k=b_ndcg,
                    rewritten_ndcg_at_k=r_ndcg,
                    baseline_recall_at_k=b_rec,
                    rewritten_recall_at_k=r_rec,
                )
            )

        valid_count = len(parsed_cases) - empty_pos_count
        if valid_count == 0:
            return RecallProbeReport(
                k=k,
                total_queries=len(parsed_cases),
                valid_queries=0,
                empty_positive_queries=empty_pos_count,
                status=STATUS_ALL_EMPTY_POSITIVE,
                baseline_mrr=0.0,
                rewritten_mrr=0.0,
                baseline_ndcg_at_k=0.0,
                rewritten_ndcg_at_k=0.0,
                baseline_recall_at_k=0.0,
                rewritten_recall_at_k=0.0,
                delta_mrr=0.0,
                delta_ndcg_at_k=0.0,
                delta_recall_at_k=0.0,
                per_query=tuple(details),
            )

        avg_b_mrr = sum(b_mrrs) / valid_count
        avg_r_mrr = sum(r_mrrs) / valid_count
        avg_b_ndcg = sum(b_ndcgs) / valid_count
        avg_r_ndcg = sum(r_ndcgs) / valid_count
        avg_b_rec = sum(b_recalls) / valid_count
        avg_r_rec = sum(r_recalls) / valid_count

        return RecallProbeReport(
            k=k,
            total_queries=len(parsed_cases),
            valid_queries=valid_count,
            empty_positive_queries=empty_pos_count,
            status=STATUS_EVALUATED,
            baseline_mrr=avg_b_mrr,
            rewritten_mrr=avg_r_mrr,
            baseline_ndcg_at_k=avg_b_ndcg,
            rewritten_ndcg_at_k=avg_r_ndcg,
            baseline_recall_at_k=avg_b_rec,
            rewritten_recall_at_k=avg_r_rec,
            delta_mrr=avg_r_mrr - avg_b_mrr,
            delta_ndcg_at_k=avg_r_ndcg - avg_b_ndcg,
            delta_recall_at_k=avg_r_rec - avg_b_rec,
            per_query=tuple(details),
        )
