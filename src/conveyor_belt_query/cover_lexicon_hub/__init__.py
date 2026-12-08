"""Cover-compound lexicon edition management with optimistic locking."""

from conveyor_belt_query.cover_lexicon_hub.contracts import (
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
)

__all__ = [
    "CoverLexiconHub",
    "EditionNotFoundError",
    "EditionTransitionResult",
    "InvalidationCallback",
    "InvalidationEvent",
    "LexiconEditionRecord",
    "StaleEditionError",
    "compute_lexicon_config_hash",
]
