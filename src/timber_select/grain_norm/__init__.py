"""Version-bound timber grain feature normalization with sentinel and zero-variance guards."""

from .contracts import (
    DimensionAnchorStats,
    GrainFeaturePolicy,
    NormBatchEnvelope,
    NormalizedTimberVec,
)
from .service import GrainNormalizer

__all__ = [
    "DimensionAnchorStats",
    "GrainFeaturePolicy",
    "GrainNormalizer",
    "NormBatchEnvelope",
    "NormalizedTimberVec",
]
