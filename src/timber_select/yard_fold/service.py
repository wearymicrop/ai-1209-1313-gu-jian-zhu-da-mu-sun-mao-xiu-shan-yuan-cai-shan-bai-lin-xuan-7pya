"""Exact rational dot-product scoring and associative multi-yard shard reduction."""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Iterable

from timber_select.grain_norm.contracts import NormBatchEnvelope, NormalizedTimberVec

from .contracts import (
    FoldedTimberScore,
    YardFoldResult,
    YardShardSummary,
)

FOLD_FEATURES = ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density")


def _to_exact_fraction(value: float) -> Fraction:
    """Convert finite float to exact rational representation."""
    if not math.isfinite(value):
        return Fraction(0)
    return Fraction(value)


class YardRationalFolder:
    """Folds normalized timber batches using exact rational arithmetic and yard-key tiebreaks."""

    def __init__(self, edition_tag: str, feature_weights: dict[str, float]) -> None:
        self._edition_tag = edition_tag
        self._weights_exact: dict[str, Fraction] = {
            dim: _to_exact_fraction(float(feature_weights.get(dim, 0.0)))
            for dim in FOLD_FEATURES
        }

    @property
    def edition_tag(self) -> str:
        return self._edition_tag

    @property
    def exact_weights(self) -> dict[str, Fraction]:
        return dict(self._weights_exact)

    def score_vector(self, vec: NormalizedTimberVec) -> FoldedTimberScore | None:
        """Compute exact rational dot-product for an active timber vector."""
        if not vec.is_active:
            return None
        if vec.edition_tag != self._edition_tag:
            raise ValueError(
                f"Vector edition {vec.edition_tag} mismatches folder edition {self._edition_tag}"
            )
        dot_val = Fraction(0)
        for dim in FOLD_FEATURES:
            coord = vec.z_exact.get(dim, Fraction(0))
            dot_val += self._weights_exact[dim] * coord
        target_rat = _to_exact_fraction(vec.target_fit)
        residual = dot_val - target_rat
        return FoldedTimberScore(
            log_code=vec.log_code,
            yard_code=vec.yard_code,
            edition_tag=self._edition_tag,
            exact_score=dot_val,
            score_float=float(dot_val),
            residual_exact=residual,
            diameter_cm=vec.diameter_cm,
            rot_index=vec.rot_index,
            target_fit=vec.target_fit,
        )

    def fold_envelope(self, envelope: NormBatchEnvelope) -> YardFoldResult:
        """Reduce a single normalized batch envelope into yard shards and ranked candidates."""
        if envelope.edition_tag != self._edition_tag:
            raise ValueError(
                f"Envelope edition {envelope.edition_tag} mismatches folder edition {self._edition_tag}"
            )
        scored: list[FoldedTimberScore] = []
        masked_count = 0
        yard_buckets: dict[str, list[tuple[FoldedTimberScore, Fraction]]] = {}

        for vec in envelope.vectors:
            if not vec.is_active:
                masked_count += 1
                continue
            item = self.score_vector(vec)
            if item is None:
                masked_count += 1
                continue
            scored.append(item)
            moist_z = vec.z_exact.get("moisture_pct", Fraction(0))
            yard_buckets.setdefault(item.yard_code, []).append((item, moist_z))

        yard_summaries = {
            yard: self._summarize_yard(yard, items)
            for yard, items in sorted(yard_buckets.items())
        }
        return self._assemble_result(scored, yard_summaries, masked_count)

    def fold_envelopes(self, envelopes: Iterable[NormBatchEnvelope]) -> YardFoldResult:
        """Merge arbitrary micro-batch envelopes associatively with identical global results."""
        partials = [self.fold_envelope(env) for env in envelopes]
        if not partials:
            return YardFoldResult(
                edition_tag=self._edition_tag,
                total_active=0,
                total_masked=0,
                global_score_sum=Fraction(0),
                global_mean_score=0.0,
                ranked_candidates=(),
                yard_summaries={},
            )
        merged = partials[0]
        for nxt in partials[1:]:
            merged = self.merge_fold_results(merged, nxt)
        return merged

    def merge_fold_results(self, left: YardFoldResult, right: YardFoldResult) -> YardFoldResult:
        """Associatively and commutatively merge two yard-fold results."""
        if left.edition_tag != right.edition_tag:
            raise ValueError(f"Cannot merge editions {left.edition_tag} and {right.edition_tag}")

        combined_yards: dict[str, YardShardSummary] = dict(left.yard_summaries)
        for yard, r_sum in right.yard_summaries.items():
            if yard in combined_yards:
                combined_yards[yard] = self.merge_yard_shards(combined_yards[yard], r_sum)
            else:
                combined_yards[yard] = r_sum

        all_candidates = list(left.ranked_candidates) + list(right.ranked_candidates)
        return self._assemble_result(
            all_candidates,
            dict(sorted(combined_yards.items())),
            left.total_masked + right.total_masked,
        )

    def merge_yard_shards(self, a: YardShardSummary, b: YardShardSummary) -> YardShardSummary:
        """Combine two summaries for the same timber yard with anchor re-centering."""
        if a.yard_code != b.yard_code or a.edition_tag != b.edition_tag:
            raise ValueError("Yard or edition mismatch during shard merge")
        if a.active_count == 0:
            return b
        if b.active_count == 0:
            return a

        common_anchor = min(a.score_anchor, b.score_anchor)
        a_sum, a_sq = self._shift_moments(a, common_anchor)
        b_sum, b_sq = self._shift_moments(b, common_anchor)
        return YardShardSummary(
            yard_code=a.yard_code,
            edition_tag=a.edition_tag,
            active_count=a.active_count + b.active_count,
            score_sum=a_sum + b_sum,
            score_sq_sum=a_sq + b_sq,
            rot_sum=a.rot_sum + b.rot_sum,
            moisture_z_sum=a.moisture_z_sum + b.moisture_z_sum,
            moisture_z_sq_sum=a.moisture_z_sq_sum + b.moisture_z_sq_sum,
            max_diameter_cm=max(a.max_diameter_cm, b.max_diameter_cm),
            score_anchor=common_anchor,
        )

    @staticmethod
    def yard_moisture_spread(summary: YardShardSummary) -> float:
        """Compute exact anchor-free standard deviation of normalized moisture within a yard."""
        if summary.active_count <= 1:
            return 0.0
        mean_m = summary.moisture_z_sum / summary.active_count
        var_m = (summary.moisture_z_sq_sum / summary.active_count) - (mean_m * mean_m)
        if var_m <= 0:
            return 0.0
        return math.sqrt(float(var_m))

    def _summarize_yard(
        self,
        yard_code: str,
        items: list[tuple[FoldedTimberScore, Fraction]],
    ) -> YardShardSummary:
        if not items:
            return YardShardSummary(
                yard_code=yard_code,
                edition_tag=self._edition_tag,
                active_count=0,
                score_sum=Fraction(0),
                score_sq_sum=Fraction(0),
                rot_sum=Fraction(0),
                moisture_z_sum=Fraction(0),
                moisture_z_sq_sum=Fraction(0),
                max_diameter_cm=0.0,
                score_anchor=Fraction(0),
            )
        anchor = min(item.exact_score for item, _ in items)
        s_sum = Fraction(0)
        s_sq = Fraction(0)
        rot_sum = Fraction(0)
        m_sum = Fraction(0)
        m_sq = Fraction(0)
        max_diam = 0.0
        for item, moist_z in items:
            shifted = item.exact_score - anchor
            s_sum += shifted
            s_sq += shifted * shifted
            rot_sum += _to_exact_fraction(item.rot_index)
            m_sum += moist_z
            m_sq += moist_z * moist_z
            if item.diameter_cm > max_diam:
                max_diam = item.diameter_cm
        return YardShardSummary(
            yard_code=yard_code,
            edition_tag=self._edition_tag,
            active_count=len(items),
            score_sum=s_sum,
            score_sq_sum=s_sq,
            rot_sum=rot_sum,
            moisture_z_sum=m_sum,
            moisture_z_sq_sum=m_sq,
            max_diameter_cm=max_diam,
            score_anchor=anchor,
        )

    @staticmethod
    def _shift_moments(summary: YardShardSummary, target_anchor: Fraction) -> tuple[Fraction, Fraction]:
        delta = summary.score_anchor - target_anchor
        if delta == 0:
            return summary.score_sum, summary.score_sq_sum
        new_sum = summary.score_sum + summary.active_count * delta
        new_sq = (
            summary.score_sq_sum
            + 2 * delta * summary.score_sum
            + summary.active_count * delta * delta
        )
        return new_sum, new_sq

    def _assemble_result(
        self,
        candidates: list[FoldedTimberScore],
        yard_summaries: dict[str, YardShardSummary],
        masked_count: int,
    ) -> YardFoldResult:
        # Canonical deterministic tie-break: higher exact_score first, then yard_code asc, log_code asc
        ordered = sorted(
            candidates,
            key=lambda c: (-c.exact_score, c.yard_code, c.log_code),
        )
        ranked = tuple(
            FoldedTimberScore(
                log_code=item.log_code,
                yard_code=item.yard_code,
                edition_tag=item.edition_tag,
                exact_score=item.exact_score,
                score_float=item.score_float,
                residual_exact=item.residual_exact,
                diameter_cm=item.diameter_cm,
                rot_index=item.rot_index,
                target_fit=item.target_fit,
                rank_index=pos,
            )
            for pos, item in enumerate(ordered, start=1)
        )
        total_active = len(ranked)
        global_sum = sum((item.exact_score for item in ranked), Fraction(0))
        global_mean = float(global_sum / total_active) if total_active > 0 else 0.0
        return YardFoldResult(
            edition_tag=self._edition_tag,
            total_active=total_active,
            total_masked=masked_count,
            global_score_sum=global_sum,
            global_mean_score=global_mean,
            ranked_candidates=ranked,
            yard_summaries=yard_summaries,
        )
