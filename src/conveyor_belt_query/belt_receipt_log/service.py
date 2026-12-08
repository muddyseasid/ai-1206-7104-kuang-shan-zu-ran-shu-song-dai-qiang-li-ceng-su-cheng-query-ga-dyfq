"""SHA-256 hash-chain receipt logger with config_hash summary cache and atomic export."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from conveyor_belt_query.belt_receipt_log.contracts import (
    GENESIS_HASH,
    ChainVerificationReport,
    ReceiptChainIntegrityError,
    ReceiptChainSummary,
    ReceiptEntry,
)
from conveyor_belt_query.belt_sqlite_store import (
    BeltSqliteStore,
    atomic_write_json,
    canonical_sha256,
    utc_now_iso,
)


def _compute_entry_hash(
    seq_no: int,
    receipt_id: str,
    prev_hash: str,
    config_hash: str,
    event_type: str,
    payload: dict[str, Any],
    created_utc: str,
) -> str:
    return canonical_sha256(
        {
            "seq_no": seq_no,
            "receipt_id": receipt_id,
            "prev_hash": prev_hash,
            "config_hash": config_hash,
            "event_type": event_type,
            "payload": payload,
            "created_utc": created_utc,
        }
    )


class BeltReceiptLogger:
    """Maintains an append-only SHA-256 hash chain and config-bound audit cache."""

    def __init__(self, store: BeltSqliteStore) -> None:
        self.store = store
        self._active_config_hash = ""
        self._summary_cache: dict[str, ReceiptChainSummary] = {}
        self._invalidation_count = 0
        self._last_invalidation_reason = ""

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_cache(self, new_config_hash: str, reason: str = "lexicon_update") -> int:
        """Invalidate config-bound summary cache upon lexicon edition transition."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        self._last_invalidation_reason = reason
        return cleared

    def cache_stats(self) -> dict[str, object]:
        return {
            "active_config_hash": self._active_config_hash,
            "cached_summaries": len(self._summary_cache),
            "invalidation_count": self._invalidation_count,
            "last_invalidation_reason": self._last_invalidation_reason,
        }

    def append_receipt(
        self,
        event_type: str,
        config_hash: str,
        payload: dict[str, Any],
        receipt_id: str | None = None,
    ) -> ReceiptEntry:
        """Append a new receipt linked to the previous entry's SHA-256 hash."""
        if not event_type.strip():
            raise ValueError("event_type must be non-empty")
        rid = receipt_id or f"rcpt-{uuid.uuid4().hex[:16]}"
        created_utc = utc_now_iso()
        norm_payload = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))

        with self.store.begin_immediate() as conn:
            last_row = conn.execute(
                "SELECT seq_no, entry_hash FROM receipt_chain ORDER BY seq_no DESC LIMIT 1;"
            ).fetchone()
            seq_no = int(last_row["seq_no"]) + 1 if last_row else 1
            prev_hash = str(last_row["entry_hash"]) if last_row else GENESIS_HASH
            entry_hash = _compute_entry_hash(
                seq_no=seq_no,
                receipt_id=rid,
                prev_hash=prev_hash,
                config_hash=config_hash,
                event_type=event_type,
                payload=norm_payload,
                created_utc=created_utc,
            )
            conn.execute(
                """
                INSERT INTO receipt_chain (
                    seq_no, receipt_id, prev_hash, entry_hash,
                    config_hash, event_type, payload_json, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    seq_no,
                    rid,
                    prev_hash,
                    entry_hash,
                    config_hash,
                    event_type,
                    json.dumps(norm_payload, ensure_ascii=False, sort_keys=True),
                    created_utc,
                ),
            )

        # New entry invalidates cached counts for that config_hash.
        self._summary_cache.pop(config_hash, None)
        return ReceiptEntry(
            seq_no=seq_no,
            receipt_id=rid,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            config_hash=config_hash,
            event_type=event_type,
            payload=norm_payload,
            created_utc=created_utc,
        )

    def list_receipts(self, limit: int = 100) -> tuple[ReceiptEntry, ...]:
        """Return recent receipt entries ordered by sequence number ascending."""
        if limit < 1:
            raise ValueError("limit must be >= 1")
        with self.store.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM receipt_chain ORDER BY seq_no DESC LIMIT ?
                ) sub ORDER BY seq_no ASC;
                """,
                (limit,),
            ).fetchall()
            return tuple(
                ReceiptEntry(
                    seq_no=int(r["seq_no"]),
                    receipt_id=str(r["receipt_id"]),
                    prev_hash=str(r["prev_hash"]),
                    entry_hash=str(r["entry_hash"]),
                    config_hash=str(r["config_hash"]),
                    event_type=str(r["event_type"]),
                    payload=json.loads(r["payload_json"]),
                    created_utc=str(r["created_utc"]),
                )
                for r in rows
            )

    def verify_chain(self) -> ChainVerificationReport:
        """Verify contiguous seq_no, prev_hash linkage, and SHA-256 digests."""
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM receipt_chain ORDER BY seq_no ASC;"
            ).fetchall()

        expected_prev = GENESIS_HASH
        expected_seq = 1
        head_hash = GENESIS_HASH
        for row in rows:
            seq_no = int(row["seq_no"])
            if seq_no != expected_seq:
                return ChainVerificationReport(
                    valid=False,
                    checked_count=expected_seq - 1,
                    head_hash=head_hash,
                    broken_seq_no=seq_no,
                    reason_code="SEQUENCE_GAP_DETECTED",
                )
            if str(row["prev_hash"]) != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    checked_count=seq_no - 1,
                    head_hash=head_hash,
                    broken_seq_no=seq_no,
                    reason_code="PREV_HASH_MISMATCH",
                )
            payload = json.loads(row["payload_json"])
            recomputed = _compute_entry_hash(
                seq_no=seq_no,
                receipt_id=str(row["receipt_id"]),
                prev_hash=str(row["prev_hash"]),
                config_hash=str(row["config_hash"]),
                event_type=str(row["event_type"]),
                payload=payload,
                created_utc=str(row["created_utc"]),
            )
            if recomputed != str(row["entry_hash"]):
                return ChainVerificationReport(
                    valid=False,
                    checked_count=seq_no - 1,
                    head_hash=head_hash,
                    broken_seq_no=seq_no,
                    reason_code="ENTRY_HASH_TAMPERED",
                )
            expected_prev = recomputed
            head_hash = recomputed
            expected_seq += 1

        return ChainVerificationReport(
            valid=True,
            checked_count=len(rows),
            head_hash=head_hash,
            broken_seq_no=None,
            reason_code="CHAIN_VERIFIED_OK",
        )

    def get_summary(self, config_hash: str) -> ReceiptChainSummary:
        """Return config_hash-bound summary (serving from cache on matching config_hash)."""
        if config_hash and self._active_config_hash and config_hash != self._active_config_hash:
            self.invalidate_cache(config_hash, reason="config_hash_drift_detected")
        elif config_hash and not self._active_config_hash:
            self._active_config_hash = config_hash

        cached = self._summary_cache.get(config_hash)
        if cached is not None:
            return ReceiptChainSummary(
                config_hash=cached.config_hash,
                total_entries=cached.total_entries,
                entries_for_config=cached.entries_for_config,
                event_counts=dict(cached.event_counts),
                verification=cached.verification,
                cache_hit=True,
            )

        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT config_hash, event_type FROM receipt_chain ORDER BY seq_no ASC;"
            ).fetchall()

        total_entries = len(rows)
        counts: Counter[str] = Counter()
        for_config = 0
        for row in rows:
            counts[str(row["event_type"])] += 1
            if str(row["config_hash"]) == config_hash:
                for_config += 1
        verification = self.verify_chain()

        summary = ReceiptChainSummary(
            config_hash=config_hash,
            total_entries=total_entries,
            entries_for_config=for_config,
            event_counts=dict(sorted(counts.items())),
            verification=verification,
            cache_hit=False,
        )
        if config_hash:
            self._summary_cache[config_hash] = summary
        return summary

    def export_atomic_json(
        self,
        output_path: Path | str,
        config_hash: str,
        strict_verify: bool = True,
    ) -> Path:
        """Verify receipt chain and atomically export JSON bundle to disk."""
        verification = self.verify_chain()
        if strict_verify and not verification.valid:
            raise ReceiptChainIntegrityError(
                f"Refusing export: {verification.reason_code} at seq {verification.broken_seq_no}"
            )
        entries = self.list_receipts(limit=100000)
        summary = self.get_summary(config_hash)
        bundle = {
            "exported_utc": utc_now_iso(),
            "verification": verification.to_dict(),
            "summary": summary.to_dict(),
            "entries": [entry.to_dict() for entry in entries],
        }
        return atomic_write_json(output_path, bundle)
