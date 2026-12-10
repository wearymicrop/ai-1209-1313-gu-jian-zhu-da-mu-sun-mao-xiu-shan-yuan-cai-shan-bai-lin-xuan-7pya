"""Tests for deterministic batch dispatch arbitration between old and new timber batches."""

from __future__ import annotations

import json
import unittest

from timber_select.batch_dispatch import (
    BATCH_STATUS_READY,
    BATCH_STATUS_WAITING_MATERIAL,
    BatchDispatchArbiter,
    BatchWorkItem,
    DISPATCH_POLICY_NAME,
)
from timber_select.http_api import TimberApiApp
from timber_select.pipeline import TimberSelectionPipeline


def _item(batch_id: str, status: str, deadline: int, submitted: int = 0) -> BatchWorkItem:
    return BatchWorkItem(
        batch_id=batch_id,
        status=status,
        entry_deadline_epoch=deadline,
        submitted_epoch=submitted,
    )


class TestBatchDispatchArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.arbiter = BatchDispatchArbiter()

    def test_ready_batch_precedes_material_waiting_batch_even_when_old_batch_earlier(self) -> None:
        # Old batch waiting on supplementary material; new batch about to miss its intake window.
        decision = self.arbiter.select_next(
            [
                _item("B-OLD", BATCH_STATUS_WAITING_MATERIAL, deadline=100, submitted=1),
                _item("B-NEW", BATCH_STATUS_READY, deadline=500, submitted=9),
            ]
        )
        self.assertEqual(decision.selected_batch_id, "B-NEW")
        self.assertEqual(decision.ready_count, 1)
        self.assertEqual(decision.waiting_count, 1)
        self.assertIn("READY_BATCHES_PRECEDE_MATERIAL_WAITERS", decision.reason_codes)
        self.assertIn("WAITING_MATERIAL_BATCH_DEMOTED", decision.reason_codes)
        self.assertEqual(decision.ranking, ("B-NEW", "B-OLD"))

    def test_earliest_deadline_wins_among_ready_batches(self) -> None:
        decision = self.arbiter.select_next(
            [
                _item("B-LATER", BATCH_STATUS_READY, deadline=800),
                _item("B-SOONER", BATCH_STATUS_READY, deadline=300),
                _item("B-MIDDLE", BATCH_STATUS_READY, deadline=500),
            ]
        )
        self.assertEqual(decision.selected_batch_id, "B-SOONER")
        self.assertIn("EARLIEST_ENTRY_DEADLINE_FIRST", decision.reason_codes)
        self.assertEqual(decision.ranking, ("B-SOONER", "B-MIDDLE", "B-LATER"))

    def test_deadline_tie_resolves_by_submission_then_batch_id(self) -> None:
        decision = self.arbiter.select_next(
            [
                _item("B-Z", BATCH_STATUS_READY, deadline=400, submitted=5),
                _item("B-A", BATCH_STATUS_READY, deadline=400, submitted=5),
                _item("B-EARLY", BATCH_STATUS_READY, deadline=400, submitted=2),
            ]
        )
        self.assertEqual(decision.selected_batch_id, "B-EARLY")
        self.assertEqual(decision.ranking, ("B-EARLY", "B-A", "B-Z"))

        id_only_tie = self.arbiter.select_next(
            [
                _item("B-Z", BATCH_STATUS_READY, deadline=400, submitted=5),
                _item("B-A", BATCH_STATUS_READY, deadline=400, submitted=5),
            ]
        )
        self.assertEqual(id_only_tie.selected_batch_id, "B-A")

    def test_all_waiting_returns_no_selection_with_basis(self) -> None:
        decision = self.arbiter.select_next(
            [
                _item("B-OLD", BATCH_STATUS_WAITING_MATERIAL, deadline=100),
                _item("B-NEW", BATCH_STATUS_WAITING_MATERIAL, deadline=200),
            ]
        )
        self.assertIsNone(decision.selected_batch_id)
        self.assertIn("ALL_BATCHES_WAITING_FOR_MATERIAL", decision.reason_codes)
        self.assertEqual(decision.ranking, ("B-OLD", "B-NEW"))

    def test_empty_queue(self) -> None:
        decision = self.arbiter.select_next([])
        self.assertIsNone(decision.selected_batch_id)
        self.assertEqual(decision.ready_count, 0)
        self.assertIn("QUEUE_EMPTY", decision.reason_codes)

    def test_invalid_status_and_duplicate_ids_rejected(self) -> None:
        with self.assertRaises(ValueError):
            BatchWorkItem(batch_id="B1", status="UNKNOWN", entry_deadline_epoch=1)
        with self.assertRaises(ValueError):
            self.arbiter.select_next(
                [
                    _item("DUP", BATCH_STATUS_READY, deadline=1),
                    _item("DUP", BATCH_STATUS_READY, deadline=2),
                ]
            )

    def test_policy_name_is_stable(self) -> None:
        decision = self.arbiter.select_next([_item("B1", BATCH_STATUS_READY, deadline=1)])
        self.assertEqual(decision.policy, DISPATCH_POLICY_NAME)


class TestDispatchPlanEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.pipeline = TimberSelectionPipeline(db_path=":memory:")
        self.app = TimberApiApp(self.pipeline)

    def tearDown(self) -> None:
        self.pipeline.close()

    def test_dispatch_plan_endpoint_returns_decision_and_basis(self) -> None:
        body = json.dumps(
            {
                "queue": [
                    {"batch_id": "OLD-LOT", "status": "WAITING_MATERIAL", "entry_deadline_epoch": 100},
                    {"batch_id": "NEW-LOT", "status": "READY", "entry_deadline_epoch": 900},
                ]
            }
        ).encode("utf-8")
        code, payload = self.app.dispatch("POST", "/v1/timber/dispatch-plan", body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["selected_batch_id"], "NEW-LOT")
        self.assertEqual(payload["policy"], DISPATCH_POLICY_NAME)
        self.assertTrue(payload["reason_codes"])
        self.assertEqual(payload["ranking"], ["NEW-LOT", "OLD-LOT"])

    def test_dispatch_plan_validates_payload(self) -> None:
        code, payload = self.app.dispatch(
            "POST", "/v1/timber/dispatch-plan", b'{"queue": "not-a-list"}'
        )
        self.assertEqual(code, 400)
        self.assertEqual(payload["error"], "validation_error")


if __name__ == "__main__":
    unittest.main()
