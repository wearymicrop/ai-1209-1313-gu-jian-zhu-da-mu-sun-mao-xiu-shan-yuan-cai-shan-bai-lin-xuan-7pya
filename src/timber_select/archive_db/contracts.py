"""Data contracts for persistent timber edition, checkpoint, and retraction storage."""

from __future__ import annotations

from dataclasses import dataclass, field


class EditionConflictError(RuntimeError):
    """Raised when an optimistic-lock edition or checkpoint revision check fails."""


class CommitTokenConflictError(ValueError):
    """Raised when a reused commit token carries a different batch digest or rule edition.

    A commit token is the idempotency identity of one submission. Reusing the same token
    for a material swap (different digest) or an edition change (different version snapshot)
    must be rejected instead of silently replaying the previously persisted snapshot.
    """


@dataclass(frozen=True)
class RuleEdition:
    """Versioned timber selection policy persisted in the archive vault."""

    edition_tag: str
    rev_no: int
    cutoff_epoch: int
    weights_json: str
    policy_json: str
    is_active: bool = True


@dataclass(frozen=True)
class CheckpointEntry:
    """Committed micro-batch accumulator state bound to an edition and revision."""

    checkpoint_id: str
    edition_tag: str
    rev_no: int
    active_log_count: int
    weights_map: dict[str, float]
    numerator_map: dict[str, str]
    status: str = "COMMITTED"


@dataclass(frozen=True)
class CommitReceipt:
    """Idempotency ledger record preventing duplicate micro-batch commits."""

    commit_token: str
    checkpoint_id: str
    edition_tag: str
    batch_digest: str
    replayed: bool = False


@dataclass(frozen=True)
class QuarantinedLot:
    """Quarantined yard shard flagged by timber decay screening."""

    yard_code: str
    edition_tag: str
    reason_code: str
    mean_rot_index: float
    log_count: int
    preserved_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RetractionNote:
    """Late-arriving yard retraction instruction recorded against a checkpoint."""

    retraction_id: str
    edition_tag: str
    yard_code: str
    superseded_checkpoint_id: str
    reason: str


@dataclass(frozen=True)
class AuditEventRow:
    """Immutable audit log entry persisted for selection lifecycle tracing."""

    event_id: int
    edition_tag: str
    category: str
    subject_key: str
    detail_json: str
