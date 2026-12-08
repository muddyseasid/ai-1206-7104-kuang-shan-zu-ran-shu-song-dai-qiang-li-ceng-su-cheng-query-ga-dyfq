"""Underground antistatic and flame-retardant safety gate module."""

from conveyor_belt_query.antistatic_gate.contracts import (
    ACTION_ALLOW,
    ACTION_BLOCK,
    ACTION_DOWNGRADE_REJECTED,
    DEFAULT_UNDERGROUND_MAX_OHM,
    UNDERGROUND_GASSY_DOMAINS,
    VALID_WINDOW_KINDS,
    WINDOW_KIND_REGULAR,
    WINDOW_KIND_TEMPORARY,
    PolicyWindowTimestampError,
    SafetyGateDecision,
    SafetyPolicyWindow,
    SafetyWindowPublishError,
    WindowConflict,
)
from conveyor_belt_query.antistatic_gate.service import (
    AntistaticSafetyGate,
    format_utc_iso,
    parse_to_utc,
    validate_publish_windows,
)

__all__ = [
    "ACTION_ALLOW",
    "ACTION_BLOCK",
    "ACTION_DOWNGRADE_REJECTED",
    "DEFAULT_UNDERGROUND_MAX_OHM",
    "UNDERGROUND_GASSY_DOMAINS",
    "VALID_WINDOW_KINDS",
    "WINDOW_KIND_REGULAR",
    "WINDOW_KIND_TEMPORARY",
    "AntistaticSafetyGate",
    "PolicyWindowTimestampError",
    "SafetyGateDecision",
    "SafetyPolicyWindow",
    "SafetyWindowPublishError",
    "WindowConflict",
    "format_utc_iso",
    "parse_to_utc",
    "validate_publish_windows",
]
