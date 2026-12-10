"""Unit tests for M2 grain_norm rational anchor normalization and extreme-scale stability."""

from __future__ import annotations

import math
import unittest

from timber_select.archive_db import RuleEdition
from timber_select.beam_catalog import BeamCatalogIntake
from timber_select.grain_norm import GrainNormalizer


class TestGrainNormalizer(unittest.TestCase):
    def setUp(self) -> None:
        self.edition = RuleEdition(
            edition_tag="timber-v1.0",
            rev_no=1,
            cutoff_epoch=1765200000,
            weights_json="{}",
            policy_json='{"sentinel_values": [-999.0, -9999.0], "feature_fallbacks": {"moisture_pct": 12.0, "grain_mpa": 45.0, "shrink_ratio": 1.6, "ring_density": 6.0}}',
        )
        self.intake = BeamCatalogIntake.from_edition(self.edition)
        self.normalizer = GrainNormalizer.from_edition(self.edition)

    def test_huge_offset_avoids_catastrophic_cancellation(self) -> None:
        raw = [
            {
                "log_code": f"OFF-{i}",
                "yard_code": "YD-A",
                "logged_epoch": 1765100000 + i,
                "moisture_pct": 1e9 + float(i + 1),
                "grain_mpa": 40.0 + i,
                "shrink_ratio": 1.5 + 0.1 * i,
                "ring_density": 6.0 + i,
                "diameter_cm": 50.0,
                "rot_index": 0.05,
                "target_fit": 0.8,
            }
            for i in range(4)
        ]
        batch = self.intake.ingest_records(raw)
        stats = self.normalizer.fit_anchor_table([batch])
        # Exact variance of [1, 2, 3, 4] is 1.25
        self.assertAlmostEqual(float(stats["moisture_pct"].variance_exact), 1.25, places=12)
        env = self.normalizer.normalize_batch(batch, stats)
        z_vals = [v.z_values["moisture_pct"] for v in env.vectors if v.is_active]
        self.assertAlmostEqual(sum(z_vals), 0.0, places=12)

    def test_extreme_scales_1e120_and_1e_minus_120_no_overflow_or_underflow(self) -> None:
        raw = [
            {
                "log_code": f"EXT-{i}",
                "yard_code": "YD-EXT",
                "logged_epoch": 1765100000 + i,
                "moisture_pct": 1e120 * float(i + 1),
                "grain_mpa": 1e-120 * float(i + 1),
                "shrink_ratio": 1.5 + 0.1 * i,
                "ring_density": 5.0 + i,
                "diameter_cm": 45.0,
                "rot_index": 0.04,
                "target_fit": 0.7,
            }
            for i in range(3)
        ]
        batch = self.intake.ingest_records(raw)
        stats = self.normalizer.fit_anchor_table([batch])
        env = self.normalizer.normalize_batch(batch, stats)
        self.assertFalse(stats["moisture_pct"].is_constant)
        self.assertFalse(stats["grain_mpa"].is_constant)
        for vec in env.vectors:
            for val in vec.z_values.values():
                self.assertTrue(math.isfinite(val))
        # Normalized [-1, 0, +1] * sqrt(3/2) = [-1.22474487..., 0, +1.22474487...]
        z_hi = [v.z_values["moisture_pct"] for v in env.vectors]
        z_lo = [v.z_values["grain_mpa"] for v in env.vectors]
        for a, b in zip(z_hi, z_lo):
            self.assertAlmostEqual(a, b, places=10)

    def test_zero_variance_dimension_returns_zero_without_division_error(self) -> None:
        raw = [
            {
                "log_code": f"CONST-{i}",
                "yard_code": "YD-C",
                "logged_epoch": 1765100000 + i,
                "moisture_pct": 12.0,
                "grain_mpa": 48.0,
                "shrink_ratio": 1.55,
                "ring_density": 7.0,
                "diameter_cm": 50.0,
                "rot_index": 0.05,
                "target_fit": 0.8,
            }
            for i in range(4)
        ]
        batch = self.intake.ingest_records(raw)
        stats = self.normalizer.fit_anchor_table([batch])
        self.assertTrue(stats["moisture_pct"].is_constant)
        env = self.normalizer.normalize_batch(batch, stats)
        self.assertTrue(all(v.z_values["moisture_pct"] == 0.0 for v in env.vectors))

    def test_sentinel_values_do_not_pollute_mean_or_variance(self) -> None:
        raw = [
            {"log_code": "S-1", "yard_code": "Y1", "logged_epoch": 1765100001, "moisture_pct": 10.0, "grain_mpa": 40.0, "shrink_ratio": 1.5, "ring_density": 6.0, "diameter_cm": 45.0, "rot_index": 0.05, "target_fit": 0.8},
            {"log_code": "S-2", "yard_code": "Y1", "logged_epoch": 1765100002, "moisture_pct": 14.0, "grain_mpa": 44.0, "shrink_ratio": 1.7, "ring_density": 8.0, "diameter_cm": 45.0, "rot_index": 0.05, "target_fit": 0.8},
            {"log_code": "S-3", "yard_code": "Y1", "logged_epoch": 1765100003, "moisture_pct": -999.0, "grain_mpa": 42.0, "shrink_ratio": 1.6, "ring_density": 7.0, "diameter_cm": 45.0, "rot_index": 0.05, "target_fit": 0.8},
        ]
        batch = self.intake.ingest_records(raw)
        stats = self.normalizer.fit_anchor_table([batch])
        self.assertEqual(stats["moisture_pct"].valid_count, 2)
        self.assertAlmostEqual(float(stats["moisture_pct"].mean_exact), 12.0, places=12)
        env = self.normalizer.normalize_batch(batch, stats)
        s3 = next(v for v in env.vectors if v.log_code == "S-3")
        self.assertIn("moisture_pct", s3.imputed_fields)
        self.assertEqual(s3.z_values["moisture_pct"], 0.0)

    def test_masked_padding_slots_produce_zero_vectors_and_zero_stat_weight(self) -> None:
        raw = [
            {"log_code": "A-1", "yard_code": "Y1", "logged_epoch": 1765100001, "moisture_pct": 10.0, "grain_mpa": 40.0, "shrink_ratio": 1.5, "ring_density": 6.0, "diameter_cm": 45.0, "rot_index": 0.05, "target_fit": 0.8},
            {"log_code": "A-2", "yard_code": "Y1", "logged_epoch": 1765100002, "moisture_pct": 14.0, "grain_mpa": 44.0, "shrink_ratio": 1.7, "ring_density": 8.0, "diameter_cm": 45.0, "rot_index": 0.05, "target_fit": 0.8},
            {"log_code": "", "yard_code": "Y1", "logged_epoch": 1765100003, "moisture_pct": 9999.0, "grain_mpa": 9999.0, "shrink_ratio": 99.0, "ring_density": 99.0, "diameter_cm": 0.0, "rot_index": 0.0, "target_fit": 0.0, "is_empty_slot": True},
        ]
        batch = self.intake.ingest_records(raw)
        stats = self.normalizer.fit_anchor_table([batch])
        self.assertEqual(stats["moisture_pct"].valid_count, 2)
        env = self.normalizer.normalize_batch(batch, stats)
        masked_vecs = [v for v in env.vectors if not v.is_active]
        self.assertEqual(len(masked_vecs), 1)
        self.assertTrue(all(val == 0.0 for val in masked_vecs[0].z_values.values()))

    def test_associative_moment_merging_across_batch_splits(self) -> None:
        raw = [
            {"log_code": f"M-{i}", "yard_code": "Y1", "logged_epoch": 1765100000 + i, "moisture_pct": 10.0 + i * 0.7, "grain_mpa": 42.0 + i * 1.3, "shrink_ratio": 1.4 + i * 0.05, "ring_density": 5.5 + i * 0.4, "diameter_cm": 48.0, "rot_index": 0.05, "target_fit": 0.8}
            for i in range(6)
        ]
        full = self.intake.ingest_records(raw)
        slices = self.intake.partition_micro_batches(raw, micro_size=2)
        st_full = self.normalizer.fit_anchor_table([full])
        st_micro = self.normalizer.fit_anchor_table(slices)
        st_rev = self.normalizer.fit_anchor_table(list(reversed(slices)))
        for dim in ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density"):
            self.assertEqual(st_full[dim].mean_exact, st_micro[dim].mean_exact)
            self.assertEqual(st_full[dim].variance_exact, st_rev[dim].variance_exact)

    def test_rejects_mismatched_edition_batch(self) -> None:
        other_ed = RuleEdition("timber-v2.0", 1, 1765200000, "{}", "{}")
        other_intake = BeamCatalogIntake.from_edition(other_ed)
        batch = other_intake.ingest_records([])
        with self.assertRaises(ValueError):
            self.normalizer.normalize_batch(batch)


if __name__ == "__main__":
    unittest.main()
