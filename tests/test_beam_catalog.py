"""Unit tests for M1 beam_catalog micro-batch intake, slot masking, and cutoff isolation."""

from __future__ import annotations

import unittest

from timber_select.archive_db import RuleEdition
from timber_select.beam_catalog import BeamCatalogIntake, YardWindowRule


def _sample_record(
    log_code: str,
    yard_code: str = "YD-HUINAN",
    logged_epoch: int = 1765100000,
    is_empty: bool = False,
) -> dict[str, object]:
    return {
        "log_code": log_code,
        "yard_code": yard_code,
        "species": "cunninghamia_fir",
        "logged_epoch": logged_epoch,
        "moisture_pct": 11.5,
        "grain_mpa": 48.0,
        "shrink_ratio": 1.5,
        "ring_density": 6.5,
        "diameter_cm": 48.0,
        "rot_index": 0.05,
        "target_fit": 0.85,
        "is_empty_slot": is_empty,
    }


class TestBeamCatalogIntake(unittest.TestCase):
    def setUp(self) -> None:
        self.edition = RuleEdition(
            edition_tag="timber-v1.0",
            rev_no=1,
            cutoff_epoch=1765200000,
            weights_json="{}",
            policy_json="{}",
        )
        self.intake = BeamCatalogIntake.from_edition(self.edition)

    def test_masks_explicit_and_blank_empty_slots(self) -> None:
        raw = [
            _sample_record("FIR-01"),
            _sample_record("", is_empty=False),
            _sample_record("PAD-01", is_empty=True),
        ]
        batch = self.intake.ingest_records(raw, batch_id="b-mask")
        self.assertEqual(batch.summary.active_count, 1)
        self.assertEqual(batch.summary.empty_slot_count, 2)
        inactive = [e for e in batch.entries if not e.is_active]
        self.assertTrue(all(e.mask_reason == "EMPTY_SLOT" for e in inactive))

    def test_blocks_future_timestamp_leakage_beyond_cutoff(self) -> None:
        raw = [
            _sample_record("FIR-VALID", logged_epoch=1765200000),
            _sample_record("FIR-FUTURE", logged_epoch=1765200001),
        ]
        batch = self.intake.ingest_records(raw)
        self.assertEqual(batch.summary.active_count, 1)
        self.assertEqual(batch.summary.future_filtered_count, 1)
        active_codes = [e.log_code for e in batch.entries if e.is_active]
        self.assertEqual(active_codes, ["FIR-VALID"])

    def test_deterministic_deduplication_across_permutations(self) -> None:
        r1 = _sample_record("FIR-DUP", logged_epoch=1765100000)
        r2 = _sample_record("FIR-DUP", logged_epoch=1765100000)
        r3 = _sample_record("FIR-OK", logged_epoch=1765100050)
        b_fwd = self.intake.ingest_records([r1, r2, r3])
        b_rev = self.intake.ingest_records([r3, r2, r1])
        self.assertEqual(b_fwd.summary.duplicate_dropped_count, 1)
        self.assertEqual(b_rev.summary.duplicate_dropped_count, 1)
        self.assertEqual(
            self.intake.batch_fingerprint(b_fwd),
            self.intake.batch_fingerprint(b_rev),
        )

    def test_retracted_yard_exclusion_masking(self) -> None:
        intake = BeamCatalogIntake(
            YardWindowRule(
                edition_tag="timber-v1.0",
                cutoff_epoch=1765200000,
                excluded_yards=frozenset({"YD-SWAMP"}),
            )
        )
        raw = [
            _sample_record("FIR-A", yard_code="YD-SHANXI"),
            _sample_record("FIR-B", yard_code="YD-SWAMP"),
        ]
        batch = intake.ingest_records(raw)
        self.assertEqual(batch.summary.active_count, 1)
        self.assertEqual(batch.summary.retracted_yard_count, 1)

    def test_micro_batch_partition_preserves_total_active_count(self) -> None:
        raw = [_sample_record(f"FIR-{i:02d}") for i in range(7)]
        slices = self.intake.partition_micro_batches(raw, micro_size=3, prefix="part")
        self.assertEqual(len(slices), 3)
        self.assertEqual(sum(s.summary.active_count for s in slices), 7)

    def test_non_finite_feature_values_sanitized_to_none(self) -> None:
        rec = _sample_record("FIR-NAN")
        rec["moisture_pct"] = float("nan")
        rec["grain_mpa"] = float("inf")
        batch = self.intake.ingest_records([rec])
        entry = batch.entries[0]
        self.assertTrue(entry.is_active)
        self.assertIsNone(entry.moisture_pct)
        self.assertIsNone(entry.grain_mpa)

    def test_invalid_micro_size_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.intake.partition_micro_batches([_sample_record("FIR-1")], micro_size=0)


if __name__ == "__main__":
    unittest.main()
