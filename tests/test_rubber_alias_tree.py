"""Unit tests for rubber_alias_tree Tarjan SCC cycle collapse and constrained beam search."""

from __future__ import annotations

import unittest

from conveyor_belt_query.rubber_alias_tree import (
    AliasEdge,
    AliasGraphCycleError,
    RubberAliasTreeEngine,
)


class TestRubberAliasTree(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = RubberAliasTreeEngine()
        self.cyclic_edges = [
            AliasEdge("尼龙带", "NN帆布", 0.92, "MT914", "carcass"),
            AliasEdge("NN帆布", "锦纶带", 0.93, "MT914", "carcass"),
            AliasEdge("锦纶带", "尼龙带", 0.91, "MT914", "carcass"),
            AliasEdge("NN帆布", "MT914分层织物阻燃带", 0.90, "MT914", "carcass"),
            AliasEdge("聚酯带", "聚酯带", 0.99, "MT914", "carcass"),
            AliasEdge("聚酯带", "EP聚酯阻燃帆布", 0.95, "MT914", "carcass"),
            AliasEdge("丁苯普通胶", "SBR普通非阻燃覆胶", 0.96, "GB_ORDINARY", "cover"),
        ]

    def test_tarjan_collapses_cycles_and_blocks_repeats(self) -> None:
        tree = self.engine.build_rewrite_tree(
            tokens=["尼龙带", "聚酯带"],
            edges=self.cyclic_edges,
            config_hash="cfg-v1",
            beam_width=4,
            require_flame_retardant=True,
        )
        self.assertEqual(len(tree.cycles_collapsed), 2)
        self.assertGreater(tree.dag_node_count, 0)
        self.assertGreater(len(tree.candidates), 0)
        for cand in tree.candidates:
            # Verify no duplicate tokens or degenerate empty rewrites.
            self.assertGreaterEqual(len(cand.tokens), 1)
            self.assertEqual(len(cand.tokens), len(set(cand.tokens)))

    def test_strict_cycles_mode_raises_with_cycle_details(self) -> None:
        with self.assertRaises(AliasGraphCycleError) as ctx:
            self.engine.build_rewrite_tree(
                tokens=["尼龙带"],
                edges=self.cyclic_edges,
                config_hash="cfg-strict",
                strict_cycles=True,
            )
        self.assertGreaterEqual(len(ctx.exception.cycles), 1)

    def test_non_flame_retardant_edges_pruned_when_underground_required(self) -> None:
        edges = [
            AliasEdge("覆胶", "CR氯丁阻燃抗静电覆胶", 0.92, "MT914", "cover"),
            AliasEdge("覆胶", "SBR普通非阻燃覆胶", 0.99, "GB_ORDINARY", "cover"),
        ]
        tree = self.engine.build_rewrite_tree(
            tokens=["NN200", "覆胶"],
            edges=edges,
            config_hash="cfg-fr-only",
            beam_width=4,
            require_flame_retardant=True,
        )
        rewrites = [c.rewritten_query for c in tree.candidates]
        self.assertFalse(any("SBR普通非阻燃覆胶" in r for r in rewrites))
        self.assertTrue(any("CR氯丁阻燃抗静电覆胶" in r for r in rewrites))

    def test_length_normalization_prevents_short_collapse(self) -> None:
        edges = [
            AliasEdge("6层", "6层阻燃", 0.90, "MT914", "carcass"),
            AliasEdge("NN200", "NN锦纶200", 0.90, "MT914", "carcass"),
            AliasEdge("6+4", "6+4mm覆胶", 0.90, "MT914", "cover"),
        ]
        tree = self.engine.build_rewrite_tree(
            tokens=["6层", "NN200", "6+4"],
            edges=edges,
            config_hash="cfg-len",
            beam_width=3,
        )
        self.assertEqual(len(tree.candidates[0].tokens), 3)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        first = self.engine.build_rewrite_tree(
            tokens=["尼龙带"],
            edges=self.cyclic_edges,
            config_hash="hash-aaa",
        )
        second = self.engine.build_rewrite_tree(
            tokens=["尼龙带"],
            edges=self.cyclic_edges,
            config_hash="hash-aaa",
        )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = self.engine.invalidate_cache("hash-bbb", reason="edition_publish")
        self.assertEqual(cleared, 1)
        third = self.engine.build_rewrite_tree(
            tokens=["尼龙带"],
            edges=self.cyclic_edges,
            config_hash="hash-bbb",
        )
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-bbb")

    def test_ngram_repetition_blocker(self) -> None:
        # When input tokens repeat a bigram pattern, n-gram blocking prevents duplicate emission.
        tree = self.engine.build_rewrite_tree(
            tokens=["阻燃", "钢丝", "阻燃", "钢丝"],
            edges=[],
            config_hash="hash-ngram",
            beam_width=2,
        )
        self.assertEqual(len(tree.candidates[0].tokens), 2)
        self.assertEqual(tree.candidates[0].tokens, ("阻燃", "钢丝"))


if __name__ == "__main__":
    unittest.main()
