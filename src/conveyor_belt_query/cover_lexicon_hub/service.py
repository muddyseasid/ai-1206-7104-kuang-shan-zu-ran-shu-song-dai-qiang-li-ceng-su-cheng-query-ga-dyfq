"""SQLite WAL cover-compound lexicon hub with optimistic locking and cache broadcast."""

from __future__ import annotations

import json
from typing import Any

from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore, canonical_sha256, utc_now_iso
from conveyor_belt_query.cover_lexicon_hub.contracts import (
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
            config_hash = compute_lexicon_config_hash(version_num, norm_payload, safety_windows)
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
            self._replace_windows_conn(conn, safety_windows, version_num)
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
            return [
                {
                    "window_id": r["window_id"],
                    "mine_domain": r["mine_domain"],
                    "rule_code": r["rule_code"],
                    "max_surface_ohm": float(r["max_surface_ohm"]),
                    "allowed_grades": json.loads(r["allowed_grades_json"]),
                    "start_utc": r["start_utc"],
                    "end_utc": r["end_utc"],
                    "edition_version": int(r["edition_version"]),
                    "priority": int(r["priority"]),
                }
                for r in rows
            ]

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
                win_rows = conn.execute("SELECT * FROM safety_windows;").fetchall()
                windows_list = [
                    {
                        "window_id": r["window_id"],
                        "mine_domain": r["mine_domain"],
                        "rule_code": r["rule_code"],
                        "max_surface_ohm": float(r["max_surface_ohm"]),
                        "allowed_grades": json.loads(r["allowed_grades_json"]),
                        "start_utc": r["start_utc"],
                        "end_utc": r["end_utc"],
                        "edition_version": next_version,
                        "priority": int(r["priority"]),
                    }
                    for r in win_rows
                ]
            else:
                windows_list = [dict(w, edition_version=next_version) for w in safety_windows]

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

            win_rows = conn.execute("SELECT * FROM safety_windows;").fetchall()
            windows_list = [
                {
                    "window_id": r["window_id"],
                    "mine_domain": r["mine_domain"],
                    "rule_code": r["rule_code"],
                    "max_surface_ohm": float(r["max_surface_ohm"]),
                    "allowed_grades": json.loads(r["allowed_grades_json"]),
                    "start_utc": r["start_utc"],
                    "end_utc": r["end_utc"],
                    "edition_version": next_version,
                    "priority": int(r["priority"]),
                }
                for r in win_rows
            ]
            new_hash = compute_lexicon_config_hash(next_version, target_payload, windows_list)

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
                    allowed_grades_json, start_utc, end_utc, edition_version, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    win["window_id"],
                    win["mine_domain"],
                    win["rule_code"],
                    float(win["max_surface_ohm"]),
                    json.dumps(list(win["allowed_grades"]), ensure_ascii=False),
                    win["start_utc"],
                    win["end_utc"],
                    int(win.get("edition_version", edition_version)),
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
