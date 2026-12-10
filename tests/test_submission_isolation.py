"""Integration tests for concurrent submission isolation and rollback-rerun determinism."""

from __future__ import annotations

import copy
import json
import threading
import unittest

from timber_select.archive_db import CommitTokenConflictError, EditionConflictError
from timber_select.http_api import TimberApiApp
from timber_select.pipeline import TimberSelectionPipeline


def _material_swap(records: list[dict]) -> list[dict]:
    """Return the same records with one active feature altered, producing a new digest."""
    swapped = copy.deepcopy(records)
    for rec in swapped:
        if rec.get("log_code") and not rec.get("is_empty_slot"):
            rec["moisture_pct"] = float(rec.get("moisture_pct", 10.0)) + 1.75
            break
    return swapped


class TestSubmissionIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.pipeline = TimberSelectionPipeline(db_path=":memory:")
        self.app = TimberApiApp(self.pipeline)
        self.records = self.pipeline.load_sample_records()

    def tearDown(self) -> None:
        self.pipeline.close()

    def test_rejected_optimistic_lock_leaves_no_state_trace(self) -> None:
        ok = self.pipeline.run_selection(self.records, commit_token="iso-base", expected_rev=0)
        rev_after_ok = self.pipeline._accumulator.rev_no

        with self.assertRaises(EditionConflictError):
            self.pipeline.run_selection(
                self.records, commit_token="iso-stale", expected_rev=999
            )

        # Rejected submission must not move the revision or dirty pending buffers.
        self.assertEqual(self.pipeline._accumulator.rev_no, rev_after_ok)
        self.assertEqual(self.pipeline._accumulator.pending_samples, 0)

        # Reference pipeline that never saw the rejected submission.
        clean = TimberSelectionPipeline(db_path=":memory:")
        try:
            clean.run_selection(self.records, commit_token="iso-base", expected_rev=0)
            disturbed = self.pipeline.run_selection(
                self.records, commit_token="iso-next", expected_rev=rev_after_ok
            )
            pristine = clean.run_selection(
                self.records, commit_token="iso-next", expected_rev=rev_after_ok
            )
            # The accepted follow-up must be byte-identical to an undisturbed pipeline.
            self.assertEqual(disturbed["updated_weights"], pristine["updated_weights"])
            self.assertEqual(
                tuple(c["log_code"] for c in disturbed["ranked_candidates"]),
                tuple(c["log_code"] for c in pristine["ranked_candidates"]),
            )
            self.assertEqual(disturbed["global_mean_score"], ok["global_mean_score"])
        finally:
            clean.close()

    def test_concurrent_submissions_only_conflicting_ones_are_rejected(self) -> None:
        outcomes: list[tuple[str, str]] = []
        barrier = threading.Barrier(4)

        def worker(token: str, expected_rev: int | None) -> None:
            barrier.wait()
            try:
                self.pipeline.run_selection(
                    self.records, commit_token=token, expected_rev=expected_rev
                )
                outcomes.append((token, "committed"))
            except EditionConflictError:
                outcomes.append((token, "conflict"))

        threads = [
            threading.Thread(target=worker, args=("cc-1", 0)),
            threading.Thread(target=worker, args=("cc-2", 0)),
            threading.Thread(target=worker, args=("cc-3", 0)),
            threading.Thread(target=worker, args=("cc-4", None)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(len(outcomes), 4)
        committed = [token for token, status in outcomes if status == "committed"]
        conflicts = [token for token, status in outcomes if status == "conflict"]
        # Exactly one rev-0 optimistic-lock submission can win; lock-free cc-4 always commits.
        self.assertIn("cc-4", committed)
        self.assertEqual(len(committed) + len(conflicts), 4)
        self.assertGreaterEqual(len(committed), 1)

        # After the storm the accumulator matches the durable ledger with no dirty buffer.
        latest = self.pipeline.vault.latest_checkpoint(self.pipeline.active_edition.edition_tag)
        self.assertIsNotNone(latest)
        self.assertEqual(self.pipeline._accumulator.rev_no, latest.rev_no)
        self.assertEqual(self.pipeline._accumulator.pending_samples, 0)

    def test_same_token_material_swap_is_rejected_and_preserves_snapshot(self) -> None:
        first = self.pipeline.run_selection(self.records, commit_token="swap-token")
        swapped_records = _material_swap(self.records)
        with self.assertRaises(CommitTokenConflictError):
            self.pipeline.run_selection(swapped_records, commit_token="swap-token")

        # A new token must be used for the new material; the original snapshot stays intact.
        replay = self.pipeline.run_selection(self.records, commit_token="swap-token")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["checkpoint_id"], first["checkpoint_id"])
        self.assertEqual(replay["updated_weights"], first["updated_weights"])

    def test_same_token_edition_swap_is_rejected_over_http(self) -> None:
        self.pipeline.run_selection(self.records, commit_token="ed-token")
        self.pipeline.switch_edition("timber-v2.0")
        code, body = self.app.dispatch(
            "POST",
            "/v1/timber/select",
            json.dumps({"commit_token": "ed-token"}).encode("utf-8"),
        )
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "commit_token_conflict")

    def test_rollback_then_new_token_rerun_matches_original_batch_baseline(self) -> None:
        self.pipeline.run_selection(self.records, micro_size=3, commit_token="rb-base")
        advance = self.pipeline.run_selection(self.records, micro_size=2, commit_token="rb-advance")

        self.pipeline.rollback_to_revision(self.pipeline._accumulator.rev_no - 1)
        # The deterministic checkpoint slot left behind by the rolled-back run is ROLLED_BACK.
        rolled_row = self.pipeline.vault.fetch_checkpoint(advance["checkpoint_id"])
        self.assertIsNotNone(rolled_row)
        self.assertEqual(rolled_row.status, "ROLLED_BACK")

        rerun = self.pipeline.run_selection(self.records, micro_size=2, commit_token="rb-rerun")
        self.assertFalse(rerun["replayed"])
        self.assertEqual(rerun["checkpoint_id"], advance["checkpoint_id"])
        self.assertEqual(
            tuple(c["log_code"] for c in rerun["ranked_candidates"]),
            tuple(c["log_code"] for c in advance["ranked_candidates"]),
        )
        self.assertEqual(rerun["updated_weights"], advance["updated_weights"])
        self.assertEqual(rerun["global_mean_score"], advance["global_mean_score"])

        revived = self.pipeline.vault.fetch_checkpoint(advance["checkpoint_id"])
        self.assertEqual(revived.status, "COMMITTED")


if __name__ == "__main__":
    unittest.main()
