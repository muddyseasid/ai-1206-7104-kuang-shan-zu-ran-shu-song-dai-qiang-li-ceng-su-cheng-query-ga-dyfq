"""Public contracts for cover-compound lexicon versioning and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class StaleEditionError(RuntimeError):
    """Raised when optimistic version check fails during publish or rollback."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"Stale lexicon version: expected {expected_version}, active is {actual_version}"
        )
        self.expected_version = expected_version
        self.actual_version = actual_version


class EditionNotFoundError(LookupError):
    """Raised when a requested lexicon edition version does not exist."""


@dataclass(frozen=True)
class InvalidationEvent:
    """Broadcast event emitted when active cover lexicon edition changes."""

    old_version: int
    new_version: int
    old_config_hash: str
    new_config_hash: str
    reason: str
    emitted_utc: str


InvalidationCallback = Callable[[InvalidationEvent], Any]


@dataclass(frozen=True)
class LexiconEditionRecord:
    """Immutable metadata and payload snapshot for a cover lexicon edition."""

    version_num: int
    edition_tag: str
    config_hash: str
    parent_version: int | None
    status: str
    payload: dict[str, Any]
    author: str
    created_utc: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_num": self.version_num,
            "edition_tag": self.edition_tag,
            "config_hash": self.config_hash,
            "parent_version": self.parent_version,
            "status": self.status,
            "alias_count": len(self.payload.get("aliases", [])),
            "cover_compound_count": len(self.payload.get("cover_compounds", {})),
            "author": self.author,
            "created_utc": self.created_utc,
            "note": self.note,
        }


@dataclass(frozen=True)
class EditionTransitionResult:
    """Result of publishing or rolling back a cover lexicon edition."""

    edition: LexiconEditionRecord
    previous_version: int
    previous_config_hash: str
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition": self.edition.to_dict(),
            "previous_version": self.previous_version,
            "previous_config_hash": self.previous_config_hash,
            "invalidated_modules": list(self.invalidated_modules),
        }


@dataclass(frozen=True)
class ActiveConfigSnapshot:
    """One atomic, version-pinned view of the active configuration.

    A single retrieval transaction loads the active pointer, the edition payload
    (aliases + cover compounds) and that edition's safety-window snapshot, so a
    concurrent rollback can never make one rewrite mix payload from one version
    with windows from another. Every downstream artifact (rewrite tree, gate
    decision, audit receipt) stamps ``config_hash`` from this same snapshot.
    """

    version_num: int
    edition_tag: str
    config_hash: str
    payload: dict[str, Any]
    windows: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_num": self.version_num,
            "edition_tag": self.edition_tag,
            "config_hash": self.config_hash,
            "payload": self.payload,
            "safety_windows": list(self.windows),
        }
