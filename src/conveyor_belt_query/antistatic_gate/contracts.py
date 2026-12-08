"""Public contracts for underground antistatic & flame-retardant safety gating."""

from __future__ import annotations

from dataclasses import dataclass, field


UNDERGROUND_GASSY_DOMAINS = frozenset({
    "underground_gassy",
    "underground_main_haulage",
    "coal_prep_plant",
})

DEFAULT_UNDERGROUND_MAX_OHM = 3.0e8

ACTION_ALLOW = "ALLOW"
ACTION_BLOCK = "BLOCK"
ACTION_DOWNGRADE_REJECTED = "DOWNGRADE_REJECTED"


class PolicyWindowTimestampError(ValueError):
    """Raised when a policy window timestamp lacks explicit timezone or is malformed."""


class SafetyWindowPublishError(ValueError):
    """Raised when a regular safety window set is rejected at publish time.

    Carries a stable machine-readable ``reason_code`` so the HTTP layer can return
    a precise 400 payload (e.g. ``SAFETY_WINDOW_REGULAR_OVERLAP``).
    """

    def __init__(
        self,
        message: str,
        reason_code: str,
        window_id: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.window_id = window_id
        self.details: dict[str, object] = dict(details or {})

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"reason_code": self.reason_code}
        if self.window_id is not None:
            payload["window_id"] = self.window_id
        payload.update(self.details)
        return payload


WINDOW_KIND_REGULAR = "regular"
WINDOW_KIND_TEMPORARY = "temporary"
VALID_WINDOW_KINDS = frozenset({WINDOW_KIND_REGULAR, WINDOW_KIND_TEMPORARY})


@dataclass(frozen=True)
class SafetyPolicyWindow:
    """Time-bounded antistatic/flame-retardant policy rule over UTC [start, end)."""

    window_id: str
    mine_domain: str
    rule_code: str
    max_surface_ohm: float
    allowed_grades: tuple[str, ...]
    start_utc: str
    end_utc: str
    edition_version: int = 1
    priority: int = 100


@dataclass(frozen=True)
class WindowConflict:
    """Explicit diagnostic for overlapping half-open policy windows in the same domain."""

    mine_domain: str
    window_a: str
    window_b: str
    overlap_start_utc: str
    overlap_end_utc: str
    winning_window_id: str
    reason_code: str = "OVERLAPPING_POLICY_WINDOW"

    def to_dict(self) -> dict[str, object]:
        return {
            "mine_domain": self.mine_domain,
            "window_a": self.window_a,
            "window_b": self.window_b,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
            "winning_window_id": self.winning_window_id,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class SafetyGateDecision:
    """Result of evaluating belt specs against mine zone antistatic/FR rules."""

    allowed: bool
    action: str
    mine_domain: str
    eval_utc: str
    flame_grade: str
    surface_resistance_ohm: float | None
    matched_window_id: str | None
    config_hash: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    conflicts: tuple[WindowConflict, ...] = field(default_factory=tuple)
    cache_hit: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "mine_domain": self.mine_domain,
            "eval_utc": self.eval_utc,
            "flame_grade": self.flame_grade,
            "surface_resistance_ohm": self.surface_resistance_ohm,
            "matched_window_id": self.matched_window_id,
            "config_hash": self.config_hash,
            "reason_codes": list(self.reason_codes),
            "conflicts": [c.to_dict() for c in self.conflicts],
            "has_window_conflict": bool(self.conflicts),
            "cache_hit": self.cache_hit,
        }
