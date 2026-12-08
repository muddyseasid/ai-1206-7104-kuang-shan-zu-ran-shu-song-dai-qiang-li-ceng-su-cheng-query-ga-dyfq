"""Unit tests for belt_receipt_log SHA-256 hash chain and atomic JSON export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from conveyor_belt_query.belt_receipt_log import (
    GENESIS_HASH,
    BeltReceiptLogger,
    ReceiptChainIntegrityError,
)
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore


class TestBeltReceiptLog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "receipts.sqlite"
        self.store = BeltSqliteStore(self.db_path)
        self.logger = BeltReceiptLogger(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_hash_chain_links_from_genesis_and_verifies(self) -> None:
        e1 = self.logger.append_receipt("REWRITE", "cfg-1", {"query": "NN200"})
        e2 = self.logger.append_receipt("SAFETY_BLOCK", "cfg-1", {"reason": "NON_FR"})
        e3 = self.logger.append_receipt("LEXICON_PUBLISH", "cfg-2", {"version": 2})

        self.assertEqual(e1.prev_hash, GENESIS_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        self.assertEqual(e3.prev_hash, e2.entry_hash)

        report = self.logger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.checked_count, 3)
        self.assertEqual(report.head_hash, e3.entry_hash)
        self.assertIsNone(report.broken_seq_no)

    def test_detects_payload_tampering_in_sqlite(self) -> None:
        self.logger.append_receipt("REWRITE", "cfg-1", {"allowed": True})
        self.logger.append_receipt("REWRITE", "cfg-1", {"allowed": False})

        with self.store.begin_immediate() as conn:
            conn.execute(
                "UPDATE receipt_chain SET payload_json = ? WHERE seq_no = 1;",
                ('{"allowed":false}',),
            )

        report = self.logger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq_no, 1)
        self.assertEqual(report.reason_code, "ENTRY_HASH_TAMPERED")

    def test_detects_broken_prev_hash_link(self) -> None:
        self.logger.append_receipt("REWRITE", "cfg-1", {"seq": 1})
        self.logger.append_receipt("REWRITE", "cfg-1", {"seq": 2})
        with self.store.begin_immediate() as conn:
            conn.execute(
                "UPDATE receipt_chain SET prev_hash = ? WHERE seq_no = 2;",
                ("f" * 64,),
            )
        report = self.logger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq_no, 2)
        self.assertEqual(report.reason_code, "PREV_HASH_MISMATCH")

    def test_config_hash_summary_cache_and_invalidation(self) -> None:
        self.logger.append_receipt("REWRITE", "cfg-v1", {"a": 1})
        s1 = self.logger.get_summary("cfg-v1")
        s2 = self.logger.get_summary("cfg-v1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s1.entries_for_config, 1)

        self.logger.invalidate_cache("cfg-v2", "publish")
        s3 = self.logger.get_summary("cfg-v2")
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.entries_for_config, 0)
        self.assertEqual(s3.total_entries, 1)

    def test_atomic_json_export_and_strict_verify_refusal(self) -> None:
        self.logger.append_receipt("REWRITE", "cfg-1", {"ok": True})
        out_file = Path(self.tmp_dir.name) / "export" / "chain.json"
        written = self.logger.export_atomic_json(out_file, "cfg-1")
        self.assertTrue(written.is_file())
        loaded = json.loads(written.read_text(encoding="utf-8"))
        self.assertTrue(loaded["verification"]["valid"])
        self.assertEqual(len(loaded["entries"]), 1)

        with self.store.begin_immediate() as conn:
            conn.execute("UPDATE receipt_chain SET entry_hash = 'tampered' WHERE seq_no = 1;")
        with self.assertRaises(ReceiptChainIntegrityError):
            self.logger.export_atomic_json(out_file, "cfg-1", strict_verify=True)

    def test_list_receipts_respects_limit_and_rejects_invalid_inputs(self) -> None:
        for idx in range(5):
            self.logger.append_receipt("REWRITE", "cfg-1", {"idx": idx})
        tail = self.logger.list_receipts(limit=2)
        self.assertEqual([e.seq_no for e in tail], [4, 5])
        with self.assertRaises(ValueError):
            self.logger.append_receipt("  ", "cfg-1", {})
        with self.assertRaises(ValueError):
            self.logger.list_receipts(limit=0)


if __name__ == "__main__":
    unittest.main()
