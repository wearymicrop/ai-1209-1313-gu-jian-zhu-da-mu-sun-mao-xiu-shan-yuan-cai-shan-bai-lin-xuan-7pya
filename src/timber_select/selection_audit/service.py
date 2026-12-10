"""Five-way parity verification, score reconciliation, and O(N) performance benchmarking."""

from __future__ import annotations

import json
import math
import random
import time
import tracemalloc
from typing import Any

from timber_select.archive_db.contracts import RuleEdition
from timber_select.beam_catalog.service import BeamCatalogIntake
from timber_select.fit_accum.service import MortiseFitAccumulator
from timber_select.grain_norm.service import GrainNormalizer
from timber_select.rot_fence.contracts import FencedSelectionResult
from timber_select.rot_fence.service import RotFenceArbiter
from timber_select.yard_fold.contracts import YardFoldResult
from timber_select.yard_fold.service import YardRationalFolder

from .contracts import (
    BenchmarkMetric,
    FiveWayParityReport,
    ParityModeSnapshot,
    ReconciliationDigest,
)


class SelectionAuditor:
    """Audits multi-mode numerical equivalence, ranking reconciliation, and O(N) scaling."""

    def __init__(self, edition: RuleEdition, tolerance: float = 1e-12) -> None:
        self._edition = edition
        self._tolerance = float(tolerance)
        self._weights = json.loads(edition.weights_json)

    def reconcile_fencing(
        self,
        fold_result: YardFoldResult,
        fenced_result: FencedSelectionResult,
    ) -> ReconciliationDigest:
        """Verify candidate conservation and disposition accounting before/after rot fencing."""
        pre_codes = {c.log_code for c in fold_result.ranked_candidates}
        post_codes = {c.log_code for c in fenced_result.ranked_selection}
        quarantined_cnt = sum(
            1 for c in fenced_result.ranked_selection if c.disposition == "QUARANTINED"
        )
        top_code = (
            fenced_result.ranked_selection[0].log_code
            if fenced_result.ranked_selection
            else ""
        )
        # Verify adjusted scores match raw_score * applied_multiplier exactly
        score_ok = pre_codes == post_codes and all(
            math.isclose(
                cand.adjusted_score,
                cand.raw_score * cand.applied_multiplier,
                rel_tol=1e-9,
                abs_tol=1e-12,
            )
            for cand in fenced_result.ranked_selection
        )
        return ReconciliationDigest(
            edition_tag=self._edition.edition_tag,
            pre_fence_count=len(pre_codes),
            post_fence_count=len(post_codes),
            quarantined_count=quarantined_cnt,
            rare_preserved_count=fenced_result.rare_preserved_count,
            top_candidate_code=top_code,
            score_balance_ok=score_ok,
        )

    def run_five_way_parity(
        self,
        raw_records: list[dict[str, Any]],
        micro_size: int = 3,
        seed: int = 1313,
    ) -> FiveWayParityReport:
        """Execute single-item, micro-batch, full-batch, shuffled, and padded modes and compare."""
        rng = random.Random(seed)
        shuffled = list(raw_records)
        rng.shuffle(shuffled)

        padded = list(raw_records) + [
            {
                "log_code": "",
                "yard_code": "YD-PAD",
                "species": "pad_slot",
                "logged_epoch": self._edition.cutoff_epoch - 10,
                "moisture_pct": 999.0,
                "grain_mpa": -500.0,
                "shrink_ratio": 10.0,
                "ring_density": 0.0,
                "diameter_cm": 0.0,
                "rot_index": 0.99,
                "target_fit": 99.0,
                "is_empty_slot": True,
            },
            {
                "log_code": "PAD-EMPTY-2",
                "yard_code": "",
                "species": "pad_slot",
                "logged_epoch": self._edition.cutoff_epoch - 5,
                "moisture_pct": -999.0,
                "grain_mpa": -999.0,
                "shrink_ratio": -999.0,
                "ring_density": -999.0,
                "diameter_cm": 0.0,
                "rot_index": 0.0,
                "target_fit": 0.0,
                "is_empty_slot": True,
            },
        ]

        modes = (
            ("single_item", raw_records, 1),
            ("micro_batch", raw_records, max(1, micro_size)),
            ("full_batch", raw_records, max(1, len(raw_records))),
            ("shuffled", shuffled, max(1, micro_size)),
            ("padded_slots", padded, max(1, micro_size)),
        )
        snapshots = tuple(
            self._execute_mode(name, recs, bsize) for name, recs, bsize in modes
        )
        baseline = snapshots[0]
        max_score_drift = 0.0
        max_weight_drift = 0.0
        ranking_identical = True

        for snap in snapshots[1:]:
            if snap.top_ranking != baseline.top_ranking or snap.active_count != baseline.active_count:
                ranking_identical = False
            score_diff = abs(snap.global_mean_score - baseline.global_mean_score)
            if score_diff > max_score_drift:
                max_score_drift = score_diff
            for k, b_val in baseline.updated_weights.items():
                w_diff = abs(snap.updated_weights.get(k, 0.0) - b_val)
                if w_diff > max_weight_drift:
                    max_weight_drift = w_diff

        passed = (
            ranking_identical
            and max_score_drift <= self._tolerance
            and max_weight_drift <= self._tolerance
        )
        return FiveWayParityReport(
            edition_tag=self._edition.edition_tag,
            passed=passed,
            max_score_drift=max_score_drift,
            max_weight_drift=max_weight_drift,
            ranking_identical=ranking_identical,
            tolerance=self._tolerance,
            snapshots=snapshots,
        )

    def run_extreme_scale_check(self) -> dict[str, Any]:
        """Verify numerical stability under 1e9+delta offsets and 1e120/1e-120 feature scales."""
        offset_records = [
            {
                "log_code": f"OFF-{idx}",
                "yard_code": "YD-OFFSET",
                "species": "cunninghamia_fir",
                "logged_epoch": self._edition.cutoff_epoch - 100 - idx,
                "moisture_pct": 1e9 + float(idx + 1),
                "grain_mpa": 1e120 * float(idx + 1),
                "shrink_ratio": 1e-120 * float(idx + 1),
                "ring_density": 7.5,  # zero-variance constant dimension
                "diameter_cm": 50.0 + idx,
                "rot_index": 0.05,
                "target_fit": 0.8 + 0.02 * idx,
                "is_empty_slot": False,
            }
            for idx in range(5)
        ]
        parity = self.run_five_way_parity(offset_records, micro_size=2, seed=42)
        intake = BeamCatalogIntake.from_edition(self._edition)
        norm = GrainNormalizer.from_edition(self._edition)
        batch = intake.ingest_records(offset_records, batch_id="extreme")
        stats = norm.fit_anchor_table([batch])
        env = norm.normalize_batch(batch, stats)
        all_finite = all(
            all(math.isfinite(val) for val in vec.z_values.values())
            for vec in env.vectors
            if vec.is_active
        )
        const_guarded = stats["ring_density"].is_constant and all(
            vec.z_values["ring_density"] == 0.0 for vec in env.vectors if vec.is_active
        )
        return {
            "edition_tag": self._edition.edition_tag,
            "parity_passed": parity.passed,
            "max_score_drift": parity.max_score_drift,
            "all_finite": all_finite,
            "zero_variance_guarded": const_guarded,
            "moisture_variance": float(stats["moisture_pct"].variance_exact),
        }

    def run_benchmark(self, total_items: int = 400, batch_count: int = 8) -> BenchmarkMetric:
        """Measure O(N) throughput, P95 micro-batch latency, and tracemalloc peak memory."""
        safe_batches = max(1, batch_count)
        safe_items = max(safe_batches, total_items)
        synthetic = [
            {
                "log_code": f"BM-{i:05d}",
                "yard_code": f"YD-{i % 4}",
                "species": "cunninghamia_fir" if i % 2 == 0 else "cupressus_cypress",
                "logged_epoch": self._edition.cutoff_epoch - (i % 500) - 1,
                "moisture_pct": 10.5 + (i % 7) * 0.4,
                "grain_mpa": 42.0 + (i % 11) * 0.9,
                "shrink_ratio": 1.42 + (i % 5) * 0.06,
                "ring_density": 5.2 + (i % 9) * 0.35,
                "diameter_cm": 42.0 + (i % 35),
                "rot_index": 0.04 + (i % 5) * 0.02,
                "target_fit": 0.72 + (i % 6) * 0.04,
                "is_empty_slot": False,
            }
            for i in range(safe_items)
        ]
        chunk_size = max(1, (safe_items + safe_batches - 1) // safe_batches)
        intake = BeamCatalogIntake.from_edition(self._edition)
        norm = GrainNormalizer.from_edition(self._edition)
        folder = YardRationalFolder(self._edition.edition_tag, self._weights)
        accum = MortiseFitAccumulator.from_edition(self._edition)

        tracemalloc.start()
        t_start = time.perf_counter()
        slices = intake.partition_micro_batches(synthetic, micro_size=chunk_size, prefix="bench")
        anchors = norm.fit_anchor_table(slices)
        batch_latencies: list[float] = []
        for slc in slices:
            b0 = time.perf_counter()
            env = norm.normalize_batch(slc, anchors)
            folder.fold_envelope(env)
            accum.accumulate_envelope(env)
            batch_latencies.append((time.perf_counter() - b0) * 1000.0)
        accum.flush_step()
        total_ms = (time.perf_counter() - t_start) * 1000.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        sorted_lat = sorted(batch_latencies)
        p95_idx = min(len(sorted_lat) - 1, int(math.ceil(0.95 * len(sorted_lat))) - 1)
        items_per_sec = safe_items / max(total_ms / 1000.0, 1e-6)
        return BenchmarkMetric(
            edition_tag=self._edition.edition_tag,
            total_items=safe_items,
            batch_count=len(slices),
            elapsed_ms=round(total_ms, 3),
            items_per_sec=round(items_per_sec, 1),
            p95_batch_ms=round(sorted_lat[p95_idx], 3),
            peak_mem_kb=round(peak_bytes / 1024.0, 2),
        )

    def _execute_mode(
        self,
        mode_name: str,
        raw_records: list[dict[str, Any]],
        micro_size: int,
    ) -> ParityModeSnapshot:
        intake = BeamCatalogIntake.from_edition(self._edition)
        normalizer = GrainNormalizer.from_edition(self._edition)
        folder = YardRationalFolder(self._edition.edition_tag, self._weights)
        fence = RotFenceArbiter.from_edition(self._edition)
        accum = MortiseFitAccumulator.from_edition(self._edition)

        slices = intake.partition_micro_batches(raw_records, micro_size=micro_size, prefix=mode_name)
        anchor_table = normalizer.fit_anchor_table(slices)
        envelopes = [normalizer.normalize_batch(slc, anchor_table) for slc in slices]
        folded = folder.fold_envelopes(envelopes)
        fenced = fence.evaluate_selection(folded, accum.current_vector())
        accum.accumulate_envelopes(envelopes, yard_multipliers=fenced.yard_multipliers)
        step = accum.flush_step()

        return ParityModeSnapshot(
            mode_name=mode_name,
            active_count=folded.total_active,
            top_ranking=tuple(c.log_code for c in fenced.ranked_selection),
            global_mean_score=folded.global_mean_score,
            updated_weights=step.updated_weights,
        )
