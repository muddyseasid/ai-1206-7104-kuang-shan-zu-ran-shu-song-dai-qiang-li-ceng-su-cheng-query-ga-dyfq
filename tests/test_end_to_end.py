"""End-to-end integration tests covering engine, CLI, HTTP routes, and WAL propagation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from conveyor_belt_query.belt_engine import ConveyorBeltEngine
from conveyor_belt_query.cli import run_cli
from conveyor_belt_query.server import create_app


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e.sqlite"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_full_demo_and_degraded_pipelines(self) -> None:
        engine = ConveyorBeltEngine(db_path=self.db_path)
        try:
            demo = engine.run_demo()
            self.assertEqual(demo["safety_decision"] if "safety_decision" in demo else demo["rewrite_ok"]["safety_decision"]["action"], "ALLOW")
            self.assertEqual(demo["blocked_non_fr"]["safety_decision"]["action"], "DOWNGRADE_REJECTED")
            self.assertEqual(demo["published"]["edition"]["version_num"], 2)
            self.assertEqual(demo["rolled_back"]["edition"]["version_num"], 3)
            self.assertTrue(demo["receipt_verification"]["valid"])

            degraded = engine.run_degraded_scenarios()
            self.assertTrue(all(r["all_tokens_aligned"] for r in degraded["dirty_query_results"]))
            self.assertGreaterEqual(degraded["cycles_collapsed_count"], 2)
            self.assertGreaterEqual(degraded["overlapping_window_count"], 1)
            self.assertTrue(degraded["stale_version_rejected"])
            self.assertGreaterEqual(degraded["probe_empty_positive_queries"], 1)
            self.assertTrue(degraded["receipt_verification"]["valid"])
        finally:
            engine.close()

    def test_http_routes_all_happy_paths(self) -> None:
        app = create_app(db_path=self.db_path)
        try:
            status, health = app.dispatch("GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")

            status, routes = app.dispatch("GET", "/routes")
            self.assertEqual(status, 200)
            self.assertEqual(len(routes["routes"]), 10)

            status, norm = app.dispatch("POST", "/api/belt/normalize", {"query": "\ufeff６层ＮＮ２００ 6+4㎜"})
            self.assertEqual(status, 200)
            self.assertEqual(norm["normalized_spec"]["tensile_strength_n_mm"], 1200.0)

            status, gate_res = app.dispatch(
                "POST",
                "/api/belt/antistatic-check",
                {
                    "query": "5层EP300 丁苯普通胶 6+3",
                    "mine_zone": "underground_gassy",
                    "surface_resistance_ohm": 5.0e8,
                    "eval_utc": "2026-06-15T10:00:00Z",
                },
            )
            self.assertEqual(status, 200)
            self.assertFalse(gate_res["safety_decision"]["allowed"])

            status, rw = app.dispatch(
                "POST",
                "/api/belt/rewrite",
                {
                    "query": "ST2500 钢丝带 MT668 8+6",
                    "mine_zone": "underground_main_haulage",
                    "eval_utc": "2026-06-15T10:00:00Z",
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(rw["safety_decision"]["allowed"])
            self.assertFalse(rw["rank_calibration"]["is_ood"])

            status, state = app.dispatch("GET", "/api/lexicon/state")
            self.assertEqual(status, 200)
            self.assertEqual(state["active_edition"]["version_num"], 1)

            status, pub = app.dispatch(
                "POST",
                "/api/lexicon/publish",
                {
                    "expected_version": 1,
                    "payload": {"aliases": [], "cover_compounds": {}},
                    "author": "api-admin",
                    "note": "v2 test",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(pub["edition"]["version_num"], 2)

            status, rb = app.dispatch(
                "POST",
                "/api/lexicon/rollback",
                {
                    "expected_version": 2,
                    "target_version": 1,
                    "author": "api-admin",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(rb["edition"]["version_num"], 3)

            status, probe = app.dispatch("POST", "/api/belt/probe", {"k": 3})
            self.assertEqual(status, 200)
            self.assertEqual(probe["valid_queries"], 3)

            status, chain = app.dispatch("GET", "/api/receipts/chain?limit=10")
            self.assertEqual(status, 200)
            self.assertTrue(chain["summary"]["verification"]["valid"])
        finally:
            app.engine.close()

    def test_http_invalid_requests_return_400_and_stale_returns_409(self) -> None:
        app = create_app(db_path=self.db_path)
        try:
            for method, path, body in [
                ("POST", "/api/belt/normalize", {"query": "   "}),
                ("POST", "/api/belt/rewrite", {"query": "NN200", "beam_width": 0}),
                ("POST", "/api/belt/rewrite", {"query": "NN200", "temperature": -1}),
                ("POST", "/api/belt/antistatic-check", {"query": "PVG1000", "mine_zone": "underground_gassy", "surface_resistance_ohm": -5}),
                ("POST", "/api/belt/antistatic-check", {"query": "PVG1000", "mine_zone": "underground_gassy", "eval_utc": "2026-06-01T00:00:00"}),
                ("POST", "/api/belt/probe", {"k": 0}),
                ("GET", "/api/receipts/chain?limit=abc", None),
            ]:
                status, err = app.dispatch(method, path, body)
                self.assertEqual(status, 400, f"Expected 400 for {path} {body}, got {status}: {err}")
                self.assertIn("error", err)

            # Stale publish returns 409.
            status, conflict = app.dispatch(
                "POST",
                "/api/lexicon/publish",
                {"expected_version": 0, "payload": {"aliases": []}, "author": "stale"},
            )
            self.assertEqual(status, 409)
            self.assertEqual(conflict["reason_code"], "STALE_EDITION_VERSION")
        finally:
            app.engine.close()

    def test_cli_subcommands_execute_cleanly(self) -> None:
        for argv in [
            ["--db", str(self.db_path), "demo"],
            ["--db", str(self.db_path), "degraded"],
            ["--db", str(self.db_path), "rewrite", "--query", "６层ＮＮ２００ 6+4", "--zone", "underground_gassy"],
            ["--db", str(self.db_path), "lexicon", "state"],
            ["--db", str(self.db_path), "probe", "--k", "3"],
        ]:
            code, payload = run_cli(argv)
            self.assertEqual(code, 0, f"CLI failed for {argv}: {payload}")

    def test_atomic_receipt_export_persists_valid_bundle(self) -> None:
        engine = ConveyorBeltEngine(db_path=self.db_path)
        try:
            engine.rewrite_query("ST1600 MT668 6+4", mine_zone="underground_gassy", eval_utc="2026-06-10T00:00:00Z")
            export_path = Path(self.tmp_dir.name) / "audit_export.json"
            res = engine.get_receipt_chain(limit=50, export_path=export_path)
            self.assertEqual(res["exported_to"], str(export_path))
            data = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertTrue(data["verification"]["valid"])
            self.assertGreaterEqual(len(data["entries"]), 1)
        finally:
            engine.close()

    def test_surface_coking_allows_epdm_heat_resistant_while_underground_blocks(self) -> None:
        engine = ConveyorBeltEngine(db_path=self.db_path)
        try:
            ug = engine.check_antistatic(
                "5层EP300聚酯帆布 三元乙丙耐热胶 T3 6+4",
                mine_zone="underground_gassy",
                eval_utc="2026-06-15T10:00:00Z",
            )
            self.assertFalse(ug["safety_decision"]["allowed"])

            surf = engine.check_antistatic(
                "5层EP300聚酯帆布 三元乙丙耐热胶 T3 6+4",
                mine_zone="surface_coking",
                eval_utc="2026-06-15T10:00:00Z",
            )
            self.assertTrue(surf["safety_decision"]["allowed"])
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
