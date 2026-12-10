"""Unit tests for M6 archive_db SQLite WAL persistence, optimistic locks, and retractions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from timber_select.archive_db import (
    ArchiveVault,
    CheckpointEntry,
    EditionConflictError,
    QuarantinedLot,
    RetractionNote,
)


class TestArchiveVault(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = ArchiveVault(":memory:")
        self.edition = self.vault.register_edition(
            edition_tag="ed-v1",
            cutoff_epoch=1765200000,
            weights={"moisture_pct": -0.25, "grain_mpa": 0.42, "shrink_ratio": -0.18, "ring_density": 0.35},
            policy_payload={"step_rate": 0.08, "clip_norm": 1.5},
        )

    def tearDown(self) -> None:
        self.vault.close()

    def test_wal_journal_enabled_on_file_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "vault.sqlite3"
            disk_vault = ArchiveVault(db_file)
            try:
                self.assertEqual(disk_vault.journal_mode(), "wal")
            finally:
                disk_vault.close()

    def test_edition_optimistic_lock_rejects_stale_revision(self) -> None:
        self.assertEqual(self.edition.rev_no, 1)
        updated = self.vault.register_edition(
            edition_tag="ed-v1",
            cutoff_epoch=1765200100,
            weights={"moisture_pct": -0.3, "grain_mpa": 0.4, "shrink_ratio": -0.2, "ring_density": 0.3},
            policy_payload={"step_rate": 0.05},
            expected_rev=1,
        )
        self.assertEqual(updated.rev_no, 2)
        with self.assertRaises(EditionConflictError):
            self.vault.register_edition(
                edition_tag="ed-v1",
                cutoff_epoch=1765200200,
                weights={"moisture_pct": -0.1},
                policy_payload={},
                expected_rev=1,
            )

    def test_idempotent_checkpoint_commit_replay(self) -> None:
        ckpt = CheckpointEntry(
            checkpoint_id="ckpt-001",
            edition_tag="ed-v1",
            rev_no=1,
            active_log_count=10,
            weights_map={"moisture_pct": -0.24, "grain_mpa": 0.43, "shrink_ratio": -0.17, "ring_density": 0.36},
            numerator_map={"moisture_pct": "1/4"},
        )
        first = self.vault.commit_checkpoint("tok-dup-1", ckpt, "digest-abc", expected_latest_rev=0)
        second = self.vault.commit_checkpoint("tok-dup-1", ckpt, "digest-abc", expected_latest_rev=0)
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(first.checkpoint_id, second.checkpoint_id)

    def test_checkpoint_optimistic_lock_conflict(self) -> None:
        ckpt1 = CheckpointEntry("ckpt-1", "ed-v1", 1, 5, {"grain_mpa": 0.4}, {"grain_mpa": "0/1"})
        self.vault.commit_checkpoint("tok-1", ckpt1, "d1", expected_latest_rev=0)
        ckpt2 = CheckpointEntry("ckpt-2", "ed-v1", 2, 5, {"grain_mpa": 0.5}, {"grain_mpa": "0/1"})
        with self.assertRaises(EditionConflictError):
            self.vault.commit_checkpoint("tok-2", ckpt2, "d2", expected_latest_rev=0)

    def test_rollback_restores_prior_checkpoint_revision(self) -> None:
        c1 = CheckpointEntry("ckpt-r1", "ed-v1", 1, 8, {"grain_mpa": 0.41}, {"grain_mpa": "0/1"})
        c2 = CheckpointEntry("ckpt-r2", "ed-v1", 2, 12, {"grain_mpa": 0.52}, {"grain_mpa": "0/1"})
        self.vault.commit_checkpoint("t-r1", c1, "d1")
        self.vault.commit_checkpoint("t-r2", c2, "d2")
        restored = self.vault.rollback_to_revision("ed-v1", target_rev=1)
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.checkpoint_id, "ckpt-r1")
        self.assertEqual(restored.rev_no, 1)

    def test_late_yard_retraction_supersedes_checkpoint(self) -> None:
        c1 = CheckpointEntry("ckpt-ret-1", "ed-v1", 1, 6, {"grain_mpa": 0.44}, {"grain_mpa": "0/1"})
        self.vault.commit_checkpoint("t-ret", c1, "d-ret")
        self.vault.record_retraction(
            RetractionNote(
                retraction_id="ret-swamp",
                edition_tag="ed-v1",
                yard_code="YD-SWAMP",
                superseded_checkpoint_id="ckpt-ret-1",
                reason="late_heart_rot_inspection",
            )
        )
        self.assertIsNone(self.vault.latest_checkpoint("ed-v1"))
        events = [e.category for e in self.vault.list_audit_events("ed-v1")]
        self.assertIn("YARD_RETRACTION", events)

    def test_quarantine_logging_and_retrieval(self) -> None:
        lot = QuarantinedLot(
            yard_code="YD-SWAMP",
            edition_tag="ed-v1",
            reason_code="SEVERE_HEART_ROT",
            mean_rot_index=0.69,
            log_count=3,
            preserved_codes=("CYP-ROT-010",),
        )
        self.vault.log_quarantine(lot)
        lots = self.vault.list_quarantines("ed-v1")
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0].preserved_codes, ("CYP-ROT-010",))


if __name__ == "__main__":
    unittest.main()
