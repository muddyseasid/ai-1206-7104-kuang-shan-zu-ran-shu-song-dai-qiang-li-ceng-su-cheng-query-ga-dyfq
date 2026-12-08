"""Underground antistatic and flame-retardant safety gate module."""

from conveyor_belt_query.antistatic_gate.contracts import (
    ACTION_ALLOW,
    ACTION_BLOCK,
    ACTION_DOWNGRADE_REJECTED,
    DEFAULT_UNDERGROUND_MAX_OHM,
    UNDERGROUND_GASSY_DOMAINS,
    PolicyWindowTimestampError,
    SafetyGateDecision,
    SafetyPolicyWindow,
    WindowConflict,
)
from conveyor_belt_query.antistatic_gate.service import (
    AntistaticSafetyGate,
    format_utc_iso,
    parse_to_utc,
)

__all__ = [
    "ACTION_ALLOW",
    "ACTION_BLOCK",
    "ACTION_DOWNGRADE_REJECTED",
    "DEFAULT_UNDERGROUND_MAX_OHM",
    "UNDERGROUND_GASSY_DOMAINS",
    "AntistaticSafetyGate",
    "PolicyWindowTimestampError",
    "SafetyGateDecision",
    "SafetyPolicyWindow",
    "WindowConflict",
    "format_utc_iso",
    "parse_to_utc",
]
