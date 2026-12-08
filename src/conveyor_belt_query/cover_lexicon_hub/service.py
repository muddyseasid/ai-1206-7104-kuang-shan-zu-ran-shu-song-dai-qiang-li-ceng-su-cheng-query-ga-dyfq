"""SQLite WAL cover-compound lexicon hub with optimistic locking and cache broadcast."""

from __future__ import annotations

import json
from typing import Any

from conveyor_belt_query.antistatic_gate import validate_publish_windows
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore, canonical_sha256, utc_now_iso
from conveyor_belt_query.cover_lexicon_hub.contracts import (
    ActiveConfigSnapshot,
    EditionNotFoundError,
    EditionTransitionResult,
    InvalidationCallback,
    InvalidationEvent,
    LexiconEditionRecord,
    StaleEditionError,
)


def compute_lexicon_config_hash(
    version_num: int,
    payload: dict[str, Any],
    safety_windows: list[dict[str, Any]],
) -> str:
    """Compute deterministic 16-char config_hash covering version, lexicon, and safety windows."""
    digest = canonical_sha256(
        {
            "version_num": version_num,
            "payload": payload,
            "safety_windows": sorted(safety_windows, key=lambda w: str(w.get("window_id", ""))),
        }
    )
    return digest[:16]


def window_row_to_dict(r: Any) -> dict[str, Any]:
    """Map a safety_windows / lexicon_edition_windows SQLite row to a plain window dict."""
    keys = r.keys() if hasattr(r, "keys") else ()
    return {
        "window_id": r["window_id"],
        "mine_domain": r["mine_domain"],
        "rule_code": r["rule_code"],
        "max_surface_ohm": float(r["max_surface_ohm"]),
        "allowed_grades": json.loads(r["allowed_grades_json"]),
        "start_utc": r["start_utc"],
        "end_utc": r["end_utc"],
        "window_kind": str(r["window_kind"]) if "window_kind" in keys and r["window_kind"] is not None else "regular",
        "edition_version": int(r["edition_version"]),
        "priority": int(r["priority"]),
    }


