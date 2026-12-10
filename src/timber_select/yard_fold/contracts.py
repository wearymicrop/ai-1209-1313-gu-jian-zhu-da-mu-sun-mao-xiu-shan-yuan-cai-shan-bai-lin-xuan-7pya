"""Data contracts for exact rational yard-shard reduction and ranked timber candidates."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction


@dataclass(frozen=True)
class FoldedTimberScore:
    """Single active timber candidate scored with exact rational dot-product."""

    log_code: str
    yard_code: str
    edition_tag: str
    exact_score: Fraction
    score_float: float
    residual_exact: Fraction
    diameter_cm: float
    rot_index: float
    target_fit: float
    rank_index: int = 0


@dataclass(frozen=True)
class YardShardSummary:
    """Associative per-yard exact rational summary for commutative shard folding."""

    yard_code: str
    edition_tag: str
    active_count: int
    score_sum: Fraction
    score_sq_sum: Fraction
    rot_sum: Fraction
    moisture_z_sum: Fraction
    moisture_z_sq_sum: Fraction
    max_diameter_cm: float
    score_anchor: Fraction = Fraction(0)

    @property
    def mean_score(self) -> float:
        if self.active_count == 0:
            return 0.0
        return float(self.score_anchor + (self.score_sum / self.active_count))

    @property
    def mean_rot(self) -> float:
        if self.active_count == 0:
            return 0.0
        return float(self.rot_sum / self.active_count)


@dataclass(frozen=True)
class YardFoldResult:
    """Complete multi-yard rational reduction output with canonical ranking."""

    edition_tag: str
    total_active: int
    total_masked: int
    global_score_sum: Fraction
    global_mean_score: float
    ranked_candidates: tuple[FoldedTimberScore, ...]
    yard_summaries: dict[str, YardShardSummary] = field(default_factory=dict)
