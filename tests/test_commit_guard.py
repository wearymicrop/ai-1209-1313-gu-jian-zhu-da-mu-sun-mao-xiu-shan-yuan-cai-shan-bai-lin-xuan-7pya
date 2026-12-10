"""Tests for commit-token fingerprint binding and rollback-then-rerun checkpoint revival."""

from __future__ import annotations

import unittest

from timber_select.archive_db import (
    ArchiveVault,
    CheckpointEntry,
    CommitTokenConflictError,
    EditionConflictError,
)


def _ckpt(checkpoint_id: str, rev_no: int, digest_weight: float = 0.4) -> CheckpointEntry:
    return CheckpointEntry(
        checkpoint_id=checkpoint_id,
        edition_tag="ed-v1",
        rev_no=rev_no,
        active_log_count=6,
        weights_map={
            "moisture_pct": -0.24,
            "grain_mpa": digest_weight,
            "shrink_ratio": -0.17,
            "ring_density": 0.36,
        },
        numerator_map={"moisture_pct": "1/4"},
    )


class TestCommitTokenFingerprintGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = ArchiveVault(":memory:")
        self.vault.register_edition(
            edition_tag="ed-v1",
            cutoff_epoch=1765200000,
            weights={"grain_mpa": 0.4},
            policy_payload={},
        )

    def tearDown(self) -> None:
        self.vault.close()

    def test_same_token_same_digest_replays_existing_receipt(self) -> None:
        first = self.vault.commit_checkpoint("tok-stable", _ckpt("ckpt-a", 1), "digest-X")
        second = self.vault.commit_checkpoint("tok-stable", _ckpt("ckpt-a", 1), "digest-X")
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(first.checkpoint_id, second.checkpoint_id)

    def test_same_token_different_digest_is_rejected(self) -> None:
        self.vault.commit_checkpoint("tok-swap", _ckpt("ckpt-a", 1), "digest-A")
        with self.assertRaises(CommitTokenConflictError):
            # Material swap reusing the same token must never silently return the old snapshot.
            self.vault.commit_checkpoint("tok-swap", _ckpt("ckpt-b", 2, 0.5), "digest-B")

    def test_same_token_different_edition_is_rejected(self) -> None:
        self.vault.register_edition(
            edition_tag="ed-v2",
            cutoff_epoch=1765200000,
            weights={"grain_mpa": 0.3},
            policy_payload={},
        )
        self.vault.commit_checkpoint("tok-ed", _ckpt("ckpt-a", 1), "digest-A")
        swapped = CheckpointEntry("ckpt-v2", "ed-v2", 1, 6, {"grain_mpa": 0.3}, {"grain_mpa": "0/1"})
        with self.assertRaises(CommitTokenConflictError):
            self.vault.commit_checkpoint("tok-ed", swapped, "digest-A")

    def test_rollback_then_rerun_with_new_token_revives_checkpoint_slot(self) -> None:
        self.vault.commit_checkpoint("tok-r1", _ckpt("ckpt-r1", 1), "digest-1")
        self.vault.commit_checkpoint("tok-r2", _ckpt("ckpt-r2", 2, 0.5), "digest-2")
        self.vault.rollback_to_revision("ed-v1", target_rev=1)

        rolled_back_row = self.vault.fetch_checkpoint("ckpt-r2")
        assert rolled_back_row is not None
        self.assertEqual(rolled_back_row.status, "ROLLED_BACK")

        # Before the fix this raised sqlite3.IntegrityError on the deterministic primary key.
        revived_receipt = self.vault.commit_checkpoint(
            "tok-r2-rerun", _ckpt("ckpt-r2", 2, 0.5), "digest-2"
        )
        self.assertFalse(revived_receipt.replayed)
        self.assertEqual(revived_receipt.checkpoint_id, "ckpt-r2")
        latest = self.vault.latest_checkpoint("ed-v1")
        assert latest is not None
        self.assertEqual(latest.checkpoint_id, "ckpt-r2")
        self.assertEqual(latest.status, "COMMITTED")
        self.assertEqual(latest.rev_no, 2)

    def test_live_checkpoint_id_collision_under_new_token_is_rejected(self) -> None:
        self.vault.commit_checkpoint("tok-owner", _ckpt("ckpt-live", 1), "digest-1")
        with self.assertRaises(CommitTokenConflictError):
            self.vault.commit_checkpoint("tok-stranger", _ckpt("ckpt-live", 1), "digest-1")

    def test_optimistic_lock_still_blocks_stale_revision(self) -> None:
        self.vault.commit_checkpoint("tok-1", _ckpt("ckpt-1", 1), "d1")
        with self.assertRaises(EditionConflictError):
            self.vault.commit_checkpoint("tok-2", _ckpt("ckpt-2", 2), "d2", expected_latest_rev=0)


if __name__ == "__main__":
    unittest.main()
