"""Tests for rollback orders (回滚单), targeted recommendation holds, publish window
validation, per-edition window restoration, and concurrent config-version consistency."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from conveyor_belt_query.antistatic_gate import (
    SafetyWindowPublishError,
    validate_publish_windows,
)
from conveyor_belt_query.belt_engine import ConveyorBeltEngine
from conveyor_belt_query.cover_lexicon_hub import CoverLexiconHub, compute_lexicon_config_hash
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore
from conveyor_belt_query.rollback_ticket import (
    HOLD_REASON_NEW_COMMON_NAME_LOST,
    HOLD_REASON_TEMPORARY_WINDOW_REMOVED,
    RecommendationHoldRegistry,
    RecommendationHold,
)
from conveyor_belt_query.cli import run_cli
from conveyor_belt_query.server import BeltHttpApp

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "sample_data" / "rollback_scenario.json").read_text(encoding="utf-8"))
SEED_CFG = json.loads((ROOT / "configs" / "cover_lexicon_seed.json").read_text(encoding="utf-8"))
POLICY_CFG = json.loads((ROOT / "configs" / "belt_safety_policy.json").read_text(encoding="utf-8"))


def scenario_payload() -> dict:
    return {
        "edition_tag": "emergency-repair-v2",
        "aliases": list(SEED_CFG["aliases"]) + list(SCENARIO["added_aliases"]),
        "cover_compounds": dict(SEED_CFG["cover_compounds"]),
    }


def scenario_windows() -> list[dict]:
    return list(POLICY_CFG["safety_windows"]) + list(SCENARIO["temporary_windows"])


def build_scenario_engine(db_path: Path) -> tuple[ConveyorBeltEngine, dict]:
    engine = ConveyorBeltEngine(db_path=db_path)
    active = engine.lexicon_hub.get_active_edition()
    pub = engine.publish_lexicon(
        expected_version=active.version_num,
        payload=scenario_payload(),
        author="mine-safety-duty-officer",
        note="抢修期间发布临时禁令与新版俗称",
        safety_windows=scenario_windows(),
    )
    return engine, pub


class TestPublishWindowValidation(unittest.TestCase):
    def test_regular_overlap_and_inverted_bounds_rejected_by_validator(self) -> None:
        overlapping = [
            {"window_id": "A", "mine_domain": "underground_gassy", "allowed_grades": ["MT914"],
             "start_utc": "2026-01-01T00:00:00Z", "end_utc": "2027-01-01T00:00:00Z"},
            {"window_id": "B", "mine_domain": "underground_gassy", "allowed_grades": ["MT668"],
             "start_utc": "2026-06-01T00:00:00Z", "end_utc": "2026-12-31T00:00:00Z"},
        ]
        with self.assertRaises(SafetyWindowPublishError) as ctx:
            validate_publish_windows(overlapping)
        self.assertEqual(ctx.exception.reason_code, "SAFETY_WINDOW_REGULAR_OVERLAP")
        self.assertEqual(ctx.exception.details["window_a"], "A")
        self.assertEqual(ctx.exception.details["window_b"], "B")

        inverted = [
            {"window_id": "C", "mine_domain": "underground_main_haulage", "allowed_grades": ["MT668"],
             "start_utc": "2026-07-01T00:00:00Z", "end_utc": "2026-06-01T00:00:00Z"},
        ]
        with self.assertRaises(SafetyWindowPublishError) as ctx2:
            validate_publish_windows(inverted)
        self.assertEqual(ctx2.exception.reason_code, "SAFETY_WINDOW_BOUNDS_INVERTED")

        naive_ts = [
            {"window_id": "D", "mine_domain": "coal_prep_plant", "allowed_grades": ["MT914"],
             "start_utc": "2026-01-01T00:00:00", "end_utc": "2027-01-01T00:00:00"},
        ]
        with self.assertRaises(SafetyWindowPublishError) as ctx3:
            validate_publish_windows(naive_ts)
        self.assertEqual(ctx3.exception.reason_code, "SAFETY_WINDOW_TIMESTAMP_INVALID")

    def test_adjacent_cross_domain_and_regular_temporary_overlap_allowed(self) -> None:
        # Adjacent half-open endpoints do not overlap.
        adjacent = [
            {"window_id": "A", "mine_domain": "underground_gassy", "allowed_grades": ["MT914"],
             "start_utc": "2026-01-01T00:00:00Z", "end_utc": "2026-06-01T00:00:00Z", "window_kind": "regular"},
            {"window_id": "B", "mine_domain": "underground_gassy", "allowed_grades": ["MT668"],
             "start_utc": "2026-06-01T00:00:00Z", "end_utc": "2027-01-01T00:00:00Z", "window_kind": "regular"},
        ]
        self.assertEqual(len(validate_publish_windows(adjacent)), 2)

        # Same time interval but different mining areas.
        cross_domain = [dict(adjacent[0], window_id="A", mine_domain="underground_gassy"),
                        dict(adjacent[1], window_id="B", mine_domain="coal_prep_plant",
                             start_utc="2026-01-01T00:00:00Z", end_utc="2027-01-01T00:00:00Z")]
        self.assertEqual(len(validate_publish_windows(cross_domain)), 2)

        # A temporary prohibition may layer over a regular window (gate adjudicates with conflicts).
        layered = [
            {"window_id": "REG", "mine_domain": "underground_gassy", "allowed_grades": ["MT914", "MT668"],
             "start_utc": "2026-01-01T00:00:00Z", "end_utc": "2027-01-01T00:00:00Z", "window_kind": "regular"},
            {"window_id": "TEMP", "mine_domain": "underground_gassy", "allowed_grades": ["MT668"],
             "start_utc": "2026-12-07T00:00:00Z", "end_utc": "2026-12-12T00:00:00Z", "window_kind": "temporary"},
        ]
        normalized = validate_publish_windows(layered)
        self.assertEqual({w["window_kind"] for w in normalized}, {"regular", "temporary"})

    def test_http_publish_rejects_bad_windows_with_400_and_keeps_version(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = BeltHttpApp(ConveyorBeltEngine(db_path=Path(tmp.name) / "val.sqlite"))
        self.addCleanup(app.engine.close)

        for attempt in SCENARIO["invalid_publish_attempts"]:
            status, body = app.dispatch(
                "POST",
                "/api/lexicon/publish",
                {
                    "expected_version": 1,
                    "payload": scenario_payload(),
                    "author": "bad-publisher",
                    "safety_windows": attempt["windows"],
                },
            )
            self.assertEqual(status, 400, (attempt["case_id"], status, body))
            self.assertEqual(body["reason_code"], attempt["expect_reason_code"], body)

        status, state = app.dispatch("GET", "/api/lexicon/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["active_edition"]["version_num"], 1)

    def test_hub_publish_raises_before_mutation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BeltSqliteStore(Path(tmp.name) / "hubval.sqlite")
        self.addCleanup(store.close)
        hub = CoverLexiconHub(store)
        hub.ensure_seeded({"aliases": [], "cover_compounds": {}}, POLICY_CFG["safety_windows"])
        bad = [
            {"window_id": "R1", "mine_domain": "underground_gassy", "allowed_grades": ["MT914"],
             "start_utc": "2026-01-01T00:00:00Z", "end_utc": "2027-01-01T00:00:00Z"},
            {"window_id": "R2", "mine_domain": "underground_gassy", "allowed_grades": ["MT668"],
             "start_utc": "2026-05-01T00:00:00Z", "end_utc": "2026-08-01T00:00:00Z"},
        ]
        with self.assertRaises(SafetyWindowPublishError):
            hub.publish_edition(expected_version=1, payload={"aliases": [], "cover_compounds": {}},
                                author="x", safety_windows=bad)
        self.assertEqual(hub.get_active_edition().version_num, 1)


class TestRollbackTicketScenario(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "rollback.sqlite"
        self.engine, self.pub = build_scenario_engine(self.db_path)

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def _rollback(self) -> dict:
        return self.engine.rollback_lexicon(
            expected_version=self.pub["edition"]["version_num"],
            target_version=SCENARIO["target_version"],
            author=SCENARIO["rollback_author"],
            note=SCENARIO["rollback_note"],
            assessment_utc=SCENARIO["today_utc"],
        )

    def test_ticket_restores_target_regular_windows_with_original_periods(self) -> None:
        rb = self._rollback()
        ticket = rb["rollback_ticket"]

        self.assertEqual(rb["edition"]["version_num"], 3)
        self.assertEqual(ticket["ticket_type"], "LEXICON_ROLLBACK_ORDER")
        self.assertEqual(ticket["from_version"], 2)
        self.assertEqual(ticket["target_version"], 1)
        self.assertEqual(ticket["active_version"], 3)
        self.assertEqual(ticket["config_hash"], rb["edition"]["config_hash"])
        self.assertEqual(ticket["from_config_hash"], self.pub["edition"]["config_hash"])

        effective_ids = {w["window_id"] for w in ticket["effective_safety_windows"]}
        self.assertEqual(effective_ids, {w["window_id"] for w in POLICY_CFG["safety_windows"]})
        self.assertNotIn("WIN-UG-EMERG-BAN-202612", effective_ids)

        gassy = next(w for w in ticket["effective_safety_windows"]
                     if w["window_id"] == "WIN-UG-GASSY-2026H2")
        self.assertEqual(gassy["start_utc"], "2026-01-01T00:00:00Z")
        self.assertEqual(gassy["end_utc"], "2027-01-01T00:00:00Z")
        self.assertEqual(gassy["window_kind"], "regular")

        changes = {(c["change"], c["window_id"]): c for c in ticket["window_changes"]}
        removed_temp = changes[("REMOVED", "WIN-UG-EMERG-BAN-202612")]
        self.assertEqual(removed_temp["window_kind"], "temporary")
        self.assertIn("暂缓", removed_temp["detail"])
        self.assertEqual(changes[("UNCHANGED", "WIN-UG-GASSY-2026H2")]["change"], "UNCHANGED")

        dropped = {e["src"]: e for e in ticket["alias_changes"]["dropped"]}
        self.assertIn("抢修黑胶", dropped)
        self.assertEqual(dropped["抢修黑胶"]["risk_level"], "HIGH")
        self.assertEqual(dropped["抢修黑胶"]["risk_reason_code"], HOLD_REASON_NEW_COMMON_NAME_LOST)
        self.assertTrue(dropped["抢修黑胶"]["linked_hold_id"])

        holds = ticket["recommendation_holds"]
        term_holds = [h for h in holds if h["scope_type"] == "ALIAS_TERM"]
        window_holds = [h for h in holds if h["scope_type"] == "WINDOW_GRADE_DELTA"]
        self.assertEqual(len(term_holds), 1)
        self.assertEqual(term_holds[0]["match_terms"], ["抢修黑胶"])
        self.assertEqual(set(term_holds[0]["mine_domains"]),
                         {"underground_gassy", "underground_main_haulage", "coal_prep_plant"})
        self.assertEqual(len(window_holds), 1)
        wh = window_holds[0]
        self.assertEqual(wh["reason_code"], HOLD_REASON_TEMPORARY_WINDOW_REMOVED)
        self.assertEqual(wh["source_window_id"], "WIN-UG-EMERG-BAN-202612")
        self.assertEqual(set(wh["affected_grades"]), {"MT914", "PVC"})
        self.assertEqual(wh["valid_start_utc"], "2026-12-07T00:00:00Z")
        self.assertEqual(wh["valid_end_utc"], "2026-12-12T00:00:00Z")

        self.assertEqual(ticket["suspended_search_terms"], ["抢修黑胶"])
        summary = ticket["summary"]
        self.assertEqual(summary["hold_count"], 2)
        self.assertEqual(summary["removed_temporary_window_count"], 1)
        self.assertFalse(summary["mine_wide_suspension"])
        self.assertEqual(summary["recommendation_policy"], "TARGETED_HOLDS_ONLY")

        # Ticket and holds are persisted and visible through state/repository.
        fetched = self.engine.get_rollback_ticket(ticket["ticket_id"])
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["ticket_id"], ticket["ticket_id"])
        state = self.engine.get_lexicon_state()
        self.assertEqual(len(state["rollback_tickets"]), 1)
        self.assertEqual(len(state["active_recommendation_holds"]), 2)
        self.assertTrue(self.engine.receipt_log.verify_chain().valid)
        self.assertIn("receipt_hash", rb)

    def test_probe_queries_judge_targeted_suspension(self) -> None:
        self._rollback()
        for case in SCENARIO["probe_queries"]:
            res = self.engine.rewrite_query(
                raw_query=case["query"],
                mine_zone=case["mine_zone"],
                eval_utc=case["eval_utc"],
                surface_resistance_ohm=case.get("surface_resistance_ohm"),
            )
            self.assertEqual(
                res["recommendation_suspended"],
                case["expect_suspended"],
                msg=f"{case['case_id']} hold mismatch: {res['recommendation_hold']}",
            )
            if case.get("expect_reason_code"):
                self.assertIn(
                    case["expect_reason_code"],
                    res["recommendation_hold"]["reason_codes"],
                    msg=case["case_id"],
                )
            if case.get("expect_safety_allowed"):
                self.assertTrue(
                    res["safety_decision"]["allowed"],
                    msg=f"{case['case_id']} gate: {res['safety_decision']['reason_codes']}",
                )
            # Rewrite result, gate receipt-hash config and audit receipt all share one version.
            self.assertEqual(res["config_hash"], res["safety_decision"]["config_hash"])
            receipts = self.engine.receipt_log.list_receipts(limit=100000)
            receipt = next(e for e in receipts if e.seq_no == res["receipt_seq"])
            self.assertEqual(receipt.config_hash, res["config_hash"])
            self.assertEqual(receipt.event_type, "BELT_QUERY_REWRITE")
            self.assertIn(
                res["recommendation_suspended"],
                (receipt.payload.get("recommendation_suspended"),),
            )

    def test_http_rollback_returns_ticket_and_rewrite_enforces_hold(self) -> None:
        app = BeltHttpApp(self.engine)
        status, body = app.dispatch(
            "POST",
            "/api/lexicon/rollback",
            {
                "expected_version": 2,
                "target_version": 1,
                "author": SCENARIO["rollback_author"],
                "note": SCENARIO["rollback_note"],
                "assessment_utc": SCENARIO["today_utc"],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertIn("rollback_ticket", body)
        self.assertEqual(body["rollback_ticket"]["summary"]["hold_count"], 2)

        # Stale rollback lock still yields 409.
        status, conflict = app.dispatch(
            "POST", "/api/lexicon/rollback",
            {"expected_version": 2, "target_version": 1, "author": "late-client"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["reason_code"], "STALE_EDITION_VERSION")

        status, rw = app.dispatch(
            "POST",
            "/api/belt/rewrite",
            {
                "query": "ST2500 钢丝带 抢修黑胶 8+6",
                "mine_zone": "underground_gassy",
                "eval_utc": "2026-12-08T10:00:00Z",
                "surface_resistance_ohm": 2.5e7,
            },
        )
        self.assertEqual(status, 200, rw)
        self.assertTrue(rw["recommendation_suspended"])
        self.assertIn(HOLD_REASON_NEW_COMMON_NAME_LOST, rw["recommendation_hold"]["reason_codes"])
        self.assertEqual(rw["config_hash"], rw["safety_decision"]["config_hash"])

        # Emergency-repair MT668 query is not suspended (no whole-mine stop).
        status, repair = app.dispatch(
            "POST",
            "/api/belt/rewrite",
            {
                "query": "ST2500 钢丝带 MT668 8+6",
                "mine_zone": "underground_gassy",
                "eval_utc": "2026-12-08T10:00:00Z",
                "surface_resistance_ohm": 2.5e7,
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(repair["recommendation_suspended"])
        self.assertTrue(repair["safety_decision"]["allowed"])


class TestEditionWindowSnapshotRestore(unittest.TestCase):
    def test_rollback_restores_original_periods_and_hash_invariant(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BeltSqliteStore(Path(tmp.name) / "snap.sqlite")
        self.addCleanup(store.close)
        hub = CoverLexiconHub(store)
        windows_v1 = [
            {
                "window_id": "WIN-GASSY-REG",
                "mine_domain": "underground_gassy",
                "rule_code": "FR_BASE",
                "max_surface_ohm": 3.0e8,
                "allowed_grades": ["MT914", "MT668"],
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "priority": 100,
            }
        ]
        hub.ensure_seeded({"aliases": [], "cover_compounds": {}}, windows_v1)

        # v2 shortens the regular window and adds a temporary ban.
        windows_v2 = [
            dict(windows_v1[0], end_utc="2026-06-01T00:00:00Z", edition_version=2),
            {
                "window_id": "WIN-GASSY-TEMP",
                "mine_domain": "underground_gassy",
                "rule_code": "TEMP_BAN",
                "max_surface_ohm": 3.0e8,
                "allowed_grades": ["MT668"],
                "start_utc": "2026-05-01T00:00:00Z",
                "end_utc": "2026-06-10T00:00:00Z",
                "window_kind": "temporary",
                "priority": 200,
            },
        ]
        pub = hub.publish_edition(1, {"aliases": [], "cover_compounds": {}}, "op",
                                  note="v2 windows", safety_windows=windows_v2)
        self.assertEqual(pub.edition.version_num, 2)

        rb = hub.rollback_edition(expected_version=2, target_version=1, author="op", note="restore")
        self.assertEqual(rb.edition.version_num, 3)

        live = hub.get_safety_windows()
        self.assertEqual({w["window_id"] for w in live}, {"WIN-GASSY-REG"})
        restored = live[0]
        self.assertEqual(restored["start_utc"], "2026-01-01T00:00:00Z")
        self.assertEqual(restored["end_utc"], "2027-01-01T00:00:00Z")

        snap = hub.load_active_config_snapshot()
        self.assertEqual(snap.version_num, 3)
        self.assertEqual({w["window_id"] for w in snap.windows}, {"WIN-GASSY-REG"})
        # Stored config hash must recompute from the pinned payload + windows.
        self.assertEqual(
            compute_lexicon_config_hash(snap.version_num, snap.payload, list(snap.windows)),
            snap.config_hash,
        )
        for ed in hub.list_editions():
            wins = hub.get_edition_windows(ed.version_num)
            self.assertEqual(
                compute_lexicon_config_hash(ed.version_num, ed.payload, wins),
                ed.config_hash,
                msg=f"hash invariant broken for v{ed.version_num}",
            )

        # Behavior: at 2026-07-01 the shortened v2 window would have expired (fail-closed);
        # the restored v1 window covers the whole year and lets MT914 through.
        from conveyor_belt_query.antistatic_gate import AntistaticSafetyGate, SafetyPolicyWindow
        from conveyor_belt_query.ply_strength_norm import PlyStrengthNormalizer
        spec = PlyStrengthNormalizer().normalize("6层NN200 MT914 6+4")
        gate_obj = AntistaticSafetyGate()
        decision = gate_obj.evaluate(
            spec=spec,
            mine_domain="underground_gassy",
            windows=[SafetyPolicyWindow(
                window_id=w["window_id"], mine_domain=w["mine_domain"], rule_code=w["rule_code"],
                max_surface_ohm=w["max_surface_ohm"], allowed_grades=tuple(w["allowed_grades"]),
                start_utc=w["start_utc"], end_utc=w["end_utc"], edition_version=w["edition_version"],
                priority=w["priority"],
            ) for w in snap.windows],
            eval_timestamp="2026-07-01T00:00:00Z",
            config_hash=snap.config_hash,
            surface_resistance_ohm=4.5e7,
        )
        self.assertTrue(decision.allowed, decision.reason_codes)
        self.assertEqual(decision.matched_window_id, "WIN-GASSY-REG")


class TestHoldRegistryMatcher(unittest.TestCase):
    def _hold(self, **overrides) -> RecommendationHold:
        defaults = dict(
            hold_id="h1", hold_key="k", scope_type="ALIAS_TERM",
            reason_code=HOLD_REASON_NEW_COMMON_NAME_LOST, title="t", detail="d",
            ticket_id="tk", mine_domains=("underground_gassy",), match_terms=("抢修黑胶",),
            affected_grades=(), valid_start_utc=None, valid_end_utc=None,
        )
        defaults.update(overrides)
        return RecommendationHold(**defaults)

    def test_term_matches_cf_and_fullwidth_variants(self) -> None:
        registry = RecommendationHoldRegistry()
        registry.load([self._hold()])
        verdict = registry.match(
            raw_query="﻿ST2500 钢丝带 抢修黑胶 8+6",
            normalized_query="ST2500 钢丝带 抢修黑胶 8+6",
            mine_domain="underground_gassy",
            eval_utc="2026-12-08T10:00:00Z",
            flame_grade="UNSPECIFIED",
        )
        self.assertTrue(verdict.held)
        self.assertEqual(verdict.status, "SUSPENDED")

    def test_domain_scope_excludes_surface(self) -> None:
        registry = RecommendationHoldRegistry()
        registry.load([self._hold(mine_domains=("underground_gassy",))])
        verdict = registry.match(
            raw_query="抢修黑胶", normalized_query="抢修黑胶",
            mine_domain="surface_coking", eval_utc="2026-12-08T10:00:00Z", flame_grade="HEAT_T3",
        )
        self.assertFalse(verdict.held)

    def test_window_hold_half_open_period_and_grade_scope(self) -> None:
        hold = self._hold(
            hold_id="h2", hold_key="W", scope_type="WINDOW_GRADE_DELTA",
            reason_code=HOLD_REASON_TEMPORARY_WINDOW_REMOVED,
            mine_domains=("underground_gassy",), match_terms=(),
            affected_grades=("MT914", "PVC"),
            valid_start_utc="2026-12-07T00:00:00Z",
            valid_end_utc="2026-12-12T00:00:00Z",
        )
        registry = RecommendationHoldRegistry()
        registry.load([hold])

        inside = registry.match(raw_query="NN200 MT914", normalized_query="NN200 MT914",
                                mine_domain="underground_gassy",
                                eval_utc="2026-12-08T00:00:00Z", flame_grade="MT914")
        self.assertTrue(inside.held)

        at_end = registry.match(raw_query="NN200 MT914", normalized_query="NN200 MT914",
                                mine_domain="underground_gassy",
                                eval_utc="2026-12-12T00:00:00Z", flame_grade="MT914")
        self.assertFalse(at_end.held)  # strict half-open [start, end)

        wrong_grade = registry.match(raw_query="ST2500 MT668", normalized_query="ST2500 MT668",
                                     mine_domain="underground_gassy",
                                     eval_utc="2026-12-08T00:00:00Z", flame_grade="MT668")
        self.assertFalse(wrong_grade.held)  # emergency-repair grade stays recommendable


class TestConcurrentRollbackRewriteConsistency(unittest.TestCase):
    def test_concurrent_rewrites_and_transitions_share_one_config_hash(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = ConveyorBeltEngine(db_path=Path(tmp.name) / "conc.sqlite")
        self.addCleanup(engine.close)

        pub = engine.publish_lexicon(
            expected_version=1, payload={"aliases": [], "cover_compounds": {}},
            author="stress", note="empty v2",
        )
        current_version = pub["edition"]["version_num"]
        errors: list[str] = []
        checked = {"n": 0}
        counter_lock = threading.Lock()
        start_barrier = threading.Barrier(7)

        def worker() -> None:
            start_barrier.wait()
            try:
                for _ in range(30):
                    res = engine.rewrite_query(
                        raw_query="ST2500 钢丝带 MT668 8+6",
                        mine_zone="underground_gassy",
                        eval_utc="2026-06-15T10:00:00Z",
                        surface_resistance_ohm=2.5e7,
                    )
                    self.assertEqual(res["config_hash"], res["safety_decision"]["config_hash"])
                    receipts = engine.receipt_log.list_receipts(limit=100000)
                    receipt = next(e for e in receipts if e.seq_no == res["receipt_seq"])
                    self.assertEqual(receipt.config_hash, res["config_hash"])
                    self.assertEqual(res["recommendation_hold"]["status"], "RECOMMENDABLE")
                    with counter_lock:
                        checked["n"] += 1
            except Exception as exc:  # pragma: no cover - reported via assertion below
                errors.append(f"worker: {type(exc).__name__}: {exc}")

        def controller() -> None:
            start_barrier.wait()
            version = current_version
            try:
                for cycle in range(6):
                    p = engine.publish_lexicon(
                        expected_version=version,
                        payload={"aliases": [], "cover_compounds": {}},
                        author="ctrl", note=f"cycle {cycle}",
                    )
                    version = p["edition"]["version_num"]
                    rb = engine.rollback_lexicon(
                        expected_version=version, target_version=1,
                        author="ctrl", note=f"rollback cycle {cycle}",
                    )
                    version = rb["edition"]["version_num"]
            except Exception as exc:  # pragma: no cover
                errors.append(f"controller: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker) for _ in range(6)]
        controller_thread = threading.Thread(target=controller)
        for t in threads:
            t.start()
        controller_thread.start()
        for t in threads:
            t.join(timeout=60)
        controller_thread.join(timeout=60)

        self.assertFalse(errors, errors[:5])
        self.assertEqual(checked["n"], 180)
        self.assertTrue(engine.receipt_log.verify_chain().valid)
        snap = engine.lexicon_hub.load_active_config_snapshot()
        self.assertEqual(
            compute_lexicon_config_hash(snap.version_num, snap.payload, list(snap.windows)),
            snap.config_hash,
        )


class TestCliRollbackTicket(unittest.TestCase):
    def test_cli_publish_rollback_tickets_holds(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "cli.sqlite"
        payload_file = Path(tmp.name) / "payload.json"
        payload_file.write_text(
            json.dumps({"aliases": SCENARIO["added_aliases"], "cover_compounds": {}}),
            encoding="utf-8",
        )

        code, out = run_cli(["--db", str(db), "lexicon", "publish",
                             "--expected-version", "1", "--payload-file", str(payload_file),
                             "--author", "cli-test"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["edition"]["version_num"], 2)

        code, out = run_cli(["--db", str(db), "lexicon", "rollback",
                            "--expected-version", "2", "--target-version", "1",
                            "--author", "cli-test", "--note", "cli rollback"])
        self.assertEqual(code, 0, out)
        self.assertIn("rollback_ticket", out)
        self.assertEqual(out["rollback_ticket"]["target_version"], 1)

        code, out = run_cli(["--db", str(db), "lexicon", "tickets", "--limit", "5"])
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(out["rollback_tickets"]), 1)

        code, out = run_cli(["--db", str(db), "lexicon", "holds"])
        self.assertEqual(code, 0, out)
        # The CLI-published v2 payload only carried the new slang alias (no windows patch);
        # rollback diff drops the seed aliases incl. the two non-FR seed terms, so holds exist.
        self.assertIsInstance(out["active_recommendation_holds"], list)


if __name__ == "__main__":
    unittest.main()
