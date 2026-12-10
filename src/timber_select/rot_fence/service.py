"""Decay-shard quarantine and rare large-diameter beam long-tail preservation engine."""

from __future__ import annotations

import json
import math
from fractions import Fraction

from timber_select.archive_db.contracts import QuarantinedLot, RuleEdition
from timber_select.fit_accum.contracts import FitWeightVector
from timber_select.yard_fold.contracts import (
    FoldedTimberScore,
    YardFoldResult,
    YardShardSummary,
)

from .contracts import (
    FencedCandidate,
    FencedSelectionResult,
    RotFencePolicy,
    YardRiskVerdict,
)


class RotFenceArbiter:
    """Screens insect-bored or heart-rot yard shards while protecting rare giant-diameter logs."""

    def __init__(self, policy: RotFencePolicy) -> None:
        self._policy = policy

    @classmethod
    def from_edition(cls, edition: RuleEdition) -> RotFenceArbiter:
        raw_policy = json.loads(edition.policy_json).get("rot_policy", {})
        policy = RotFencePolicy(
            edition_tag=edition.edition_tag,
            max_yard_rot_mean=float(raw_policy.get("max_yard_rot_mean", 0.38)),
            max_yard_moisture_spread=float(raw_policy.get("max_yard_moisture_spread", 6.5)),
            downweight_factor=float(raw_policy.get("downweight_factor", 0.25)),
            quarantine_rot_ceiling=float(raw_policy.get("quarantine_rot_ceiling", 0.62)),
            rare_diameter_cm=float(raw_policy.get("rare_diameter_cm", 68.0)),
            max_rare_rot_index=float(raw_policy.get("max_rare_rot_index", 0.14)),
        )
        return cls(policy)

    @property
    def policy(self) -> RotFencePolicy:
        return self._policy

    def is_rare_giant_beam(self, candidate: FoldedTimberScore) -> bool:
        """Identify sound, rare large-diameter ancient logs eligible for long-tail protection."""
        return (
            candidate.diameter_cm >= self._policy.rare_diameter_cm
            and candidate.rot_index <= self._policy.max_rare_rot_index
        )

    def evaluate_selection(
        self,
        fold_result: YardFoldResult,
        weight_vec: FitWeightVector | None = None,
    ) -> FencedSelectionResult:
        """Screen yard shards and apply deterministic multipliers with rare-beam protection."""
        if fold_result.edition_tag != self._policy.edition_tag:
            raise ValueError(
                f"Fold edition '{fold_result.edition_tag}' mismatches fence edition '{self._policy.edition_tag}'"
            )
        if weight_vec is not None and weight_vec.edition_tag != self._policy.edition_tag:
            raise ValueError(
                f"Weight edition '{weight_vec.edition_tag}' mismatches fence edition '{self._policy.edition_tag}'"
            )

        rare_by_yard: dict[str, list[str]] = {}
        for item in fold_result.ranked_candidates:
            if self.is_rare_giant_beam(item):
                rare_by_yard.setdefault(item.yard_code, []).append(item.log_code)

        verdicts: dict[str, YardRiskVerdict] = {}
        yard_multipliers: dict[str, float] = {}
        quarantines: list[QuarantinedLot] = []

        for yard_code, summary in sorted(fold_result.yard_summaries.items()):
            verdict = self._judge_yard(summary, tuple(sorted(rare_by_yard.get(yard_code, ()))))
            verdicts[yard_code] = verdict
            yard_multipliers[yard_code] = verdict.multiplier
            if verdict.status in {"QUARANTINED", "DOWNWEIGHTED"}:
                quarantines.append(
                    QuarantinedLot(
                        yard_code=yard_code,
                        edition_tag=self._policy.edition_tag,
                        reason_code=verdict.reason_code,
                        mean_rot_index=verdict.mean_rot_index,
                        log_count=summary.active_count,
                        preserved_codes=verdict.preserved_rare_codes,
                    )
                )

        adjusted_list: list[FencedCandidate] = []
        rare_preserved_count = 0
        for item in fold_result.ranked_candidates:
            verdict = verdicts.get(item.yard_code)
            base_mult = verdict.multiplier if verdict else 1.0
            base_status = verdict.status if verdict else "ACCEPTED"

            if self.is_rare_giant_beam(item):
                applied_mult = 1.0
                disposition = "RARE_PRESERVED"
                rare_preserved_count += 1
            elif item.rot_index >= self._policy.quarantine_rot_ceiling:
                applied_mult = 0.0
                disposition = "QUARANTINED"
            else:
                applied_mult = base_mult
                disposition = base_status

            mult_rat = Fraction(applied_mult)
            adj_exact = item.exact_score * mult_rat
            adjusted_list.append(
                FencedCandidate(
                    log_code=item.log_code,
                    yard_code=item.yard_code,
                    edition_tag=self._policy.edition_tag,
                    raw_score=item.score_float,
                    adjusted_score=float(adj_exact),
                    adjusted_exact=adj_exact,
                    applied_multiplier=applied_mult,
                    disposition=disposition,
                    diameter_cm=item.diameter_cm,
                    rot_index=item.rot_index,
                )
            )

        # Eligible candidates ranked before quarantined ones, with exact tie-breaking
        ordered = sorted(
            adjusted_list,
            key=lambda c: (
                1 if c.disposition == "QUARANTINED" else 0,
                -c.adjusted_exact,
                c.yard_code,
                c.log_code,
            ),
        )
        ranked = tuple(
            FencedCandidate(
                log_code=c.log_code,
                yard_code=c.yard_code,
                edition_tag=c.edition_tag,
                raw_score=c.raw_score,
                adjusted_score=c.adjusted_score,
                adjusted_exact=c.adjusted_exact,
                applied_multiplier=c.applied_multiplier,
                disposition=c.disposition,
                diameter_cm=c.diameter_cm,
                rot_index=c.rot_index,
                rank_index=idx,
            )
            for idx, c in enumerate(ordered, start=1)
        )

        return FencedSelectionResult(
            edition_tag=self._policy.edition_tag,
            verdicts=verdicts,
            yard_multipliers=yard_multipliers,
            ranked_selection=ranked,
            quarantine_lots=tuple(quarantines),
            rare_preserved_count=rare_preserved_count,
        )

    def _judge_yard(
        self,
        summary: YardShardSummary,
        preserved_codes: tuple[str, ...],
    ) -> YardRiskVerdict:
        mean_rot = summary.mean_rot
        spread = self._compute_moisture_spread(summary)

        if mean_rot >= self._policy.quarantine_rot_ceiling:
            return YardRiskVerdict(
                yard_code=summary.yard_code,
                edition_tag=self._policy.edition_tag,
                status="QUARANTINED",
                multiplier=0.0,
                mean_rot_index=mean_rot,
                moisture_spread=spread,
                reason_code="SEVERE_HEART_ROT",
                preserved_rare_codes=preserved_codes,
            )

        if mean_rot >= self._policy.max_yard_rot_mean:
            return YardRiskVerdict(
                yard_code=summary.yard_code,
                edition_tag=self._policy.edition_tag,
                status="DOWNWEIGHTED",
                multiplier=self._policy.downweight_factor,
                mean_rot_index=mean_rot,
                moisture_spread=spread,
                reason_code="ELEVATED_ROT_INDEX",
                preserved_rare_codes=preserved_codes,
            )

        if spread >= self._policy.max_yard_moisture_spread:
            return YardRiskVerdict(
                yard_code=summary.yard_code,
                edition_tag=self._policy.edition_tag,
                status="DOWNWEIGHTED",
                multiplier=self._policy.downweight_factor,
                mean_rot_index=mean_rot,
                moisture_spread=spread,
                reason_code="MOISTURE_INSTABILITY",
                preserved_rare_codes=preserved_codes,
            )

        return YardRiskVerdict(
            yard_code=summary.yard_code,
            edition_tag=self._policy.edition_tag,
            status="ACCEPTED",
            multiplier=1.0,
            mean_rot_index=mean_rot,
            moisture_spread=spread,
            reason_code="SOUND_YARD",
            preserved_rare_codes=preserved_codes,
        )

    @staticmethod
    def _compute_moisture_spread(summary: YardShardSummary) -> float:
        if summary.active_count <= 1:
            return 0.0
        mean_m = summary.moisture_z_sum / summary.active_count
        var_m = (summary.moisture_z_sq_sum / summary.active_count) - (mean_m * mean_m)
        if var_m <= 0:
            return 0.0
        return math.sqrt(float(var_m))
