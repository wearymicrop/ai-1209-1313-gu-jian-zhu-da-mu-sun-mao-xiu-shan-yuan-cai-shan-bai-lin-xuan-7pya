"""Edition-bound exact rational micro-batch gradient accumulator for timber weights."""

from __future__ import annotations

import json
import math
from fractions import Fraction
from typing import Iterable

from timber_select.archive_db.contracts import CheckpointEntry, RuleEdition
from timber_select.grain_norm.contracts import NormBatchEnvelope, NormalizedTimberVec
from timber_select.yard_fold.contracts import FoldedTimberScore

from .contracts import (
    AccumStepReport,
    EditionMismatchError,
    FitWeightVector,
)

ACCUM_FEATURES = ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density")


class MortiseFitAccumulator:
    """Accumulates exact rational micro-batch gradients with strict rule-edition isolation."""

    def __init__(
        self,
        edition_tag: str,
        initial_weights: dict[str, float],
        step_rate: float = 0.08,
        clip_norm: float = 1.5,
        rev_no: int = 0,
    ) -> None:
        self._edition_tag = edition_tag
        self._rev_no = rev_no
        self._step_rate = float(step_rate)
        self._clip_norm = float(clip_norm)
        self._weights: dict[str, Fraction] = {
            dim: Fraction(float(initial_weights.get(dim, 0.0)))
            for dim in ACCUM_FEATURES
        }
        self._grad_numerators: dict[str, Fraction] = {dim: Fraction(0) for dim in ACCUM_FEATURES}
        self._active_count: int = 0
        self._masked_skipped: int = 0
        self._seen_log_keys: set[tuple[str, str]] = set()

    @classmethod
    def from_edition(cls, edition: RuleEdition, rev_no: int = 0) -> MortiseFitAccumulator:
        weights = json.loads(edition.weights_json)
        policy = json.loads(edition.policy_json)
        return cls(
            edition_tag=edition.edition_tag,
            initial_weights=weights,
            step_rate=float(policy.get("step_rate", 0.08)),
            clip_norm=float(policy.get("clip_norm", 1.5)),
            rev_no=rev_no,
        )

    @property
    def edition_tag(self) -> str:
        return self._edition_tag

    @property
    def rev_no(self) -> int:
        return self._rev_no

    @property
    def pending_samples(self) -> int:
        return self._active_count

    def current_vector(self) -> FitWeightVector:
        return FitWeightVector(
            edition_tag=self._edition_tag,
            rev_no=self._rev_no,
            weights_exact=dict(self._weights),
            step_rate=self._step_rate,
            clip_norm=self._clip_norm,
        )

    def switch_edition(
        self,
        new_edition_tag: str,
        new_weights: dict[str, float],
        step_rate: float | None = None,
        clip_norm: float | None = None,
        rev_no: int = 0,
    ) -> None:
        """Explicitly transition to a new edition, purging any stale pending numerators."""
        self._edition_tag = new_edition_tag
        self._rev_no = rev_no
        if step_rate is not None:
            self._step_rate = float(step_rate)
        if clip_norm is not None:
            self._clip_norm = float(clip_norm)
        self._weights = {
            dim: Fraction(float(new_weights.get(dim, 0.0)))
            for dim in ACCUM_FEATURES
        }
        self.clear_pending()

    def clear_pending(self) -> None:
        """Zero out pending micro-batch accumulators without altering committed weights."""
        self._grad_numerators = {dim: Fraction(0) for dim in ACCUM_FEATURES}
        self._active_count = 0
        self._masked_skipped = 0
        self._seen_log_keys.clear()

    def accumulate_envelope(
        self,
        envelope: NormBatchEnvelope,
        yard_multipliers: dict[str, float] | None = None,
    ) -> int:
        """Accumulate exact rational squared-error gradients for one normalized micro-batch."""
        if envelope.edition_tag != self._edition_tag:
            raise EditionMismatchError(
                f"Cannot accumulate edition '{envelope.edition_tag}' into active accumulator "
                f"bound to edition '{self._edition_tag}'"
            )
        added = 0
        for vec in envelope.vectors:
            if not vec.is_active:
                self._masked_skipped += 1
                continue
            key = (vec.yard_code, vec.log_code)
            if key in self._seen_log_keys:
                continue
            self._seen_log_keys.add(key)

            mult = Fraction(float(yard_multipliers.get(vec.yard_code, 1.0))) if yard_multipliers else Fraction(1)
            if mult <= 0:
                self._masked_skipped += 1
                continue
            pred = self._predict_exact(vec)
            residual = pred - Fraction(vec.target_fit)
            for dim in ACCUM_FEATURES:
                coord = vec.z_exact.get(dim, Fraction(0))
                self._grad_numerators[dim] += mult * residual * coord
            self._active_count += 1
            added += 1
        return added

    def accumulate_envelopes(
        self,
        envelopes: Iterable[NormBatchEnvelope],
        yard_multipliers: dict[str, float] | None = None,
    ) -> int:
        total = 0
        for env in envelopes:
            total += self.accumulate_envelope(env, yard_multipliers=yard_multipliers)
        return total

    def accumulate_scores(
        self,
        scores: Iterable[FoldedTimberScore],
        vectors_by_key: dict[tuple[str, str], NormalizedTimberVec],
        yard_multipliers: dict[str, float] | None = None,
    ) -> int:
        """Accumulate gradients from pre-folded rational scores and matching vectors."""
        added = 0
        for score in scores:
            if score.edition_tag != self._edition_tag:
                raise EditionMismatchError(
                    f"Score edition '{score.edition_tag}' conflicts with '{self._edition_tag}'"
                )
            key = (score.yard_code, score.log_code)
            vec = vectors_by_key.get(key)
            if vec is None or not vec.is_active or key in self._seen_log_keys:
                self._masked_skipped += 1
                continue
            self._seen_log_keys.add(key)
            mult = Fraction(float(yard_multipliers.get(score.yard_code, 1.0))) if yard_multipliers else Fraction(1)
            if mult <= 0:
                self._masked_skipped += 1
                continue
            for dim in ACCUM_FEATURES:
                coord = vec.z_exact.get(dim, Fraction(0))
                self._grad_numerators[dim] += mult * score.residual_exact * coord
            self._active_count += 1
            added += 1
        return added

    def flush_step(self) -> AccumStepReport:
        """Apply one batch-invariant global gradient update and reset pending buffers."""
        prev_rev = self._rev_no
        num_strings = {
            dim: f"{self._grad_numerators[dim].numerator}/{self._grad_numerators[dim].denominator}"
            for dim in ACCUM_FEATURES
        }
        if self._active_count == 0:
            report = AccumStepReport(
                edition_tag=self._edition_tag,
                prev_rev_no=prev_rev,
                next_rev_no=prev_rev,
                active_samples=0,
                masked_skipped=self._masked_skipped,
                raw_grad_norm=0.0,
                clipped=False,
                mean_gradients={dim: 0.0 for dim in ACCUM_FEATURES},
                updated_weights={dim: float(self._weights[dim]) for dim in ACCUM_FEATURES},
                numerator_strings=num_strings,
            )
            self.clear_pending()
            return report

        mean_grads_exact = {
            dim: self._grad_numerators[dim] / self._active_count
            for dim in ACCUM_FEATURES
        }
        grad_sq_sum = sum((g * g for g in mean_grads_exact.values()), Fraction(0))
        grad_norm = math.sqrt(float(grad_sq_sum)) if grad_sq_sum > 0 else 0.0

        clipped = False
        scale_factor = Fraction(1)
        if self._clip_norm > 0.0 and grad_norm > self._clip_norm:
            clipped = True
            scale_factor = Fraction(self._clip_norm / grad_norm)

        lr_exact = Fraction(self._step_rate)
        for dim in ACCUM_FEATURES:
            effective_grad = mean_grads_exact[dim] * scale_factor
            self._weights[dim] = self._weights[dim] - (lr_exact * effective_grad)

        self._rev_no += 1
        report = AccumStepReport(
            edition_tag=self._edition_tag,
            prev_rev_no=prev_rev,
            next_rev_no=self._rev_no,
            active_samples=self._active_count,
            masked_skipped=self._masked_skipped,
            raw_grad_norm=grad_norm,
            clipped=clipped,
            mean_gradients={dim: float(mean_grads_exact[dim]) for dim in ACCUM_FEATURES},
            updated_weights={dim: float(self._weights[dim]) for dim in ACCUM_FEATURES},
            numerator_strings=num_strings,
        )
        self.clear_pending()
        return report

    def to_checkpoint(self, checkpoint_id: str, active_log_count: int) -> CheckpointEntry:
        """Serialize current weights and pending numerators for M6 archive persistence."""
        return CheckpointEntry(
            checkpoint_id=checkpoint_id,
            edition_tag=self._edition_tag,
            rev_no=self._rev_no,
            active_log_count=active_log_count,
            weights_map={dim: float(self._weights[dim]) for dim in ACCUM_FEATURES},
            numerator_map={
                dim: f"{self._grad_numerators[dim].numerator}/{self._grad_numerators[dim].denominator}"
                for dim in ACCUM_FEATURES
            },
            status="COMMITTED",
        )

    def restore_checkpoint(self, checkpoint: CheckpointEntry) -> None:
        """Restore committed weights from a checkpoint and purge any dirty pending buffer."""
        if checkpoint.edition_tag != self._edition_tag:
            raise EditionMismatchError(
                f"Checkpoint edition '{checkpoint.edition_tag}' conflicts with active '{self._edition_tag}'"
            )
        self._rev_no = checkpoint.rev_no
        self._weights = {
            dim: Fraction(float(checkpoint.weights_map.get(dim, 0.0)))
            for dim in ACCUM_FEATURES
        }
        self.clear_pending()

    def _predict_exact(self, vec: NormalizedTimberVec) -> Fraction:
        total = Fraction(0)
        for dim in ACCUM_FEATURES:
            total += self._weights[dim] * vec.z_exact.get(dim, Fraction(0))
        return total
