"""Deterministic dispatch arbiter choosing which timber batch the selection worker runs next.

Policy (applied in strict order, every step auditable via ``reason_codes``):

1. A batch still waiting for supplementary material (``WAITING_MATERIAL``) cannot start, so
   it is always demoted behind every ``READY`` batch regardless of deadline urgency.
2. Among runnable batches the one whose on-site intake window closes first
   (earliest ``entry_deadline_epoch``) is scheduled first — earliest-deadline-first.
3. Ties on deadline resolve by earlier submission time, then by ``batch_id`` ascending, so
   the decision is fully deterministic and reproducible.
4. If every batch is blocked on material, nothing is dispatched (``selected_batch_id`` is
   ``None``) and the caller should retry once material arrives.
"""

from __future__ import annotations

from typing import Iterable

from .contracts import (
    BATCH_STATUS_READY,
    BATCH_STATUS_WAITING_MATERIAL,
    BatchWorkItem,
    DispatchDecision,
)

DISPATCH_POLICY_NAME = "READY_FIRST_THEN_EARLIEST_DEADLINE"


class BatchDispatchArbiter:
    """Pure, side-effect-free scheduler for the single shared selection worker."""

    def select_next(self, items: Iterable[BatchWorkItem]) -> DispatchDecision:
        work_items = tuple(items)
        self._validate_unique_batch_ids(work_items)

        ready = tuple(item for item in work_items if item.status == BATCH_STATUS_READY)
        waiting = tuple(item for item in work_items if item.status == BATCH_STATUS_WAITING_MATERIAL)

        ordered_ready = sorted(
            ready,
            key=lambda item: (
                item.entry_deadline_epoch,
                item.submitted_epoch,
                item.batch_id,
            ),
        )
        ordered_waiting = sorted(
            waiting,
            key=lambda item: (
                item.entry_deadline_epoch,
                item.submitted_epoch,
                item.batch_id,
            ),
        )
        full_ranking = tuple(item.batch_id for item in ordered_ready + ordered_waiting)

        if not ordered_ready:
            reason_codes = ["ALL_BATCHES_WAITING_FOR_MATERIAL"]
            if work_items:
                reason_codes.append("DEFER_UNTIL_MATERIAL_ARRIVES")
            else:
                reason_codes.append("QUEUE_EMPTY")
            return DispatchDecision(
                selected_batch_id=None,
                ready_count=0,
                waiting_count=len(waiting),
                policy=DISPATCH_POLICY_NAME,
                reason_codes=tuple(reason_codes),
                considered_batch_ids=full_ranking,
                ranking=full_ranking,
            )

        winner = ordered_ready[0]
        reason_codes = ["READY_BATCHES_PRECEDE_MATERIAL_WAITERS"]
        if len(ordered_ready) == 1:
            reason_codes.append("SOLE_READY_BATCH")
        else:
            reason_codes.append("EARLIEST_ENTRY_DEADLINE_FIRST")
            deadlines = {item.entry_deadline_epoch for item in ordered_ready}
            if len(deadlines) == 1:
                reason_codes.append("DEADLINE_TIE_RESOLVED_BY_SUBMISSION_THEN_BATCH_ID")
        if waiting:
            reason_codes.append("WAITING_MATERIAL_BATCH_DEMOTED")
        return DispatchDecision(
            selected_batch_id=winner.batch_id,
            ready_count=len(ready),
            waiting_count=len(waiting),
            policy=DISPATCH_POLICY_NAME,
            reason_codes=tuple(reason_codes),
            considered_batch_ids=full_ranking,
            ranking=full_ranking,
        )

    @staticmethod
    def _validate_unique_batch_ids(items: tuple[BatchWorkItem, ...]) -> None:
        seen: set[str] = set()
        duplicates: list[str] = []
        for item in items:
            if item.batch_id in seen and item.batch_id not in duplicates:
                duplicates.append(item.batch_id)
            seen.add(item.batch_id)
        if duplicates:
            raise ValueError(f"Duplicate batch_id in dispatch queue: {sorted(duplicates)}")
