"""Data contracts for timber log catalog ingestion, slot masking, and cutoff filtering."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class YardWindowRule:
    """Temporal and slot-filtering specification bound to a rule edition."""

    edition_tag: str
    cutoff_epoch: int
    min_epoch: int = 0
    excluded_yards: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class TimberLogEntry:
    """Single fir or cypress candidate timber log with mask status."""

    log_code: str
    yard_code: str
    species: str
    logged_epoch: int
    moisture_pct: float | None
    grain_mpa: float | None
    shrink_ratio: float | None
    ring_density: float | None
    diameter_cm: float
    rot_index: float
    target_fit: float
    is_active: bool = True
    mask_reason: str = ""


@dataclass(frozen=True)
class IntakeSummary:
    """Aggregate counts describing masked slots, future leaks, and active records."""

    edition_tag: str
    total_seen: int
    active_count: int
    empty_slot_count: int
    future_filtered_count: int
    duplicate_dropped_count: int
    retracted_yard_count: int


@dataclass(frozen=True)
class MaskedTimberBatch:
    """Canonical batch container carrying active and masked log slots."""

    edition_tag: str
    batch_id: str
    entries: tuple[TimberLogEntry, ...]
    summary: IntakeSummary
