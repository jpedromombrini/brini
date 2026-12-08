"""Local journal state foundation; this package does not authenticate approvals."""

from .engine import (
    AuthorizationUnavailable,
    JournalCorruptionError,
    RevisionConflict,
    SnapshotConflictError,
    StateError,
    StateReducer,
    StateStore,
    UncertainJournalTailError,
)
from .migration import validate_migration_plan

__all__ = [
    "AuthorizationUnavailable",
    "JournalCorruptionError",
    "RevisionConflict",
    "SnapshotConflictError",
    "StateError",
    "StateReducer",
    "StateStore",
    "UncertainJournalTailError",
    "validate_migration_plan",
]
