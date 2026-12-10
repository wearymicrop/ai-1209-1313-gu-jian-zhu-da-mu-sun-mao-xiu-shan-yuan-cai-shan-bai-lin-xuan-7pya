"""Data contracts for timber selection reconciliation, five-way parity, and benchmarks."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ParityModeSnapshot:
    """Captured numerical signature for one batching/permutation execution mode."""

    mode_name: str
    active_count: int
    top_ranking: tuple[str, ...]
    global_mean_score: float
    updated_weights: dict[str, float]


@dataclass(frozen=True)
class FiveWayParityReport:
    """Comparison across single-item, micro-batch, full-batch, shuffled, and padded runs."""

    edition_tag: str
    passed: bool
    max_score_drift: float
    max_weight_drift: float
    ranking_identical: bool
    tolerance: float
    snapshots: tuple[ParityModeSnapshot, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ReconciliationDigest:
    """Pre-fence vs post-fence reconciliation summary with quarantine accounting."""

    edition_tag: str
    pre_fence_count: int
    post_fence_count: int
    quarantined_count: int
    rare_preserved_count: int
    top_candidate_code: str
    score_balance_ok: bool


@dataclass(frozen=True)
class BenchmarkMetric:
    """O(N) throughput, latency distribution, and peak heap memory benchmark output."""

    edition_tag: str
    total_items: int
    batch_count: int
    elapsed_ms: float
    items_per_sec: float
    p95_batch_ms: float
    peak_mem_kb: float
