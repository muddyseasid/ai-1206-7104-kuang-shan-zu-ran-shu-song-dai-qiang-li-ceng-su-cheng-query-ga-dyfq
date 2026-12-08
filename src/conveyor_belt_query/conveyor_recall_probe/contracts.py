"""Public contracts for offline conveyor belt retrieval probe metrics."""

from __future__ import annotations

from dataclasses import dataclass, field


STATUS_EVALUATED = "EVALUATED"
STATUS_NO_RELEVANT_GROUND_TRUTH = "NO_RELEVANT_GROUND_TRUTH"
STATUS_ALL_EMPTY_POSITIVE = "ALL_QUERIES_EMPTY_POSITIVE"


@dataclass(frozen=True)
class BeltEvalCase:
    """Single offline retrieval evaluation case comparing baseline vs rewritten ranking."""

    query_id: str
    raw_query: str
    baseline_ranked: tuple[str, ...]
    rewritten_ranked: tuple[str, ...]
    relevant: dict[str, float]


@dataclass(frozen=True)
class QueryMetricDetail:
    """Per-query MRR, NDCG@k, and Recall@k comparison with explicit empty-positive status."""

    query_id: str
    has_relevant: bool
    status: str
    baseline_mrr: float | None
    rewritten_mrr: float | None
    baseline_ndcg_at_k: float | None
    rewritten_ndcg_at_k: float | None
    baseline_recall_at_k: float | None
    rewritten_recall_at_k: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "has_relevant": self.has_relevant,
            "status": self.status,
            "baseline_mrr": round(self.baseline_mrr, 6) if self.baseline_mrr is not None else None,
            "rewritten_mrr": round(self.rewritten_mrr, 6) if self.rewritten_mrr is not None else None,
            "baseline_ndcg_at_k": round(self.baseline_ndcg_at_k, 6) if self.baseline_ndcg_at_k is not None else None,
            "rewritten_ndcg_at_k": round(self.rewritten_ndcg_at_k, 6) if self.rewritten_ndcg_at_k is not None else None,
            "baseline_recall_at_k": round(self.baseline_recall_at_k, 6) if self.baseline_recall_at_k is not None else None,
            "rewritten_recall_at_k": round(self.rewritten_recall_at_k, 6) if self.rewritten_recall_at_k is not None else None,
        }


@dataclass(frozen=True)
class RecallProbeReport:
    """Aggregate offline probe report handling empty-positive queries safely."""

    k: int
    total_queries: int
    valid_queries: int
    empty_positive_queries: int
    status: str
    baseline_mrr: float
    rewritten_mrr: float
    baseline_ndcg_at_k: float
    rewritten_ndcg_at_k: float
    baseline_recall_at_k: float
    rewritten_recall_at_k: float
    delta_mrr: float
    delta_ndcg_at_k: float
    delta_recall_at_k: float
    per_query: tuple[QueryMetricDetail, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "valid_queries": self.valid_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "status": self.status,
            "baseline_mrr": round(self.baseline_mrr, 6),
            "rewritten_mrr": round(self.rewritten_mrr, 6),
            "baseline_ndcg_at_k": round(self.baseline_ndcg_at_k, 6),
            "rewritten_ndcg_at_k": round(self.rewritten_ndcg_at_k, 6),
            "baseline_recall_at_k": round(self.baseline_recall_at_k, 6),
            "rewritten_recall_at_k": round(self.rewritten_recall_at_k, 6),
            "delta_mrr": round(self.delta_mrr, 6),
            "delta_ndcg_at_k": round(self.delta_ndcg_at_k, 6),
            "delta_recall_at_k": round(self.delta_recall_at_k, 6),
            "per_query": [q.to_dict() for q in self.per_query],
        }
