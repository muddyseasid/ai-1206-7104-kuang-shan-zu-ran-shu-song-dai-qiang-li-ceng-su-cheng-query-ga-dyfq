"""SQLite WAL storage, canonical JSON hashing, and atomic file export utilities."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS lexicon_editions (
    edition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_num INTEGER UNIQUE NOT NULL,
    edition_tag TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    parent_version INTEGER,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    author TEXT NOT NULL,
    created_utc TEXT NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lexicon_active_pointer (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_version INTEGER NOT NULL,
    edition_tag TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS safety_windows (
    window_id TEXT PRIMARY KEY,
    mine_domain TEXT NOT NULL,
    rule_code TEXT NOT NULL,
    max_surface_ohm REAL NOT NULL,
    allowed_grades_json TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    window_kind TEXT NOT NULL DEFAULT 'regular',
    edition_version INTEGER NOT NULL,
    priority INTEGER NOT NULL
);

-- Per-edition immutable safety-window snapshots. A rollback restores the target
-- edition's own regular windows (with their original [start, end) periods).
CREATE TABLE IF NOT EXISTS lexicon_edition_windows (
    version_num INTEGER NOT NULL,
    window_id TEXT NOT NULL,
    mine_domain TEXT NOT NULL,
    rule_code TEXT NOT NULL,
    max_surface_ohm REAL NOT NULL,
    allowed_grades_json TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    window_kind TEXT NOT NULL DEFAULT 'regular',
    edition_version INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    PRIMARY KEY (version_num, window_id)
);

-- Immutable rollback orders (回滚单) issued by /api/lexicon/rollback.
CREATE TABLE IF NOT EXISTS rollback_tickets (
    ticket_id TEXT PRIMARY KEY,
    ticket_json TEXT NOT NULL,
    from_version INTEGER NOT NULL,
    target_version INTEGER NOT NULL,
    active_version INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    author TEXT NOT NULL,
    issued_utc TEXT NOT NULL
);

-- Targeted recommendation-suspension judgments derived from rollback gap analysis.
CREATE TABLE IF NOT EXISTS recommendation_holds (
    hold_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    hold_key TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    mine_domains_json TEXT NOT NULL,
    match_terms_json TEXT NOT NULL,
    affected_grades_json TEXT NOT NULL,
    valid_start_utc TEXT,
    valid_end_utc TEXT,
    source_window_id TEXT,
    source_alias_src TEXT,
    created_utc TEXT NOT NULL,
    lifted_utc TEXT,
    lift_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_recommendation_holds_status
    ON recommendation_holds(status);

CREATE TABLE IF NOT EXISTS receipt_chain (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT UNIQUE NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_utc TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing Z."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_json(data: Any) -> str:
    """Serialize Python objects deterministically for hashing and persistence."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def canonical_sha256(data: Any) -> str:
    """Compute SHA-256 hex digest of canonical JSON representation."""
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def atomic_write_json(target: Path | str, data: Any) -> Path:
    """Write JSON atomically via temp file + fsync + os.replace."""
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


class BeltSqliteStore:
    """Thread-safe SQLite WAL store supporting BEGIN IMMEDIATE optimistic transactions."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            self._memory_conn = self._open_connection()
        self.initialize_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a configured SQLite connection."""
        if self._memory_conn is not None:
            yield self._memory_conn
            return
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Execute work inside an explicit BEGIN IMMEDIATE transaction."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT;")

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside a deferred read transaction with one consistent snapshot."""
        with self.connection() as conn:
            conn.execute("BEGIN;")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT;")

    def initialize_schema(self) -> None:
        """Create required schema tables if not already present."""
        with self.connection() as conn:
            conn.executescript(SCHEMA_DDL)
            # Forward migration for databases created before window_kind existed.
            window_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(safety_windows);").fetchall()}
            if "window_kind" not in window_cols:
                conn.execute(
                    "ALTER TABLE safety_windows ADD COLUMN window_kind TEXT NOT NULL DEFAULT 'regular';"
                )

    def close(self) -> None:
        """Close persistent in-memory connection if open."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
