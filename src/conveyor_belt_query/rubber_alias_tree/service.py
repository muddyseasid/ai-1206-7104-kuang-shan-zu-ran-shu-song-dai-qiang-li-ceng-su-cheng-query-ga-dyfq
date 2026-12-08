"""Tarjan SCC condensation DAG builder and length-normalized beam search rewriter."""

from __future__ import annotations

import math
from collections import defaultdict, deque

from conveyor_belt_query.rubber_alias_tree.contracts import (
    NON_FLAME_SAFETY_CLASSES,
    SAFETY_CLASS_RANK,
    AliasCycle,
    AliasEdge,
    AliasGraphCycleError,
    RewriteCandidate,
    RewriteTree,
)


def _choose_scc_representative(
    members: list[str],
    incoming_safety: dict[str, str],
) -> str:
    """Pick deterministic canonical term for a collapsed SCC."""
    return min(
        members,
        key=lambda term: (
            -SAFETY_CLASS_RANK.get(incoming_safety.get(term, "UNSPECIFIED"), 0),
            len(term),
            term,
        ),
    )


def _length_penalty(token_count: int, alpha: float = 0.65) -> float:
    """Wu length normalization factor avoiding degenerate empty/short beam collapse."""
    effective = max(1, token_count)
    return ((5.0 + effective) / 6.0) ** alpha


