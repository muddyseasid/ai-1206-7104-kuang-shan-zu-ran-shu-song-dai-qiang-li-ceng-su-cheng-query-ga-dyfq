"""Public contracts for SHA-256 hash-chain receipt logging and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


GENESIS_HASH = "0" * 64


class ReceiptChainIntegrityError(RuntimeError):
    """Raised when SHA-256 hash-chain verification detects tampering or broken linkage."""


@dataclass(frozen=True)
class ReceiptEntry:
    """Single immutable audit receipt entry linked to its predecessor by SHA-256."""

    seq_no: int
    receipt_id: str
    prev_hash: str
    entry_hash: str
    config_hash: str
    event_type: str
    payload: dict[str, Any]
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "receipt_id": self.receipt_id,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "config_hash": self.config_hash,
            "event_type": self.event_type,
            "payload": self.payload,
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class ChainVerificationReport:
    """Verification outcome across the persisted SHA-256 receipt chain."""

    valid: bool
    checked_count: int
    head_hash: str
    broken_seq_no: int | None
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_count": self.checked_count,
            "head_hash": self.head_hash,
            "broken_seq_no": self.broken_seq_no,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class ReceiptChainSummary:
    """Config-hash-bound summary of audit receipts."""

    config_hash: str
    total_entries: int
    entries_for_config: int
    event_counts: dict[str, int] = field(default_factory=dict)
    verification: ChainVerificationReport | None = None
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "total_entries": self.total_entries,
            "entries_for_config": self.entries_for_config,
            "event_counts": dict(self.event_counts),
            "verification": self.verification.to_dict() if self.verification else None,
            "cache_hit": self.cache_hit,
        }
