"""Candidate ranking reconciliation, five-mode numerical parity, and O(N) benchmark suite."""

from .contracts import (
    BenchmarkMetric,
    FiveWayParityReport,
    ParityModeSnapshot,
    ReconciliationDigest,
)
from .service import SelectionAuditor

__all__ = [
    "BenchmarkMetric",
    "FiveWayParityReport",
    "ParityModeSnapshot",
    "ReconciliationDigest",
    "SelectionAuditor",
]
