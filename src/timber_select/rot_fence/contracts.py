"""Data contracts for timber decay shard screening and rare large-diameter preservation."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from timber_select.archive_db.contracts import QuarantinedLot


@dataclass(frozen=True)
class RotFencePolicy:
    """Edition-bound decay screening thresholds and rare beam protection rules."""

    edition_tag: str
    max_yard_rot_mean: float = 0.38
    max_yard_moisture_spread: float = 6.5
    downweight_factor: float = 0.25
    quarantine_rot_ceiling: float = 0.62
    rare_diameter_cm: float = 68.0
    max_rare_rot_index: float = 0.14


@dataclass(frozen=True)
class YardRiskVerdict:
    """Per-yard screening outcome and effective scoring multiplier."""

    yard_code: str
    edition_tag: str
    status: str  # ACCEPTED | DOWNWEIGHTED | QUARANTINED
    multiplier: float
    mean_rot_index: float
    moisture_spread: float
    reason_code: str
    preserved_rare_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FencedCandidate:
    """Timber candidate after yard risk adjustment and rare-beam preservation."""

    log_code: str
    yard_code: str
    edition_tag: str
    raw_score: float
    adjusted_score: float
    adjusted_exact: Fraction
    applied_multiplier: float
    disposition: str  # ACCEPTED | DOWNWEIGHTED | RARE_PRESERVED | QUARANTINED
    diameter_cm: float
    rot_index: float
    rank_index: int = 0


@dataclass(frozen=True)
class FencedSelectionResult:
    """Aggregated rot-fence arbitration output with quarantine records for archival."""

    edition_tag: str
    verdicts: dict[str, YardRiskVerdict]
    yard_multipliers: dict[str, float]
    ranked_selection: tuple[FencedCandidate, ...]
    quarantine_lots: tuple[QuarantinedLot, ...]
    rare_preserved_count: int
