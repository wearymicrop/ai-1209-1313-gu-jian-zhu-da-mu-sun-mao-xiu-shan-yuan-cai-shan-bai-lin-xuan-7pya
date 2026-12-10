"""Unit tests for M5 rot_fence decay yard quarantine and rare giant-beam preservation."""

from __future__ import annotations

import unittest
from fractions import Fraction

from timber_select.rot_fence import RotFenceArbiter, RotFencePolicy
from timber_select.yard_fold import FoldedTimberScore, YardFoldResult, YardShardSummary


def _make_fold_result(
    candidates: list[FoldedTimberScore],
    summaries: dict[str, YardShardSummary],
    edition: str = "timber-v1.0",
) -> YardFoldResult:
    return YardFoldResult(
        edition_tag=edition,
        total_active=len(candidates),
        total_masked=0,
        global_score_sum=sum((c.exact_score for c in candidates), Fraction(0)),
        global_mean_score=float(sum((c.exact_score for c in candidates), Fraction(0)) / max(1, len(candidates))),
        ranked_candidates=tuple(candidates),
        yard_summaries=summaries,
    )


class TestRotFenceArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = RotFencePolicy(
            edition_tag="timber-v1.0",
            max_yard_rot_mean=0.35,
            max_yard_moisture_spread=5.0,
            downweight_factor=0.25,
            quarantine_rot_ceiling=0.60,
            rare_diameter_cm=68.0,
            max_rare_rot_index=0.14,
        )
        self.arbiter = RotFenceArbiter(self.policy)

    def test_sound_yard_keeps_full_weight(self) -> None:
        c1 = FoldedTimberScore("FIR-1", "YD-OK", "timber-v1.0", Fraction(2), 2.0, Fraction(0), 48.0, 0.05, 0.85, 1)
        s1 = YardShardSummary("YD-OK", "timber-v1.0", 1, Fraction(0), Fraction(0), Fraction(1, 20), Fraction(0), Fraction(0), 48.0, Fraction(2))
        res = self.arbiter.evaluate_selection(_make_fold_result([c1], {"YD-OK": s1}))
        self.assertEqual(res.verdicts["YD-OK"].status, "ACCEPTED")
        self.assertEqual(res.yard_multipliers["YD-OK"], 1.0)
        self.assertEqual(len(res.quarantine_lots), 0)

    def test_elevated_rot_yard_is_downweighted(self) -> None:
        c1 = FoldedTimberScore("FIR-M1", "YD-DAMP", "timber-v1.0", Fraction(2), 2.0, Fraction(0), 45.0, 0.42, 0.5, 1)
        s1 = YardShardSummary("YD-DAMP", "timber-v1.0", 1, Fraction(0), Fraction(0), Fraction(42, 100), Fraction(0), Fraction(0), 45.0, Fraction(2))
        res = self.arbiter.evaluate_selection(_make_fold_result([c1], {"YD-DAMP": s1}))
        self.assertEqual(res.verdicts["YD-DAMP"].status, "DOWNWEIGHTED")
        self.assertEqual(res.yard_multipliers["YD-DAMP"], 0.25)
        self.assertAlmostEqual(res.ranked_selection[0].adjusted_score, 0.5, places=12)

    def test_severe_rot_yard_quarantined_but_rare_giant_beam_preserved(self) -> None:
        rotted = FoldedTimberScore("FIR-BAD", "YD-SWAMP", "timber-v1.0", Fraction(1), 1.0, Fraction(0), 40.0, 0.85, 0.2, 2)
        giant = FoldedTimberScore("CYP-GIANT", "YD-SWAMP", "timber-v1.0", Fraction(3), 3.0, Fraction(0), 74.0, 0.06, 0.96, 1)
        # Yard average rot is 0.65 (quarantined)
        s1 = YardShardSummary("YD-SWAMP", "timber-v1.0", 2, Fraction(2), Fraction(4), Fraction(13, 10), Fraction(0), Fraction(0), 74.0, Fraction(1))
        res = self.arbiter.evaluate_selection(_make_fold_result([giant, rotted], {"YD-SWAMP": s1}))
        self.assertEqual(res.verdicts["YD-SWAMP"].status, "QUARANTINED")
        self.assertEqual(res.rare_preserved_count, 1)
        self.assertEqual(res.ranked_selection[0].log_code, "CYP-GIANT")
        self.assertEqual(res.ranked_selection[0].disposition, "RARE_PRESERVED")
        self.assertEqual(res.ranked_selection[0].applied_multiplier, 1.0)
        self.assertEqual(res.ranked_selection[1].disposition, "QUARANTINED")
        self.assertEqual(res.ranked_selection[1].adjusted_score, 0.0)

    def test_large_diameter_beam_with_high_rot_is_not_preserved(self) -> None:
        rotted_giant = FoldedTimberScore("CYP-HOLLOW", "YD-SWAMP", "timber-v1.0", Fraction(3), 3.0, Fraction(0), 78.0, 0.72, 0.1, 1)
        self.assertFalse(self.arbiter.is_rare_giant_beam(rotted_giant))

    def test_moisture_instability_triggers_downweight(self) -> None:
        c1 = FoldedTimberScore("FIR-1", "YD-WET", "timber-v1.0", Fraction(2), 2.0, Fraction(0), 46.0, 0.08, 0.7, 1)
        # moisture_z values [-6, +6] -> sum=0, sq_sum=72, active=2 -> spread=6.0 >= 5.0
        s1 = YardShardSummary("YD-WET", "timber-v1.0", 2, Fraction(0), Fraction(0), Fraction(16, 100), Fraction(0), Fraction(72), 46.0, Fraction(2))
        res = self.arbiter.evaluate_selection(_make_fold_result([c1], {"YD-WET": s1}))
        self.assertEqual(res.verdicts["YD-WET"].reason_code, "MOISTURE_INSTABILITY")
        self.assertEqual(res.verdicts["YD-WET"].status, "DOWNWEIGHTED")

    def test_quarantine_lot_records_preserved_codes(self) -> None:
        giant = FoldedTimberScore("CYP-RARE-9", "YD-SWAMP", "timber-v1.0", Fraction(4), 4.0, Fraction(0), 71.0, 0.05, 0.95, 1)
        s1 = YardShardSummary("YD-SWAMP", "timber-v1.0", 1, Fraction(0), Fraction(0), Fraction(7, 10), Fraction(0), Fraction(0), 71.0, Fraction(4))
        res = self.arbiter.evaluate_selection(_make_fold_result([giant], {"YD-SWAMP": s1}))
        self.assertEqual(len(res.quarantine_lots), 1)
        self.assertEqual(res.quarantine_lots[0].preserved_codes, ("CYP-RARE-9",))

    def test_rejects_mismatched_edition(self) -> None:
        res_bad = _make_fold_result([], {}, edition="timber-v2.0")
        with self.assertRaises(ValueError):
            self.arbiter.evaluate_selection(res_bad)


if __name__ == "__main__":
    unittest.main()
