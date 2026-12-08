"""Unit tests for conveyor_recall_probe offline MRR, NDCG@k, and Recall@k metrics."""

from __future__ import annotations

import unittest

from conveyor_belt_query.conveyor_recall_probe import (
    STATUS_ALL_EMPTY_POSITIVE,
    STATUS_EVALUATED,
    STATUS_NO_RELEVANT_GROUND_TRUTH,
    BeltEvalCase,
    ConveyorRecallProbe,
    compute_mrr,
    compute_ndcg_at_k,
    compute_recall_at_k,
)


class TestConveyorRecallProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = ConveyorRecallProbe()

    def test_empty_positive_queries_isolated_without_zero_division(self) -> None:
        cases = [
            BeltEvalCase(
                query_id="Q-VALID",
                raw_query="6层NN200",
                baseline_ranked=("D2", "D1"),
                rewritten_ranked=("D1", "D2"),
                relevant={"D1": 2.0},
            ),
            BeltEvalCase(
                query_id="Q-EMPTY-POS",
                raw_query="停产无库存",
                baseline_ranked=("D1", "D2"),
                rewritten_ranked=("D2", "D1"),
                relevant={},
            ),
        ]
        report = self.probe.evaluate_cases(cases, k=2)
        self.assertEqual(report.status, STATUS_EVALUATED)
        self.assertEqual(report.total_queries, 2)
        self.assertEqual(report.valid_queries, 1)
        self.assertEqual(report.empty_positive_queries, 1)
        self.assertAlmostEqual(report.rewritten_mrr, 1.0)
        self.assertAlmostEqual(report.baseline_mrr, 0.5)
        self.assertEqual(report.per_query[1].status, STATUS_NO_RELEVANT_GROUND_TRUTH)
        self.assertIsNone(report.per_query[1].rewritten_ndcg_at_k)

    def test_all_empty_positive_cases_return_explicit_status(self) -> None:
        cases = [
            {
                "query_id": "E-1",
                "raw_query": "未知带",
                "baseline_ranked": ["A"],
                "rewritten_ranked": ["B"],
                "relevant": {"C": 0.0},
            }
        ]
        report = self.probe.evaluate_cases(cases, k=3)
        self.assertEqual(report.status, STATUS_ALL_EMPTY_POSITIVE)
        self.assertEqual(report.valid_queries, 0)
        self.assertEqual(report.rewritten_mrr, 0.0)
        self.assertEqual(report.rewritten_ndcg_at_k, 0.0)

    def test_duplicate_retrieved_ids_cannot_inflate_recall_or_ndcg(self) -> None:
        rel = {"SKU-1": 2.0, "SKU-2": 2.0}
        # Repeating SKU-1 three times must only credit SKU-1 once.
        recall = compute_recall_at_k(["SKU-1", "SKU-1", "SKU-1"], rel, k=3)
        ndcg = compute_ndcg_at_k(["SKU-1", "SKU-1", "SKU-1"], rel, k=3)
        self.assertAlmostEqual(recall or 0.0, 0.5)
        self.assertLess(ndcg or 0.0, 0.7)

    def test_mrr_ndcg_recall_exact_values(self) -> None:
        rel = {"A": 2.0, "B": 1.0}
        ranked = ["X", "A", "B", "Y"]
        self.assertAlmostEqual(compute_mrr(ranked, rel) or 0.0, 0.5)
        self.assertAlmostEqual(compute_recall_at_k(ranked, rel, k=2) or 0.0, 0.5)
        self.assertAlmostEqual(compute_recall_at_k(ranked, rel, k=3) or 0.0, 1.0)
        ndcg_val = compute_ndcg_at_k(["A", "B"], rel, k=2)
        self.assertAlmostEqual(ndcg_val or 0.0, 1.0)

    def test_uplift_deltas_positive_when_rewriting_promotes_relevant_skus(self) -> None:
        cases = [
            {
                "query_id": "U-1",
                "raw_query": "钢丝带",
                "baseline_ranked": ["WRONG", "ST2500-MT668"],
                "rewritten_ranked": ["ST2500-MT668", "WRONG"],
                "relevant": {"ST2500-MT668": 2.0},
            }
        ]
        report = self.probe.evaluate_cases(cases, k=2)
        self.assertGreater(report.delta_mrr, 0.0)
        self.assertGreater(report.delta_ndcg_at_k, 0.0)

    def test_invalid_k_or_empty_cases_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.probe.evaluate_cases([], k=3)
        with self.assertRaises(ValueError):
            self.probe.evaluate_cases(
                [{"query_id": "1", "baseline_ranked": [], "rewritten_ranked": [], "relevant": {}}],
                k=0,
            )


if __name__ == "__main__":
    unittest.main()
