"""Data contracts for micro-batch timber weight accumulation and edition isolation."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction


class EditionMismatchError(ValueError):
    """Raised when incoming batch or checkpoint edition conflicts with active accumulator state."""


@dataclass(frozen=True)
class FitWeightVector:
    """Version-bound weight state for mortise-and-tenon timber candidate scoring."""

    edition_tag: str
    rev_no: int
    weights_exact: dict[str, Fraction]
    step_rate: float
    clip_norm: float

    def as_float_map(self) -> dict[str, float]:
        return {k: float(v) for k, v in sorted(self.weights_exact.items())}


@dataclass(frozen=True)
class AccumStepReport:
    """Immutable report emitted after flushing accumulated micro-batch gradients."""

    edition_tag: str
    prev_rev_no: int
    next_rev_no: int
    active_samples: int
    masked_skipped: int
    raw_grad_norm: float
    clipped: bool
    mean_gradients: dict[str, float]
    updated_weights: dict[str, float]
    numerator_strings: dict[str, str] = field(default_factory=dict)
