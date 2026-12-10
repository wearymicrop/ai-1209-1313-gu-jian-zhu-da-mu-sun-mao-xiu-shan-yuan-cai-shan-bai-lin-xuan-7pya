"""Version-bound rational normalization for fir/cypress physical timber features."""

from __future__ import annotations

import json
import math
from fractions import Fraction
from typing import Iterable

from timber_select.archive_db.contracts import RuleEdition
from timber_select.beam_catalog.contracts import MaskedTimberBatch, TimberLogEntry

from .contracts import (
    DimensionAnchorStats,
    GrainFeaturePolicy,
    NormBatchEnvelope,
    NormalizedTimberVec,
)

GRAIN_DIMENSIONS = ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density")


def _safe_rational_sqrt(value: Fraction) -> float:
    """Compute sqrt(Fraction) without float overflow/underflow at 1e120 or 1e-120."""
    if value <= 0:
        return 0.0
    num, den = value.numerator, value.denominator
    # Shift numerator/denominator by even power of 2 so mantissa lies near [0.25, 4.0)
    bit_diff = num.bit_length() - den.bit_length()
    even_shift = bit_diff - (bit_diff & 1)
    half_shift = even_shift // 2
    if even_shift > 0:
        scaled = num / (den << even_shift)
    elif even_shift < 0:
        scaled = (num << (-even_shift)) / den
    else:
        scaled = num / den
    return math.ldexp(math.sqrt(scaled), half_shift)


def _rational_div_float(numerator: Fraction, scale_float: float) -> tuple[Fraction, float]:
    """Compute exact rational z-score (capped cleanly when scale is extreme) and float view."""
    if scale_float == 0.0:
        return Fraction(0), 0.0
    scale_rat = Fraction(scale_float)
    z_rat = numerator / scale_rat
    # Convert safely to float via bit-shift if numerator/denominator are huge
    num, den = z_rat.numerator, z_rat.denominator
    if num == 0:
        return Fraction(0), 0.0
    sign = -1.0 if num < 0 else 1.0
    abs_num = abs(num)
    shift = abs_num.bit_length() - den.bit_length()
    if shift > 900:
        return z_rat, sign * 1e300
    if shift < -900:
        return z_rat, 0.0
    if shift > 0:
        val = (abs_num / (den << shift))
        return z_rat, sign * math.ldexp(val, shift)
    if shift < 0:
        val = ((abs_num << (-shift)) / den)
        return z_rat, sign * math.ldexp(val, shift)
    return z_rat, sign * (abs_num / den)