class CoverLexiconHub:
    """Manages cover-compound lexicon editions in SQLite WAL with downstream invalidation."""

    def __init__(self, store: BeltSqliteStore) -> None:
        self.store = store
        self._subscribers: dict[str, InvalidationCallback] = {}

    def register_subscriber(self, module_name: str, callback: InvalidationCallback) -> None:
        """Register a downstream cache invalidation callback by module name."""
        if not module_name.strip():
            raise ValueError("module_name must be non-empty")
        self._subscribers[module_name] = callback

    def list_subscribers(self) -> tuple[str, ...]:
        return tuple(self._subscribers.keys())

    def ensure_seeded(
        self,
        seed_payload: dict[str, Any],
        safety_windows: list[dict[str, Any]],
        author: str = "system-seed",
        note: str = "Initial cover lexicon seed",
    ) -> LexiconEditionRecord:
        """Initialize edition v1 and safety windows if database has no active edition."""
        with self.store.begin_immediate() as conn:
            row = conn.execute(
                "SELECT active_version FROM lexicon_active_pointer WHERE singleton_id = 1;"
            ).fetchone()
            if row is not None:
                return self._load_edition_conn(conn, int(row["active_version"]))

            version_num = 1
            edition_tag = str(seed_payload.get("edition_tag") or "seed-v1")
            norm_payload = {
                "aliases": list(seed_payload.get("aliases", [])),
                "cover_compounds": dict(seed_payload.get("cover_compounds", {})),
            }
            seed_windows = validate_publish_windows(safety_windows)
            config_hash = compute_lexicon_config_hash(version_num, norm_payload, seed_windows)
            now_utc = utc_now_iso()

            conn.execute(
                """
                INSERT INTO lexicon_editions (
                    version_num, edition_tag, config_hash, parent_version,
                    status, payload_json, author, created_utc, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    version_num,
                    edition_tag,
                    config_hash,
                    None,
                    "ACTIVE",
                    json.dumps(norm_payload, ensure_ascii=False, sort_keys=True),
                    author,
                    now_utc,
                    note,
                ),
            )
            conn.execute(
                """
                INSERT INTO lexicon_active_pointer (
                    singleton_id, active_version, edition_tag, config_hash, updated_utc
                ) VALUES (1, ?, ?, ?, ?);
                """,
                (version_num, edition_tag, config_hash, now_utc),
            )
            self._replace_windows_conn(conn, seed_windows, version_num)
            self._snapshot_windows_conn(conn, version_num, seed_windows)
            return self._load_edition_conn(conn, version_num)

    def get_active_edition(self) -> LexiconEditionRecord:
        """Fetch currently active lexicon edition snapshot."""
        with self.store.connection() as conn:
            row = conn.execute(
                "SELECT active_version FROM lexicon_active_pointer WHERE singleton_id = 1;"
            ).fetchone()
            if row is None:
                raise EditionNotFoundError("Lexicon store has not been seeded")
            return self._load_edition_conn(conn, int(row["active_version"]))

    def list_editions(self) -> tuple[LexiconEditionRecord, ...]:
        """List all persisted lexicon editions ordered by version_num ascending."""
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM lexicon_editions ORDER BY version_num ASC;"
            ).fetchall()
            return tuple(self._row_to_record(row) for row in rows)

    def get_safety_windows(self) -> list[dict[str, Any]]:
        """Read current safety windows persisted in SQLite."""
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM safety_windows ORDER BY priority DESC, window_id ASC;"
            ).fetchall()
            return [window_row_to_dict(r) for r in rows]

    def get_edition(self, version_num: int) -> LexiconEditionRecord:
        """Fetch an immutable edition record by version number."""
        with self.store.connection() as conn:
            return self._load_edition_conn(conn, version_num)

    def get_edition_windows(self, version_num: int) -> list[dict[str, Any]]:
        """Return the safety-window snapshot registered for a specific edition.

        Falls back to the live ``safety_windows`` table for databases created
        before per-edition snapshots existed.
        """
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM lexicon_edition_windows "
                "WHERE version_num = ? ORDER BY window_id ASC;",
                (version_num,),
            ).fetchall()
            if rows:
                return [window_row_to_dict(r) for r in rows]
            live_rows = conn.execute(
                "SELECT * FROM safety_windows ORDER BY priority DESC, window_id ASC;"
            ).fetchall()
            return [window_row_to_dict(r) for r in live_rows]

    def load_active_config_snapshot(self) -> ActiveConfigSnapshot:
        """Load pointer + active edition payload + its window snapshot in one read tx.

        This pins a single configuration version for the whole retrieval request so
        concurrent rollback/publish cannot interleave payload and windows reads.
        """
        with self.store.read_snapshot() as conn:
            ptr = conn.execute(
                "SELECT active_version, edition_tag, config_hash "
                "FROM lexicon_active_pointer WHERE singleton_id = 1;"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Lexicon store has not been seeded")
            version_num = int(ptr["active_version"])
            row = conn.execute(
                "SELECT payload_json, config_hash FROM lexicon_editions WHERE version_num = ?;",
                (version_num,),
            ).fetchone()
            if row is None:
                raise EditionNotFoundError(f"Active edition v{version_num} not found")
            win_rows = conn.execute(
                "SELECT * FROM lexicon_edition_windows WHERE version_num = ? ORDER BY window_id ASC;",
                (version_num,),
            ).fetchall()
            if win_rows:
                windows = tuple(window_row_to_dict(r) for r in win_rows)
            else:
                live_rows = conn.execute(
                    "SELECT * FROM safety_windows ORDER BY priority DESC, window_id ASC;"
                ).fetchall()
                windows = tuple(window_row_to_dict(r) for r in live_rows)
            payload = json.loads(row["payload_json"])
            config_hash = str(row["config_hash"])
            edition_tag = str(ptr["edition_tag"])
        return ActiveConfigSnapshot(
            version_num=version_num,
            edition_tag=edition_tag,
            config_hash=config_hash,
            payload=payload,
            windows=windows,
        )

    def publish_edition(
        self,
        expected_version: int,
        payload: dict[str, Any],
        author: str,
        note: str = "",
        edition_tag: str | None = None,
        safety_windows: list[dict[str, Any]] | None = None,
    ) -> EditionTransitionResult:
        """Atomically publish next lexicon edition using BEGIN IMMEDIATE optimistic locking."""
        norm_payload = {
            "aliases": list(payload.get("aliases", [])),
            "cover_compounds": dict(payload.get("cover_compounds", {})),
        }
        # Reject invalid regular window sets (same-domain overlap / inverted bounds)
        # before taking the write lock or mutating any edition state.
        validated_windows = (
            validate_publish_windows(safety_windows) if safety_windows is not None else None
        )
        now_utc = utc_now_iso()

        with self.store.begin_immediate() as conn:
            ptr = conn.execute(
                "SELECT active_version, config_hash FROM lexicon_active_pointer WHERE singleton_id = 1;"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Lexicon store has not been seeded")
            actual_version = int(ptr["active_version"])
            old_hash = str(ptr["config_hash"])
            if expected_version != actual_version:
                raise StaleEditionError(expected_version, actual_version)

            max_row = conn.execute("SELECT MAX(version_num) AS max_v FROM lexicon_editions;").fetchone()
            next_version = int(max_row["max_v"]) + 1
            tag = edition_tag or f"edition-v{next_version}"

            if safety_windows is None:
                # No window patch: carry the currently effective windows forward,
                # preserving their original provenance (edition_version/kind/times).
                win_rows = conn.execute("SELECT * FROM safety_windows;").fetchall()
                windows_list = [window_row_to_dict(r) for r in win_rows]
            else:
                windows_list = [
                    dict(w, edition_version=next_version) for w in validated_windows
                ]

            new_hash = compute_lexicon_config_hash(next_version, norm_payload, windows_list)
            conn.execute(
                "UPDATE lexicon_editions SET status = 'SUPERSEDED' WHERE version_num = ?;",
                (actual_version,),
            )
            conn.execute(
                """
                INSERT INTO lexicon_editions (
                    version_num, edition_tag, config_hash, parent_version,
                    status, payload_json, author, created_utc, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_version,
                    tag,
                    new_hash,
                    actual_version,
                    "ACTIVE",
                    json.dumps(norm_payload, ensure_ascii=False, sort_keys=True),
                    author,
                    now_utc,
                    note,
                ),
            )
            conn.execute(
                """
                UPDATE lexicon_active_pointer
                SET active_version = ?, edition_tag = ?, config_hash = ?, updated_utc = ?
                WHERE singleton_id = 1;
                """,
                (next_version, tag, new_hash, now_utc),
            )
            self._replace_windows_conn(conn, windows_list, next_version)
            self._snapshot_windows_conn(conn, next_version, windows_list)
            new_record = self._load_edition_conn(conn, next_version)

        invalidated = self._broadcast_invalidation(
            InvalidationEvent(
                old_version=actual_version,
                new_version=new_record.version_num,
                old_config_hash=old_hash,
                new_config_hash=new_record.config_hash,
                reason=f"publish:{new_record.edition_tag}",
                emitted_utc=now_utc,
            )
        )
        return EditionTransitionResult(
            edition=new_record,
            previous_version=actual_version,
            previous_config_hash=old_hash,
            invalidated_modules=invalidated,
        )

    def rollback_edition(
        self,
        expected_version: int,
        target_version: int,
        author: str,
        note: str = "",
    ) -> EditionTransitionResult:
        """Roll back active lexicon payload to target_version under optimistic lock."""
        now_utc = utc_now_iso()
        with self.store.begin_immediate() as conn:
            ptr = conn.execute(
                "SELECT active_version, config_hash FROM lexicon_active_pointer WHERE singleton_id = 1;"
            ).fetchone()
            if ptr is None:
                raise EditionNotFoundError("Lexicon store has not been seeded")
            actual_version = int(ptr["active_version"])
            old_hash = str(ptr["config_hash"])
            if expected_version != actual_version:
                raise StaleEditionError(expected_version, actual_version)

            target_row = conn.execute(
                "SELECT * FROM lexicon_editions WHERE version_num = ?;",
                (target_version,),
            ).fetchone()
            if target_row is None:
                raise EditionNotFoundError(f"Target version {target_version} does not exist")
            if target_version == actual_version:
                raise ValueError(f"Target version {target_version} is already active")

            target_payload = json.loads(target_row["payload_json"])
            max_row = conn.execute("SELECT MAX(version_num) AS max_v FROM lexicon_editions;").fetchone()
            next_version = int(max_row["max_v"]) + 1
            tag = f"rollback-to-v{target_version}-as-v{next_version}"

            # Restore the TARGET edition's regular safety windows exactly as
            # registered: same window ids, domains, grades, priority and the
            # original UTC [start, end) periods. The currently live windows (which
            # may contain newer temporary prohibitions) are replaced.
            target_win_rows = conn.execute(
                "SELECT * FROM lexicon_edition_windows WHERE version_num = ? ORDER BY window_id ASC;",
                (target_version,),
            ).fetchall()
            if target_win_rows:
                windows_list = [window_row_to_dict(r) for r in target_win_rows]
            else:
                # Backward-compatible fallback for stores without per-edition snapshots.
                live_win_rows = conn.execute("SELECT * FROM safety_windows;").fetchall()
                windows_list = [window_row_to_dict(r) for r in live_win_rows]
            restored_windows = [dict(w) for w in windows_list]
            new_hash = compute_lexicon_config_hash(next_version, target_payload, restored_windows)

            conn.execute(
                "UPDATE lexicon_editions SET status = 'ROLLED_BACK' WHERE version_num = ?;",
                (actual_version,),
            )
            conn.execute(
                """
                INSERT INTO lexicon_editions (
                    version_num, edition_tag, config_hash, parent_version,
                    status, payload_json, author, created_utc, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_version,
                    tag,
                    new_hash,
                    actual_version,
                    "ACTIVE",
                    json.dumps(target_payload, ensure_ascii=False, sort_keys=True),
                    author,
                    now_utc,
                    note or f"Rollback from v{actual_version} to v{target_version}",
                ),
            )
            conn.execute(
                """
                UPDATE lexicon_active_pointer
                SET active_version = ?, edition_tag = ?, config_hash = ?, updated_utc = ?
                WHERE singleton_id = 1;
                """,
                (next_version, tag, new_hash, now_utc),
            )
            self._replace_windows_conn(conn, windows_list, next_version)
            self._snapshot_windows_conn(conn, next_version, windows_list)
            new_record = self._load_edition_conn(conn, next_version)

        invalidated = self._broadcast_invalidation(
            InvalidationEvent(
                old_version=actual_version,
                new_version=new_record.version_num,
                old_config_hash=old_hash,
                new_config_hash=new_record.config_hash,
                reason=f"rollback:v{target_version}",
                emitted_utc=now_utc,
            )
        )
        return EditionTransitionResult(
            edition=new_record,
            previous_version=actual_version,
            previous_config_hash=old_hash,
            invalidated_modules=invalidated,
        )

    def _broadcast_invalidation(self, event: InvalidationEvent) -> tuple[str, ...]:
        notified: list[str] = []
        for module_name, callback in self._subscribers.items():
            callback(event)
            notified.append(module_name)
        return tuple(notified)

    def _replace_windows_conn(
        self, conn: Any, windows: list[dict[str, Any]], edition_version: int
    ) -> None:
        conn.execute("DELETE FROM safety_windows;")
        for win in windows:
            conn.execute(
                """
                INSERT INTO safety_windows (
                    window_id, mine_domain, rule_code, max_surface_ohm,
                    allowed_grades_json, start_utc, end_utc, window_kind,
                    edition_version, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    win["window_id"],
                    win["mine_domain"],
                    win["rule_code"],
                    float(win["max_surface_ohm"]),
                    json.dumps(list(win["allowed_grades"]), ensure_ascii=False),
                    win["start_utc"],
                    win["end_utc"],
                    str(win.get("window_kind", "regular") or "regular"),
                    int(win.get("edition_version", edition_version)),
                    int(win.get("priority", 100)),
                ),
            )

    def _snapshot_windows_conn(
        self, conn: Any, version_num: int, windows: list[dict[str, Any]]
    ) -> None:
        """Persist the exact window set activated for one edition for later rollback restore."""
        conn.execute(
            "DELETE FROM lexicon_edition_windows WHERE version_num = ?;",
            (version_num,),
        )
        for win in windows:
            conn.execute(
                """
                INSERT INTO lexicon_edition_windows (
                    version_num, window_id, mine_domain, rule_code, max_surface_ohm,
                    allowed_grades_json, start_utc, end_utc, window_kind,
                    edition_version, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    version_num,
                    win["window_id"],
                    win["mine_domain"],
                    win["rule_code"],
                    float(win["max_surface_ohm"]),
                    json.dumps(list(win["allowed_grades"]), ensure_ascii=False),
                    win["start_utc"],
                    win["end_utc"],
                    str(win.get("window_kind", "regular") or "regular"),
                    int(win.get("edition_version", version_num)),
                    int(win.get("priority", 100)),
                ),
            )

    def _load_edition_conn(self, conn: Any, version_num: int) -> LexiconEditionRecord:
        row = conn.execute(
            "SELECT * FROM lexicon_editions WHERE version_num = ?;",
            (version_num,),
        ).fetchone()
        if row is None:
            raise EditionNotFoundError(f"Lexicon edition v{version_num} not found")
        return self._row_to_record(row)

    def _row_to_record(self, row: Any) -> LexiconEditionRecord:
        return LexiconEditionRecord(
            version_num=int(row["version_num"]),
            edition_tag=str(row["edition_tag"]),
            config_hash=str(row["config_hash"]),
            parent_version=int(row["parent_version"]) if row["parent_version"] is not None else None,
            status=str(row["status"]),
            payload=json.loads(row["payload_json"]),
            author=str(row["author"]),
            created_utc=str(row["created_utc"]),
            note=str(row["note"]),
        )
