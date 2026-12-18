"""Storage and persistence exception hierarchy."""

from __future__ import annotations


class ArtifactError(RuntimeError):
    """Raised on unsafe artifact paths, symlinks, or immutability violations."""


class PersistenceError(RuntimeError):
    """Base error for PostgreSQL persistence and checkpoint operations."""


class MigrationError(PersistenceError):
    """Raised on invalid migration filenames or checksum mismatches."""


class RunConflictError(PersistenceError):
    """Raised when run identity or configuration hashes conflict."""


class RunLockError(PersistenceError):
    """Raised when the single-run advisory lock cannot be acquired."""


class OwnershipLostError(PersistenceError):
    """Raised when a worker no longer owns the active lease or execution generation."""


class JobTransitionError(PersistenceError):
    """Raised when a requested job lifecycle transition violates scheduling rules."""
