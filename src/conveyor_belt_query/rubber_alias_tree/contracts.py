"""Public contracts for alias cycle collapsing, DAG construction, and beam rewrite trees."""

from __future__ import annotations

from dataclasses import dataclass, field


SAFETY_CLASS_RANK = {
    "MT668": 5,
    "MT914": 4,
    "PVG": 4,
    "PVC": 3,
    "HEAT_T1": 2,
    "HEAT_T2": 2,
    "HEAT_T3": 2,
    "HEAT_T4": 2,
    "GB_ORDINARY": 1,
    "UNSPECIFIED": 0,
}

NON_FLAME_SAFETY_CLASSES = frozenset({"GB_ORDINARY", "HEAT_T1", "HEAT_T2", "HEAT_T3", "HEAT_T4"})


class AliasGraphCycleError(ValueError):
    """Raised in strict mode when synonym edges form a strongly connected cycle."""

    def __init__(self, message: str, cycles: tuple["AliasCycle", ...]) -> None:
        super().__init__(message)
        self.cycles = cycles


@dataclass(frozen=True)
class AliasEdge:
    """Directed weighted synonym edge from colloquial term to target term."""

    src: str
    dst: str
    weight: float
    safety_class: str = "MT914"
    category: str = "carcass"


@dataclass(frozen=True)
class AliasCycle:
    """Detected self-loop or multi-node strongly connected component in alias graph."""

    members: tuple[str, ...]
    representative: str
    is_self_loop: bool
    edge_pairs: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class RewriteCandidate:
    """Single length-normalized beam search rewrite candidate."""

    rewritten_query: str
    tokens: tuple[str, ...]
    raw_log_prob: float
    length_normalized_score: float
    applied_rules: tuple[str, ...]
    safety_class: str
    blocked_repetitions: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "rewritten_query": self.rewritten_query,
            "tokens": list(self.tokens),
            "raw_log_prob": round(self.raw_log_prob, 6),
            "length_normalized_score": round(self.length_normalized_score, 6),
            "applied_rules": list(self.applied_rules),
            "safety_class": self.safety_class,
            "blocked_repetitions": self.blocked_repetitions,
        }


@dataclass(frozen=True)
class RewriteTree:
    """Complete rewrite candidate tree bound to a specific lexicon config_hash."""

    source_query: str
    config_hash: str
    candidates: tuple[RewriteCandidate, ...]
    cycles_collapsed: tuple[AliasCycle, ...] = field(default_factory=tuple)
    dag_node_count: int = 0
    dag_edge_count: int = 0
    cache_hit: bool = False
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "source_query": self.source_query,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "dag_node_count": self.dag_node_count,
            "dag_edge_count": self.dag_edge_count,
            "cycles_collapsed": [
                {
                    "members": list(c.members),
                    "representative": c.representative,
                    "is_self_loop": c.is_self_loop,
                }
                for c in self.cycles_collapsed
            ],
            "candidates": [cand.to_dict() for cand in self.candidates],
            "reason_codes": list(self.reason_codes),
        }
