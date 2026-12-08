"""Public contracts for the rollback order (回滚单), gap analysis, and recommendation holds."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TICKET_TYPE_ROLLBACK_ORDER = "LEXICON_ROLLBACK_ORDER"
TICKET_SCHEMA_VERSION = "1.0"

# Window change kinds reported on a rollback ticket.
WINDOW_CHANGE_RESTORED = "RESTORED"
WINDOW_CHANGE_REMOVED = "REMOVED"
WINDOW_CHANGE_ADDED = "ADDED"
WINDOW_CHANGE_CHANGED = "CHANGED"
WINDOW_CHANGE_UNCHANGED = "UNCHANGED"

# Hold scope kinds.
HOLD_SCOPE_ALIAS_TERM = "ALIAS_TERM"
HOLD_SCOPE_WINDOW_GRADE_DELTA = "WINDOW_GRADE_DELTA"

# Stable machine-readable reason codes.
HOLD_REASON_NEW_COMMON_NAME_LOST = "NEW_COMMON_NAME_ALIAS_LOST"
HOLD_REASON_TEMPORARY_WINDOW_REMOVED = "TEMPORARY_PROHIBITION_WINDOW_REMOVED"
HOLD_REASON_COVERAGE_VACUUM = "POLICY_COVERAGE_VACUUM_AFTER_ROLLBACK"

HOLD_STATUS_ACTIVE = "ACTIVE"
HOLD_STATUS_LIFTED = "LIFTED"

RECOMMENDATION_STATUS_SUSPENDED = "SUSPENDED"
RECOMMENDATION_STATUS_RECOMMENDABLE = "RECOMMENDABLE"

# Domains where non-FR / heat-only colloquial mappings must never be recommended.
UNDERGROUND_HOLD_DOMAINS: tuple[str, ...] = (
    "underground_gassy",
    "underground_main_haulage",
    "coal_prep_plant",
)

# Grades that are legal in underground gassy domains per SPEC §1.2.
UNDERGROUND_SAFE_GRADES = frozenset({"MT668", "MT914", "PVG", "PVC"})

# Alias safety classes that denote non-flame-retardant / heat-only compounds.
NON_FR_SAFETY_CLASSES = frozenset(
    {"GB_ORDINARY", "HEAT_T1", "HEAT_T2", "HEAT_T3", "HEAT_T4", "UNSPECIFIED"}
)

RISK_LEVEL_HIGH = "HIGH"
RISK_LEVEL_NONE = "NONE"


class RollbackTicketError(RuntimeError):
    """Raised when a rollback ticket cannot be built or persisted."""


@dataclass(frozen=True)
class WindowChange:
    """One safety-window difference between the pre-rollback and target editions."""

    change: str
    window_id: str
    mine_domain: str
    window_kind: str
    detail: str
    window: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "change": self.change,
            "window_id": self.window_id,
            "mine_domain": self.mine_domain,
            "window_kind": self.window_kind,
            "detail": self.detail,
            "window": self.window,
        }


@dataclass(frozen=True)
class AliasChangeEntry:
    """A dropped/added/modified alias with rollback safety-risk annotation."""

    src: str
    dst: str
    weight: float
    safety_class: str
    category: str
    change: str
    risk_level: str = RISK_LEVEL_NONE
    risk_reason_code: str = ""
    linked_hold_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "change": self.change,
            "src": self.src,
            "dst": self.dst,
            "weight": self.weight,
            "safety_class": self.safety_class,
            "category": self.category,
            "risk_level": self.risk_level,
            "risk_reason_code": self.risk_reason_code,
            "linked_hold_id": self.linked_hold_id,
        }


@dataclass(frozen=True)
class RecommendationHold:
    """A precise, scoped judgment that matching searches must defer recommendation.

    A hold is intentionally narrower than a mine-wide kill switch: it matches a
    lost new-version common name (``match_terms``), a grade class re-opened by
    restoring the older regular windows inside the removed temporary window's
    original period (``affected_grades`` + validity interval), or a coverage
    vacuum for one domain/time interval.
    """

    hold_id: str
    hold_key: str
    scope_type: str
    reason_code: str
    title: str
    detail: str
    ticket_id: str = ""
    mine_domains: tuple[str, ...] = field(default_factory=tuple)
    match_terms: tuple[str, ...] = field(default_factory=tuple)
    affected_grades: tuple[str, ...] = field(default_factory=tuple)
    valid_start_utc: str | None = None
    valid_end_utc: str | None = None
    source_window_id: str | None = None
    source_alias_src: str | None = None
    status: str = HOLD_STATUS_ACTIVE
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "hold_key": self.hold_key,
            "scope_type": self.scope_type,
            "reason_code": self.reason_code,
            "title": self.title,
            "detail": self.detail,
            "ticket_id": self.ticket_id,
            "status": self.status,
            "mine_domains": list(self.mine_domains),
            "match_terms": list(self.match_terms),
            "affected_grades": list(self.affected_grades),
            "valid_start_utc": self.valid_start_utc,
            "valid_end_utc": self.valid_end_utc,
            "source_window_id": self.source_window_id,
            "source_alias_src": self.source_alias_src,
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class RollbackTicket:
    """The rollback order (回滚单) returned by the rollback interface."""

    ticket_id: str
    issued_utc: str
    author: str
    note: str
    from_version: int
    target_version: int
    active_version: int
    from_config_hash: str
    config_hash: str
    assessment_utc: str
    effective_safety_windows: tuple[dict[str, Any], ...]
    window_changes: tuple[WindowChange, ...]
    alias_changes: dict[str, Any]
    recommendation_holds: tuple[RecommendationHold, ...]
    suspended_search_terms: tuple[str, ...]
    summary: dict[str, Any]
    ticket_type: str = TICKET_TYPE_ROLLBACK_ORDER
    schema_version: str = TICKET_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_type": self.ticket_type,
            "schema_version": self.schema_version,
            "ticket_id": self.ticket_id,
            "issued_utc": self.issued_utc,
            "assessment_utc": self.assessment_utc,
            "author": self.author,
            "note": self.note,
            "from_version": self.from_version,
            "target_version": self.target_version,
            "active_version": self.active_version,
            "from_config_hash": self.from_config_hash,
            "config_hash": self.config_hash,
            "effective_safety_windows": [dict(w) for w in self.effective_safety_windows],
            "window_changes": [c.to_dict() for c in self.window_changes],
            "alias_changes": self.alias_changes,
            "recommendation_holds": [h.to_dict() for h in self.recommendation_holds],
            "suspended_search_terms": list(self.suspended_search_terms),
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class HoldVerdict:
    """Result of evaluating one live query against the active hold registry."""

    held: bool
    status: str
    evaluated_utc: str
    matched_holds: tuple[RecommendationHold, ...] = field(default_factory=tuple)

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(h.reason_code for h in self.matched_holds))

    def to_dict(self) -> dict[str, Any]:
        return {
            "held": self.held,
            "status": self.status,
            "evaluated_utc": self.evaluated_utc,
            "reason_codes": list(self.reason_codes),
            "matched_hold_ids": [h.hold_id for h in self.matched_holds],
            "holds": [h.to_dict() for h in self.matched_holds],
            "message": (
                "该检索命中回滚暂缓推荐清单，已暂缓生成推荐结果，需人工确认或重新登记禁令/俗称"
                if self.held
                else "该检索未命中回滚暂缓清单，按当前生效配置正常推荐"
            ),
        }


# Semantic alias: the 回滚单 artifact is also referred to as a rollback order.
RollbackOrder = RollbackTicket
