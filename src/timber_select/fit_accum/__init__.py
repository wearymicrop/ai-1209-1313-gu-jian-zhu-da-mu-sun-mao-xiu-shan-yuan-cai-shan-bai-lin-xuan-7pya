"""Micro-batch weight gradient accumulation, norm clipping, and edition-bound stepping."""

from .contracts import (
    AccumStepReport,
    EditionMismatchError,
    FitWeightVector,
)
from .service import MortiseFitAccumulator

__all__ = [
    "AccumStepReport",
    "EditionMismatchError",
    "FitWeightVector",
    "MortiseFitAccumulator",
]
