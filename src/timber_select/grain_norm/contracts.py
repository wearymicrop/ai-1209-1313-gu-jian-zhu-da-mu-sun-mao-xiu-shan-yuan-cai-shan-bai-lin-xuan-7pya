"""Data contracts for versioned timber feature anchor statistics and normalized vectors."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction


@dataclass(frozen=True)
class GrainFeaturePolicy:
    """Edition-bound normalization thresholds, sentinel codes, and fallback defaults."""

    edition_tag: str
    sentinel_values: tuple[float, ...]
    feature_fallbacks: dict[str, float]
    zero_var_eps: float = 1e-15


@dataclass(frozen=True)
class DimensionAnchorStats:
    """Exact rational moments for one timber physical property, safe under extreme offsets."""

    feature_name: str
    edition_tag: str
    valid_count: int
    anchor_val: Fraction
    shifted_sum: Fraction
    shifted_sq_sum: Fraction
    mean_exact: Fraction
    variance_exact: Fraction
    scale_float: float
    is_constant: bool


@dataclass(frozen=True)
class NormalizedTimberVec:
    """Standardized timber feature vector carrying exact rational coordinates."""

    log_code: str
    yard_code: str
    edition_tag: str
    z_values: dict[str, float]
    z_exact: dict[str, Fraction]
    imputed_fields: tuple[str, ...]
    diameter_cm: float
    rot_index: float
    target_fit: float
    is_active: bool = True


@dataclass(frozen=True)
class NormBatchEnvelope:
    """Normalized timber batch bound to a rule edition and anchor statistics table."""

    edition_tag: str
    batch_id: str
    vectors: tuple[NormalizedTimberVec, ...]
    anchor_table: dict[str, DimensionAnchorStats] = field(default_factory=dict)