class GrainNormalizer:
    """Fits order-invariant rational moments and normalizes timber feature batches."""

    def __init__(self, policy: GrainFeaturePolicy) -> None:
        self._policy = policy
        self._sentinel_set = frozenset(policy.sentinel_values)

    @classmethod
    def from_edition(cls, edition: RuleEdition) -> GrainNormalizer:
        payload = json.loads(edition.policy_json)
        policy = GrainFeaturePolicy(
            edition_tag=edition.edition_tag,
            sentinel_values=tuple(float(v) for v in payload.get("sentinel_values", (-999.0, -9999.0))),
            feature_fallbacks={
                dim: float(payload.get("feature_fallbacks", {}).get(dim, 0.0))
                for dim in GRAIN_DIMENSIONS
            },
            zero_var_eps=float(payload.get("zero_var_eps", 1e-15)),
        )
        return cls(policy)

    @property
    def edition_tag(self) -> str:
        return self._policy.edition_tag

    def is_sentinel(self, value: float | None) -> bool:
        if value is None or not math.isfinite(value):
            return True
        return any(math.isclose(value, mark, rel_tol=0.0, abs_tol=1e-9) for mark in self._sentinel_set)

    def fit_anchor_table(self, batches: Iterable[MaskedTimberBatch]) -> dict[str, DimensionAnchorStats]:
        """Compute batch-invariant rational moments across one or many masked batches."""
        partial_tables: list[dict[str, DimensionAnchorStats]] = []
        for batch in batches:
            if batch.edition_tag != self._policy.edition_tag:
                raise ValueError(
                    f"Batch edition {batch.edition_tag} mismatches normalizer edition {self._policy.edition_tag}"
                )
            partial_tables.append(self.fit_single_batch(batch))

        if not partial_tables:
            return {dim: self._empty_stat(dim) for dim in GRAIN_DIMENSIONS}
        merged = partial_tables[0]
        for nxt in partial_tables[1:]:
            merged = {
                dim: self.merge_dimension_stats(merged[dim], nxt[dim])
                for dim in GRAIN_DIMENSIONS
            }
        return merged

    def fit_single_batch(self, batch: MaskedTimberBatch) -> dict[str, DimensionAnchorStats]:
        """Fit exact shifted rational moments for one batch ignoring masked/sentinel slots."""
        buckets: dict[str, list[Fraction]] = {dim: [] for dim in GRAIN_DIMENSIONS}
        for entry in batch.entries:
            if not entry.is_active:
                continue
            for dim in GRAIN_DIMENSIONS:
                raw_val = getattr(entry, dim)
                if not self.is_sentinel(raw_val):
                    buckets[dim].append(Fraction(raw_val))

        table: dict[str, DimensionAnchorStats] = {}
        for dim in GRAIN_DIMENSIONS:
            vals = buckets[dim]
            if not vals:
                table[dim] = self._empty_stat(dim)
                continue
            anchor = min(vals)
            shifted_sum = sum((v - anchor for v in vals), Fraction(0))
            shifted_sq = sum(((v - anchor) * (v - anchor) for v in vals), Fraction(0))
            table[dim] = self._finalize_stat(dim, len(vals), anchor, shifted_sum, shifted_sq)
        return table

    def merge_dimension_stats(
        self,
        left: DimensionAnchorStats,
        right: DimensionAnchorStats,
    ) -> DimensionAnchorStats:
        """Associatively and commutatively combine exact rational moments across shards."""
        if left.feature_name != right.feature_name:
            raise ValueError(f"Feature mismatch: {left.feature_name} vs {right.feature_name}")
        if left.edition_tag != right.edition_tag:
            raise ValueError(f"Edition mismatch: {left.edition_tag} vs {right.edition_tag}")
        if left.valid_count == 0:
            return right
        if right.valid_count == 0:
            return left

        # Re-anchor both shards onto the smaller anchor for canonical commutativity
        common_anchor = min(left.anchor_val, right.anchor_val)
        l_sum, l_sq = self._reanchor(left, common_anchor)
        r_sum, r_sq = self._reanchor(right, common_anchor)
        return self._finalize_stat(
            left.feature_name,
            left.valid_count + right.valid_count,
            common_anchor,
            l_sum + r_sum,
            l_sq + r_sq,
        )

    def normalize_batch(
        self,
        batch: MaskedTimberBatch,
        anchor_table: dict[str, DimensionAnchorStats] | None = None,
    ) -> NormBatchEnvelope:
        """Normalize active timber logs while forcing masked slots to exact zero vectors."""
        if batch.edition_tag != self._policy.edition_tag:
            raise ValueError(
                f"Batch edition {batch.edition_tag} mismatches normalizer edition {self._policy.edition_tag}"
            )
        stats = anchor_table if anchor_table is not None else self.fit_single_batch(batch)
        vectors: list[NormalizedTimberVec] = []

        for entry in batch.entries:
            if not entry.is_active:
                vectors.append(self._zero_vector(entry))
                continue
            z_exact: dict[str, Fraction] = {}
            z_float: dict[str, float] = {}
            imputed: list[str] = []
            for dim in GRAIN_DIMENSIONS:
                raw_val = getattr(entry, dim)
                dim_stat = stats[dim]
                if self.is_sentinel(raw_val):
                    imputed.append(dim)
                    if dim_stat.valid_count > 0:
                        # Sentinel imputed at fitted center -> exact 0 residual
                        z_exact[dim] = Fraction(0)
                        z_float[dim] = 0.0
                        continue
                    raw_rat = Fraction(self._policy.feature_fallbacks.get(dim, 0.0))
                else:
                    raw_rat = Fraction(raw_val)

                if dim_stat.is_constant or dim_stat.valid_count == 0:
                    z_exact[dim] = Fraction(0)
                    z_float[dim] = 0.0
                else:
                    centered = raw_rat - dim_stat.mean_exact
                    z_r, z_f = _rational_div_float(centered, dim_stat.scale_float)
                    z_exact[dim] = z_r
                    z_float[dim] = z_f

            vectors.append(
                NormalizedTimberVec(
                    log_code=entry.log_code,
                    yard_code=entry.yard_code,
                    edition_tag=self._policy.edition_tag,
                    z_values=z_float,
                    z_exact=z_exact,
                    imputed_fields=tuple(imputed),
                    diameter_cm=entry.diameter_cm,
                    rot_index=entry.rot_index,
                    target_fit=entry.target_fit,
                    is_active=True,
                )
            )
        return NormBatchEnvelope(
            edition_tag=self._policy.edition_tag,
            batch_id=batch.batch_id,
            vectors=tuple(vectors),
            anchor_table=stats,
        )

    def _finalize_stat(
        self,
        dim: str,
        count: int,
        anchor: Fraction,
        shifted_sum: Fraction,
        shifted_sq: Fraction,
    ) -> DimensionAnchorStats:
        if count <= 0:
            return self._empty_stat(dim)
        mean_shift = shifted_sum / count
        mean_exact = anchor + mean_shift
        variance = (shifted_sq / count) - (mean_shift * mean_shift)
        if variance < 0:
            variance = Fraction(0)
        std_float = _safe_rational_sqrt(variance)
        # Exact rational zero-variance protection (preserves genuine spread at 1e-120 and 1e9+delta)
        is_const = variance == 0 or std_float == 0.0
        if is_const:
            std_float = 0.0
        return DimensionAnchorStats(
            feature_name=dim,
            edition_tag=self._policy.edition_tag,
            valid_count=count,
            anchor_val=anchor,
            shifted_sum=shifted_sum,
            shifted_sq_sum=shifted_sq,
            mean_exact=mean_exact,
            variance_exact=variance,
            scale_float=std_float,
            is_constant=is_const,
        )

    @staticmethod
    def _reanchor(stat: DimensionAnchorStats, target_anchor: Fraction) -> tuple[Fraction, Fraction]:
        delta = stat.anchor_val - target_anchor
        if delta == 0:
            return stat.shifted_sum, stat.shifted_sq_sum
        new_sum = stat.shifted_sum + stat.valid_count * delta
        new_sq = stat.shifted_sq_sum + 2 * delta * stat.shifted_sum + stat.valid_count * delta * delta
        return new_sum, new_sq

    def _empty_stat(self, dim: str) -> DimensionAnchorStats:
        fallback = Fraction(self._policy.feature_fallbacks.get(dim, 0.0))
        return DimensionAnchorStats(
            feature_name=dim,
            edition_tag=self._policy.edition_tag,
            valid_count=0,
            anchor_val=fallback,
            shifted_sum=Fraction(0),
            shifted_sq_sum=Fraction(0),
            mean_exact=fallback,
            variance_exact=Fraction(0),
            scale_float=0.0,
            is_constant=True,
        )

    def _zero_vector(self, entry: TimberLogEntry) -> NormalizedTimberVec:
        return NormalizedTimberVec(
            log_code=entry.log_code,
            yard_code=entry.yard_code,
            edition_tag=self._policy.edition_tag,
            z_values={dim: 0.0 for dim in GRAIN_DIMENSIONS},
            z_exact={dim: Fraction(0) for dim in GRAIN_DIMENSIONS},
            imputed_fields=(),
            diameter_cm=0.0,
            rot_index=0.0,
            target_fit=0.0,
            is_active=False,
        )
