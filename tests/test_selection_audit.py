"""Unit tests for M7 selection_audit five-way parity, reconciliation, and O(N) benchmarks."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from timber_select.archive_db import RuleEdition
from timber_select.beam_catalog import BeamCatalogIntake
from timber_select.grain_norm import GrainNormalizer
from timber_select.rot_fence import RotFenceArbiter
from timber_select.selection_audit import SelectionAuditor
from timber_select.yard_fold import YardRationalFolder


def _load_fixture() -> tuple[RuleEdition, list[dict[str, object]]]:
    data_dir = Path(__file__).resolve().parents[1] / "data"
    policy = json.loads((data_dir / "timber_policy.json").read_text(encoding="utf-8"))
    spec = policy["editions"]["timber-v1.0"]
    edition = RuleEdition(
        edition_tag="timber-v1.0",
        rev_no=1,
        cutoff_epoch=int(spec["cutoff_epoch"]),
        weights_json=json.dumps(spec["feature_weights"]),
        policy_json=json.dumps(spec),
    )
    records = json.loads((data_dir / "timber_batches.json").read_text(encoding="utf-8"))["records"]
    return edition, records


class TestSelectionAuditor(unittest.TestCase):
    def setUp(self) -> None:
        self.edition, self.records = _load_fixture()
        self.auditor = SelectionAuditor(self.edition, tolerance=1e-12)

    def test_five_way_parity_passes_all_five_modes(self) -> None:
        report = self.auditor.run_five_way_parity(self.records, micro_size=3, seed=1313)
        self.assertTrue(report.passed)
        self.assertTrue(report.ranking_identical)
        self.assertEqual(len(report.snapshots), 5)
        self.assertLessEqual(report.max_score_drift, 1e-12)
        self.assertLessEqual(report.max_weight_drift, 1e-12)

    def test_five_way_parity_holds_across_different_shuffle_seeds(self) -> None:
        r1 = self.auditor.run_five_way_parity(self.records, micro_size=2, seed=7)
        r2 = self.auditor.run_five_way_parity(self.records, micro_size=4, seed=99)
        self.assertTrue(r1.passed)
        self.assertTrue(r2.passed)
        self.assertEqual(r1.snapshots[0].top_ranking, r2.snapshots[0].top_ranking)

    def test_extreme_offset_and_scale_check_passes(self) -> None:
        check = self.auditor.run_extreme_scale_check()
        self.assertTrue(check["parity_passed"])
        self.assertTrue(check["all_finite"])
        self.assertTrue(check["zero_variance_guarded"])
        self.assertAlmostEqual(check["moisture_variance"], 2.0, places=12)

    def test_reconcile_fencing_conserves_candidates_and_balance(self) -> None:
        intake = BeamCatalogIntake.from_edition(self.edition)
        norm = GrainNormalizer.from_edition(self.edition)
        folder = YardRationalFolder(self.edition.edition_tag, json.loads(self.edition.weights_json))
        fence = RotFenceArbiter.from_edition(self.edition)

        batch = intake.ingest_records(self.records)
        env = norm.normalize_batch(batch)
        folded = folder.fold_envelope(env)
        fenced = fence.evaluate_selection(folded)
        digest = self.auditor.reconcile_fencing(folded, fenced)

        self.assertTrue(digest.score_balance_ok)
        self.assertEqual(digest.pre_fence_count, digest.post_fence_count)
        self.assertGreaterEqual(digest.rare_preserved_count, 2)
        self.assertGreaterEqual(digest.quarantined_count, 1)

    def test_benchmark_reports_positive_throughput_and_peak_memory(self) -> None:
        metric = self.auditor.run_benchmark(total_items=120, batch_count=6)
        self.assertEqual(metric.total_items, 120)
        self.assertGreater(metric.items_per_sec, 0.0)
        self.assertGreaterEqual(metric.p95_batch_ms, 0.0)
        self.assertGreater(metric.peak_mem_kb, 0.0)

    def test_empty_records_parity_handles_gracefully(self) -> None:
        report = self.auditor.run_five_way_parity([], micro_size=2)
        self.assertTrue(report.passed)
        self.assertEqual(report.snapshots[0].active_count, 0)


if __name__ == "__main__":
    unittest.main()
