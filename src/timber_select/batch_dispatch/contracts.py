"""Data contracts for deterministic timber batch dispatch arbitration."""

from __future__ import annotations

from dataclasses import dataclass


# Batch is ready to enter the selection pipeline immediately.
BATCH_STATUS_READY = "READY"
# Batch is blocked waiting for supplementary material and cannot start yet.
BATCH_STATUS_WAITING_MATERIAL = "WAITING_MATERIAL"

VALID_BATCH_STATUSES = frozenset({BATCH_STATUS_READY, BATCH_STATUS_WAITING_MATERIAL})


@dataclass(frozen=True)
class BatchWorkItem:
    """One queued timber batch competing for the single selection worker.

    ``entry_deadline_epoch`` is the end of the on-site intake window; missing the window
    blocks the construction schedule. ``submitted_epoch`` orders equally urgent batches.
    """

    batch_id: str
    status: str
    entry_deadline_epoch: int
    submitted_epoch: int = 0

    def __post_init__(self) -> None:
        if not self.batch_id or not str(self.batch_id).strip():
            raise ValueError("batch_id is required for dispatch")
        if self.status not in VALID_BATCH_STATUSES:
            raise ValueError(
                f"Unknown batch status '{self.status}', expected one of {sorted(VALID_BATCH_STATUSES)}"
            )
        if self.entry_deadline_epoch < 0 or self.submitted_epoch < 0:
            raise ValueError("epoch values must be non-negative")


@dataclass(frozen=True)
class DispatchDecision:
    """Arbiter output: which batch to run next and the auditable reasoning chain."""

    selected_batch_id: str | None
    ready_count: int
    waiting_count: int
    policy: str
    reason_codes: tuple[str, ...]
    considered_batch_ids: tuple[str, ...]
    ranking: tuple[str, ...]
