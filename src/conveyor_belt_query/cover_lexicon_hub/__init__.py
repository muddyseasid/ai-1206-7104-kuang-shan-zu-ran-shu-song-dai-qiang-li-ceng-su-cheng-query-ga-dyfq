"""Cover-compound lexicon edition management with optimistic locking."""

from conveyor_belt_query.antistatic_gate import SafetyWindowPublishError, validate_publish_windows
from conveyor_belt_query.cover_lexicon_hub.contracts import (
    ActiveConfigSnapshot,
    EditionNotFoundError,
    EditionTransitionResult,
    InvalidationCallback,
    InvalidationEvent,
    LexiconEditionRecord,
    StaleEditionError,
)
from conveyor_belt_query.cover_lexicon_hub.service import (
    CoverLexiconHub,
    compute_lexicon_config_hash,
    window_row_to_dict,
)
# Rollback order (回滚单) and targeted hold judgments are produced by the hub's
# rollback flow; re-exported here for callers that treat rollback as part of the
# lexicon hub public surface.
from conveyor_belt_query.rollback_ticket.contracts import (
    RecommendationHold,
    RollbackOrder,
    RollbackTicket,
)
from conveyor_belt_query.rollback_ticket.service import (
    RecommendationHoldRegistry,
    RollbackTicketRepository,
    build_rollback_ticket,
)

__all__ = [
    "ActiveConfigSnapshot",
    "CoverLexiconHub",
    "EditionNotFoundError",
    "EditionTransitionResult",
    "InvalidationCallback",
    "InvalidationEvent",
    "LexiconEditionRecord",
    "RecommendationHold",
    "RecommendationHoldRegistry",
    "RollbackOrder",
    "RollbackTicket",
    "RollbackTicketRepository",
    "SafetyWindowPublishError",
    "StaleEditionError",
    "compute_lexicon_config_hash",
    "build_rollback_ticket",
    "validate_publish_windows",
    "window_row_to_dict",
]
