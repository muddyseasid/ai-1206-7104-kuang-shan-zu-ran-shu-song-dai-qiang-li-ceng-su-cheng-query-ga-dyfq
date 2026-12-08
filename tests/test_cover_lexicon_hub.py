"""Unit tests for cover_lexicon_hub SQLite WAL optimistic locking & cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from conveyor_belt_query.antistatic_gate import AntistaticSafetyGate
from conveyor_belt_query.belt_receipt_log import BeltReceiptLogger
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore
from conveyor_belt_query.cover_lexicon_hub import (
    CoverLexiconHub,
    EditionNotFoundError,
    StaleEditionError,
    compute_lexicon_config_hash,
)
from conveyor_belt_query.rubber_alias_tree import AliasEdge, RubberAliasTreeEngine


class TestCoverLexiconHub(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "lexicon.sqlite"
        self.store = BeltSqliteStore(self.db_path)
        self.hub = CoverLexiconHub(self.store)
        self.seed_payload = {
            "edition_tag": "seed-v1",
            "aliases": [
                {"src": "尼龙带", "dst": "NN锦纶帆布", "weight": 0.95, "safety_class": "MT914", "category": "carcass"}
            ],
            "cover_compounds": {"CR氯丁阻燃抗静电覆胶": {"flame_grade": "MT914"}},
        }
        self.windows = [
            {
                "window_id": "WIN-1",
                "mine_domain": "underground_gassy",
                "rule_code": "FR_MIN",
                "max_surface_ohm": 3.0e8,
                "allowed_grades": ["MT914", "MT668"],
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "priority": 100,
            }
        ]
        self.hub.ensure_seeded(self.seed_payload, self.windows)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_stale_publish_rejected_and_broadcast_invalidates(self) -> None:
        alias_engine = RubberAliasTreeEngine()
        gate = AntistaticSafetyGate()
        logger = BeltReceiptLogger(self.store)

        self.hub.register_subscriber("rubber_alias_tree", lambda ev: alias_engine.invalidate_cache(ev.new_config_hash, ev.reason))
        self.hub.register_subscriber("antistatic_gate", lambda ev: gate.invalidate_cache(ev.new_config_hash, ev.reason))
        self.hub.register_subscriber("belt_receipt_log", lambda ev: logger.invalidate_cache(ev.new_config_hash, ev.reason))

        v1 = self.hub.get_active_edition()
        alias_engine.build_rewrite_tree(["尼龙带"], [AliasEdge("尼龙带", "NN锦纶帆布", 0.95)], v1.config_hash)
        self.assertEqual(alias_engine.cache_stats()["cached_entries"], 1)

        pub = self.hub.publish_edition(
            expected_version=1,
            payload={
                "aliases": self.seed_payload["aliases"] + [
                    {"src": "阻燃钢丝带", "dst": "ST/S阻燃钢丝绳芯带", "weight": 0.97, "safety_class": "MT668", "category": "carcass"}
                ],
                "cover_compounds": self.seed_payload["cover_compounds"],
            },
            author="miner-lead",
            note="Add steel cord alias",
        )
        self.assertEqual(pub.edition.version_num, 2)
        self.assertNotEqual(pub.edition.config_hash, v1.config_hash)
        self.assertEqual(set(pub.invalidated_modules), {"rubber_alias_tree", "antistatic_gate", "belt_receipt_log"})
        self.assertEqual(alias_engine.invalidation_count, 1)
        self.assertEqual(gate.invalidation_count, 1)
        self.assertEqual(logger.invalidation_count, 1)
        self.assertEqual(alias_engine.cache_stats()["cached_entries"], 0)

        # Stale expected_version=1 must fail with StaleEditionError without overwriting v2.
        with self.assertRaises(StaleEditionError) as ctx:
            self.hub.publish_edition(
                expected_version=1,
                payload=self.seed_payload,
                author="stale-client",
                note="Attempt stale overwrite",
            )
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.hub.get_active_edition().version_num, 2)

    def test_rollback_restores_payload_and_bumps_version_monotonically(self) -> None:
        v2_payload = {"aliases": [], "cover_compounds": {}}
        self.hub.publish_edition(expected_version=1, payload=v2_payload, author="op1", note="v2")
        rb = self.hub.rollback_edition(expected_version=2, target_version=1, author="op2", note="revert to v1")
        self.assertEqual(rb.edition.version_num, 3)
        self.assertEqual(rb.edition.payload["aliases"], self.seed_payload["aliases"])
        history = self.hub.list_editions()
        self.assertEqual([e.version_num for e in history], [1, 2, 3])

    def test_rollback_stale_or_missing_target_rejected(self) -> None:
        with self.assertRaises(EditionNotFoundError):
            self.hub.rollback_edition(expected_version=1, target_version=99, author="op")
        with self.assertRaises(ValueError):
            self.hub.rollback_edition(expected_version=1, target_version=1, author="op")

    def test_deterministic_config_hash_insensitive_to_window_order(self) -> None:
        w_rev = [
            {"window_id": "W-B", "mine_domain": "a"},
            {"window_id": "W-A", "mine_domain": "b"},
        ]
        w_fwd = [
            {"window_id": "W-A", "mine_domain": "b"},
            {"window_id": "W-B", "mine_domain": "a"},
        ]
        h1 = compute_lexicon_config_hash(2, self.seed_payload, w_fwd)
        h2 = compute_lexicon_config_hash(2, self.seed_payload, w_rev)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 16)

    def test_seed_is_idempotent_across_restarts(self) -> None:
        second_seed = self.hub.ensure_seeded({"aliases": [], "cover_compounds": {}}, [])
        self.assertEqual(second_seed.version_num, 1)
        self.assertEqual(len(second_seed.payload["aliases"]), 1)

    def test_wal_journal_mode_enabled_for_file_db(self) -> None:
        with self.store.connection() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")


if __name__ == "__main__":
    unittest.main()
