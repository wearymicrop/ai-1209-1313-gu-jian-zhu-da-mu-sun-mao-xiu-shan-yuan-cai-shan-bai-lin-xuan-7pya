"""Unit tests for M4 fit_accum micro-batch gradient accumulation and edition isolation."""

from __future__ import annotations

import unittest
from fractions import Fraction

from timber_select.archive_db import CheckpointEntry
from timber_select.fit_accum import EditionMismatchError, MortiseFitAccumulator
from timber_select.grain_norm import NormBatchEnvelope, NormalizedTimberVec


def _vec(code: str, z: tuple[int, int, int, int], target: float, edition: str = "timber-v1.0", active: bool = True) -> NormalizedTimberVec:
    names = ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density")
    exact = {k: Fraction(v, 2) for k, v in zip(names, z)}
    return NormalizedTimberVec(
        log_code=code,
        yard_code="YD-A",
        edition_tag=edition,
        z_values={k: float(v) for k, v in exact.items()},
        z_exact=exact,
        imputed_fields=(),
        diameter_cm=48.0,
        rot_index=0.05,
        target_fit=target,
        is_active=active,
    )


class TestMortiseFitAccumulator(unittest.TestCase):
    def setUp(self) -> None:
        self.init_w = {
            "moisture_pct": -0.25,
            "grain_mpa": 0.40,
            "shrink_ratio": -0.20,
            "ring_density": 0.35,
        }

    def test_micro_batch_and_full_batch_produce_identical_updated_weights(self) -> None:
        vecs = [
            _vec("L1", (1, 2, -1, 3), 0.9),
            _vec("L2", (-2, 1, 2, -1), 0.6),
            _vec("L3", (3, -1, 1, 2), 0.75),
            _vec("L4", (-1, 3, -2, 1), 0.95),
        ]
        acc_full = MortiseFitAccumulator("timber-v1.0", self.init_w, step_rate=0.1, clip_norm=2.0)
        acc_full.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "full", tuple(vecs)))
        rep_full = acc_full.flush_step()

        acc_micro = MortiseFitAccumulator("timber-v1.0", self.init_w, step_rate=0.1, clip_norm=2.0)
        for idx, v in enumerate(reversed(vecs)):
            acc_micro.accumulate_envelope(NormBatchEnvelope("timber-v1.0", f"s-{idx}", (v,)))
        rep_micro = acc_micro.flush_step()

        self.assertEqual(rep_full.active_samples, rep_micro.active_samples)
        for k in self.init_w:
            self.assertAlmostEqual(rep_full.updated_weights[k], rep_micro.updated_weights[k], places=14)

    def test_edition_mismatch_raises_and_switch_edition_purges_stale_state(self) -> None:
        acc = MortiseFitAccumulator("timber-v1.0", self.init_w)
        acc.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "b1", (_vec("L1", (2, 2, 1, 1), 0.8),)))
        self.assertEqual(acc.pending_samples, 1)

        with self.assertRaises(EditionMismatchError):
            acc.accumulate_envelope(
                NormBatchEnvelope("timber-v2.0", "b2", (_vec("L2", (1, 1, 1, 1), 0.8, edition="timber-v2.0"),))
            )

        acc.switch_edition("timber-v2.0", self.init_w)
        self.assertEqual(acc.edition_tag, "timber-v2.0")
        self.assertEqual(acc.pending_samples, 0)

    def test_masked_slots_do_not_dilute_gradient_denominator(self) -> None:
        v1 = _vec("L1", (2, 4, 0, 2), 0.9, active=True)
        pad = _vec("", (99, 99, 99, 99), 99.0, active=False)

        acc_a = MortiseFitAccumulator("timber-v1.0", self.init_w)
        acc_a.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "a", (v1,)))
        rep_a = acc_a.flush_step()

        acc_b = MortiseFitAccumulator("timber-v1.0", self.init_w)
        acc_b.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "b", (v1, pad)))
        rep_b = acc_b.flush_step()

        self.assertEqual(rep_b.masked_skipped, 1)
        self.assertEqual(rep_a.mean_gradients, rep_b.mean_gradients)

    def test_l2_norm_clipping_caps_extreme_gradient_step(self) -> None:
        huge = _vec("HUGE", (40, 40, -40, 40), 0.1)
        acc = MortiseFitAccumulator("timber-v1.0", self.init_w, step_rate=0.1, clip_norm=0.5)
        acc.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "h", (huge,)))
        rep = acc.flush_step()
        self.assertTrue(rep.clipped)
        self.assertGreater(rep.raw_grad_norm, 0.5)
        delta_sq = sum((rep.updated_weights[k] - self.init_w[k]) ** 2 for k in self.init_w)
        self.assertAlmostEqual(delta_sq ** 0.5, 0.1 * 0.5, places=12)

    def test_zero_yard_multiplier_skips_quarantined_yard_gradient(self) -> None:
        v1 = _vec("L1", (2, 2, 0, 2), 0.8)
        acc = MortiseFitAccumulator("timber-v1.0", self.init_w)
        added = acc.accumulate_envelope(
            NormBatchEnvelope("timber-v1.0", "q", (v1,)),
            yard_multipliers={"YD-A": 0.0},
        )
        self.assertEqual(added, 0)
        rep = acc.flush_step()
        self.assertEqual(rep.active_samples, 0)
        self.assertEqual(rep.updated_weights, self.init_w)

    def test_checkpoint_roundtrip_and_dirty_buffer_purge_on_restore(self) -> None:
        acc = MortiseFitAccumulator("timber-v1.0", self.init_w)
        acc.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "b1", (_vec("L1", (1, 2, 0, 1), 0.9),)))
        acc.flush_step()
        ckpt = acc.to_checkpoint("ckpt-1", active_log_count=1)

        # Pollute pending buffer before restore
        acc.accumulate_envelope(NormBatchEnvelope("timber-v1.0", "b2", (_vec("L2", (8, 8, 8, 8), 0.1),)))
        self.assertEqual(acc.pending_samples, 1)
        acc.restore_checkpoint(ckpt)
        self.assertEqual(acc.pending_samples, 0)
        self.assertEqual(acc.rev_no, ckpt.rev_no)

    def test_restore_checkpoint_rejects_wrong_edition(self) -> None:
        acc = MortiseFitAccumulator("timber-v1.0", self.init_w)
        wrong = CheckpointEntry("c-bad", "timber-v2.0", 1, 2, self.init_w, {})
        with self.assertRaises(EditionMismatchError):
            acc.restore_checkpoint(wrong)


if __name__ == "__main__":
    unittest.main()
