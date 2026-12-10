"""Deterministic arbitration between old material-waiting batches and new deadline-pressed batches."""

from .contracts import (
    BATCH_STATUS_READY,
    BATCH_STATUS_WAITING_MATERIAL,
    VALID_BATCH_STATUSES,
    BatchWorkItem,
    DispatchDecision,
)
from .service import DISPATCH_POLICY_NAME, BatchDispatchArbiter

__all__ = [
    "BATCH_STATUS_READY",
    "BATCH_STATUS_WAITING_MATERIAL",
    "VALID_BATCH_STATUSES",
    "BatchDispatchArbiter",
    "BatchWorkItem",
    "DispatchDecision",
    "DISPATCH_POLICY_NAME",
]