class RubberAliasTreeEngine:
    """Builds acyclic alias DAGs via Tarjan SCC and generates beam rewrite trees."""

    def __init__(self, alpha: float = 0.65, ngram_block_size: int = 2) -> None:
        if ngram_block_size < 1:
            raise ValueError("ngram_block_size must be >= 1")
        self.alpha = alpha
        self.ngram_block_size = ngram_block_size
        self._active_config_hash = ""
        self._cache: dict[tuple[str, str, int, bool], RewriteTree] = {}
        self._invalidation_count = 0
        self._last_invalidation_reason = ""

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_cache(self, new_config_hash: str, reason: str = "lexicon_update") -> int:
        """Clear cached rewrite trees when upstream lexicon config_hash changes."""
        cleared = len(self._cache)
        self._cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        self._last_invalidation_reason = reason
        return cleared

    def cache_stats(self) -> dict[str, object]:
        return {
            "active_config_hash": self._active_config_hash,
            "cached_entries": len(self._cache),
            "invalidation_count": self._invalidation_count,
            "last_invalidation_reason": self._last_invalidation_reason,
        }

    def analyze_tarjan_scc(
        self, edges: list[AliasEdge]
    ) -> tuple[dict[str, str], dict[str, list[AliasEdge]], tuple[AliasCycle, ...], tuple[str, ...]]:
        """Run iterative Tarjan SCC, detect cycles, and return condensation DAG + topo order."""
        nodes: set[str] = set()
        adj: dict[str, list[AliasEdge]] = defaultdict(list)
        node_safety: dict[str, str] = {}
        self_loops: dict[str, list[AliasEdge]] = defaultdict(list)

        for edge in edges:
            nodes.add(edge.src)
            nodes.add(edge.dst)
            if edge.src == edge.dst:
                self_loops[edge.src].append(edge)
            else:
                adj[edge.src].append(edge)
            prev_s = node_safety.get(edge.dst, "UNSPECIFIED")
            if SAFETY_CLASS_RANK.get(edge.safety_class, 0) >= SAFETY_CLASS_RANK.get(prev_s, 0):
                node_safety[edge.dst] = edge.safety_class

        index_counter = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        on_stack: set[str] = set()
        tarjan_stack: list[str] = []
        sccs: list[list[str]] = []

        # Iterative Tarjan traversal using explicit call frames.
        for start in sorted(nodes):
            if start in indices:
                continue
            call_stack: list[tuple[str, int]] = [(start, 0)]
            indices[start] = lowlink[start] = index_counter
            index_counter += 1
            tarjan_stack.append(start)
            on_stack.add(start)

            while call_stack:
                v, edge_pos = call_stack[-1]
                neighbors = adj.get(v, [])
                if edge_pos < len(neighbors):
                    call_stack[-1] = (v, edge_pos + 1)
                    w = neighbors[edge_pos].dst
                    if w not in indices:
                        indices[w] = lowlink[w] = index_counter
                        index_counter += 1
                        tarjan_stack.append(w)
                        on_stack.add(w)
                        call_stack.append((w, 0))
                    elif w in on_stack:
                        lowlink[v] = min(lowlink[v], indices[w])
                else:
                    call_stack.pop()
                    if call_stack:
                        parent = call_stack[-1][0]
                        lowlink[parent] = min(lowlink[parent], lowlink[v])
                    if lowlink[v] == indices[v]:
                        comp: list[str] = []
                        while True:
                            member = tarjan_stack.pop()
                            on_stack.remove(member)
                            comp.append(member)
                            if member == v:
                                break
                        sccs.append(sorted(comp))

        rep_by_node: dict[str, str] = {}
        cycles: list[AliasCycle] = []
        for comp in sccs:
            rep = _choose_scc_representative(comp, node_safety)
            for node in comp:
                rep_by_node[node] = rep
            if len(comp) > 1 or comp[0] in self_loops:
                comp_set = set(comp)
                cycle_edges = tuple(
                    sorted(
                        (e.src, e.dst)
                        for e in edges
                        if e.src in comp_set and e.dst in comp_set
                    )
                )
                cycles.append(
                    AliasCycle(
                        members=tuple(comp),
                        representative=rep,
                        is_self_loop=(len(comp) == 1),
                        edge_pairs=cycle_edges,
                    )
                )

        # Build deduplicated acyclic DAG edges over canonical representatives.
        dag_edge_best: dict[tuple[str, str], AliasEdge] = {}
        dag_nodes = set(rep_by_node.values())
        for edge in edges:
            u_rep = rep_by_node[edge.src]
            v_rep = rep_by_node[edge.dst]
            if u_rep == v_rep:
                continue
            key = (u_rep, v_rep)
            existing = dag_edge_best.get(key)
            if existing is None or edge.weight > existing.weight:
                dag_edge_best[key] = AliasEdge(
                    src=u_rep,
                    dst=v_rep,
                    weight=edge.weight,
                    safety_class=edge.safety_class,
                    category=edge.category,
                )

        dag_adj: dict[str, list[AliasEdge]] = defaultdict(list)
        indegree: dict[str, int] = {n: 0 for n in dag_nodes}
        for (_, dst_rep), dag_edge in sorted(dag_edge_best.items()):
            dag_adj[dag_edge.src].append(dag_edge)
            indegree[dst_rep] += 1

        # Kahn's topological sort verifying strict acyclicity.
        queue = deque(sorted(n for n, deg in indegree.items() if deg == 0))
        topo_order: list[str] = []
        while queue:
            cur = queue.popleft()
            topo_order.append(cur)
            for out_edge in dag_adj.get(cur, []):
                indegree[out_edge.dst] -= 1
                if indegree[out_edge.dst] == 0:
                    queue.append(out_edge.dst)

        cycles_sorted = tuple(sorted(cycles, key=lambda c: (len(c.members), c.members)))
        return rep_by_node, dag_adj, cycles_sorted, tuple(topo_order)

    def build_rewrite_tree(
        self,
        tokens: list[str] | tuple[str, ...],
        edges: list[AliasEdge],
        config_hash: str,
        beam_width: int = 4,
        require_flame_retardant: bool = True,
        strict_cycles: bool = False,
    ) -> RewriteTree:
        """Collapse alias cycles, run constrained beam search, and cache by config_hash."""
        if beam_width < 1:
            raise ValueError("beam_width must be >= 1")
        clean_tokens = [tok.strip() for tok in tokens if tok.strip()]
        if not clean_tokens:
            raise ValueError("tokens must contain at least one non-empty term")

        source_query = " ".join(clean_tokens)
        cache_key = (source_query, config_hash, beam_width, require_flame_retardant)
        if config_hash and self._active_config_hash and config_hash != self._active_config_hash:
            self.invalidate_cache(config_hash, reason="config_hash_drift_detected")
        elif config_hash and not self._active_config_hash:
            self._active_config_hash = config_hash

        cached = self._cache.get(cache_key)
        if cached is not None and not strict_cycles:
            return RewriteTree(
                source_query=cached.source_query,
                config_hash=cached.config_hash,
                candidates=cached.candidates,
                cycles_collapsed=cached.cycles_collapsed,
                dag_node_count=cached.dag_node_count,
                dag_edge_count=cached.dag_edge_count,
                cache_hit=True,
                reason_codes=cached.reason_codes + ("CACHE_HIT",),
            )

        rep_by_node, dag_adj, cycles, topo_order = self.analyze_tarjan_scc(edges)
        if strict_cycles and cycles:
            raise AliasGraphCycleError(
                f"Detected {len(cycles)} cyclic strongly connected component(s) in alias graph",
                cycles=cycles,
            )

        # Build per-position expansion options from condensed DAG.
        beam: list[tuple[tuple[str, ...], float, tuple[str, ...], str, int]] = [
            ((), 0.0, (), "UNSPECIFIED", 0)
        ]

        for orig_tok in clean_tokens:
            rep = rep_by_node.get(orig_tok, orig_tok)
            options: list[tuple[str, float, str, str]] = [(rep, 0.0, f"KEEP:{orig_tok}->{rep}", "UNSPECIFIED")]
            # Walk up to 2 hops down the DAG to gather valid synonymous rewrites.
            frontier: list[tuple[str, float, str]] = [(rep, 0.0, rep)]
            seen_targets = {rep}
            for _hop in range(2):
                next_frontier: list[tuple[str, float, str]] = []
                for cur_node, cur_logp, _ in frontier:
                    for edge in dag_adj.get(cur_node, []):
                        if require_flame_retardant and edge.safety_class in NON_FLAME_SAFETY_CLASSES:
                            continue
                        step_logp = cur_logp + math.log(max(min(edge.weight, 0.9999), 1e-6))
                        if edge.dst not in seen_targets:
                            seen_targets.add(edge.dst)
                            options.append(
                                (edge.dst, step_logp, f"DAG:{edge.src}->{edge.dst}", edge.safety_class)
                            )
                            next_frontier.append((edge.dst, step_logp, edge.dst))
                frontier = next_frontier

            expanded: list[tuple[tuple[str, ...], float, tuple[str, ...], str, int]] = []
            for seq, seq_logp, rules, cur_safety, blocked_cnt in beam:
                for opt_tok, opt_logp, rule_desc, opt_safety in options:
                    # Block unigram duplication and n-gram repetition cycles.
                    if opt_tok in seq:
                        expanded.append((seq, seq_logp - 0.15, rules, cur_safety, blocked_cnt + 1))
                        continue
                    candidate_seq = seq + (opt_tok,)
                    if self._violates_ngram_block(candidate_seq):
                        expanded.append((seq, seq_logp - 0.15, rules, cur_safety, blocked_cnt + 1))
                        continue
                    merged_safety = (
                        opt_safety
                        if SAFETY_CLASS_RANK.get(opt_safety, 0) >= SAFETY_CLASS_RANK.get(cur_safety, 0)
                        else cur_safety
                    )
                    expanded.append(
                        (
                            candidate_seq,
                            seq_logp + opt_logp,
                            rules + (rule_desc,),
                            merged_safety,
                            blocked_cnt,
                        )
                    )

            # Deduplicate beam sequences and rank by length-normalized score.
            best_by_seq: dict[tuple[str, ...], tuple[tuple[str, ...], float, tuple[str, ...], str, int]] = {}
            for item in expanded:
                seq = item[0]
                if not seq:
                    continue
                norm_score = item[1] / _length_penalty(len(seq), self.alpha)
                prev = best_by_seq.get(seq)
                if prev is None or norm_score > (prev[1] / _length_penalty(len(prev[0]), self.alpha)):
                    best_by_seq[seq] = item

            ranked = sorted(
                best_by_seq.values(),
                key=lambda x: (-(x[1] / _length_penalty(len(x[0]), self.alpha)), -len(x[0]), x[0]),
            )
            beam = ranked[:beam_width] if ranked else [(tuple(clean_tokens), -1.0, ("FALLBACK",), "UNSPECIFIED", 0)]

        candidates = tuple(
            RewriteCandidate(
                rewritten_query=" ".join(seq),
                tokens=seq,
                raw_log_prob=raw_lp,
                length_normalized_score=raw_lp / _length_penalty(len(seq), self.alpha),
                applied_rules=rules,
                safety_class=safety_cls,
                blocked_repetitions=blocked_cnt,
            )
            for seq, raw_lp, rules, safety_cls, blocked_cnt in beam
        )

        reason_codes: list[str] = ["DAG_BEAM_REWRITE_OK"]
        if cycles:
            reason_codes.append("SCC_CYCLES_COLLAPSED")
        if require_flame_retardant:
            reason_codes.append("NON_FR_ALIAS_EDGES_PRUNED")

        tree = RewriteTree(
            source_query=source_query,
            config_hash=config_hash,
            candidates=candidates,
            cycles_collapsed=cycles,
            dag_node_count=len(topo_order),
            dag_edge_count=sum(len(v) for v in dag_adj.values()),
            cache_hit=False,
            reason_codes=tuple(reason_codes),
        )
        self._cache[cache_key] = tree
        return tree

    def _violates_ngram_block(self, seq: tuple[str, ...]) -> bool:
        n = self.ngram_block_size
        if len(seq) < n * 2:
            return False
        tail = seq[-n:]
        for idx in range(0, len(seq) - n):
            if seq[idx : idx + n] == tail:
                return True
        return False
