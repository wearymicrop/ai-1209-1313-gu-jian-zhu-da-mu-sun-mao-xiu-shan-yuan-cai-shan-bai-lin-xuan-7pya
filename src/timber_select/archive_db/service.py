"""SQLite WAL storage engine for versioned timber rules, checkpoints, and retractions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .contracts import (
    AuditEventRow,
    CheckpointEntry,
    CommitReceipt,
    CommitTokenConflictError,
    EditionConflictError,
    QuarantinedLot,
    RetractionNote,
    RuleEdition,
)

SCHEMA_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS timber_rule_editions ("
    "edition_tag TEXT PRIMARY KEY, rev_no INTEGER NOT NULL, cutoff_epoch INTEGER NOT NULL, "
    "weights_json TEXT NOT NULL, policy_json TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1)",
    "CREATE TABLE IF NOT EXISTS timber_checkpoints ("
    "checkpoint_id TEXT PRIMARY KEY, edition_tag TEXT NOT NULL, rev_no INTEGER NOT NULL, "
    "active_log_count INTEGER NOT NULL, weights_json TEXT NOT NULL, numerator_json TEXT NOT NULL, "
    "status TEXT NOT NULL DEFAULT 'COMMITTED', "
    "FOREIGN KEY (edition_tag) REFERENCES timber_rule_editions(edition_tag))",
    "CREATE TABLE IF NOT EXISTS timber_commit_receipts ("
    "commit_token TEXT PRIMARY KEY, checkpoint_id TEXT NOT NULL, "
    "edition_tag TEXT NOT NULL, batch_digest TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS timber_quarantine_lots ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, yard_code TEXT NOT NULL, edition_tag TEXT NOT NULL, "
    "reason_code TEXT NOT NULL, mean_rot_index REAL NOT NULL, log_count INTEGER NOT NULL, "
    "preserved_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS timber_retractions ("
    "retraction_id TEXT PRIMARY KEY, edition_tag TEXT NOT NULL, yard_code TEXT NOT NULL, "
    "superseded_checkpoint_id TEXT NOT NULL, reason TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS timber_audit_trail ("
    "event_id INTEGER PRIMARY KEY AUTOINCREMENT, edition_tag TEXT NOT NULL, "
    "category TEXT NOT NULL, subject_key TEXT NOT NULL, detail_json TEXT NOT NULL)",
)


class ArchiveVault:
    """Manages SQLite WAL persistence with optimistic locks and idempotent receipts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_target = str(db_path)
        if self._db_target != ":memory:":
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_target, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_wal()
        self._init_schema()

    def _configure_wal(self) -> None:
        if self._db_target != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")

    def _init_schema(self) -> None:
        with self._conn:
            for ddl in SCHEMA_STATEMENTS:
                self._conn.execute(ddl)

    def close(self) -> None:
        self._conn.close()

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else "unknown"

    def register_edition(
        self,
        edition_tag: str,
        cutoff_epoch: int,
        weights: dict[str, float],
        policy_payload: dict[str, Any],
        expected_rev: int | None = None,
        activate: bool = True,
    ) -> RuleEdition:
        """Create or update a timber rule edition with optimistic revision checking."""
        cur = self._conn.execute(
            "SELECT rev_no FROM timber_rule_editions WHERE edition_tag = ?",
            (edition_tag,),
        ).fetchone()
        current_rev = int(cur["rev_no"]) if cur else 0
        if expected_rev is not None and current_rev != expected_rev:
            raise EditionConflictError(
                f"Edition {edition_tag} revision mismatch: expected={expected_rev}, actual={current_rev}"
            )
        next_rev = current_rev + 1
        weights_str = json.dumps(weights, sort_keys=True)
        policy_str = json.dumps(policy_payload, sort_keys=True, ensure_ascii=False)
        with self._conn:
            if activate:
                self._conn.execute("UPDATE timber_rule_editions SET is_active = 0")
            self._conn.execute(
                "INSERT INTO timber_rule_editions (edition_tag, rev_no, cutoff_epoch, weights_json, policy_json, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(edition_tag) DO UPDATE SET "
                "rev_no = excluded.rev_no, cutoff_epoch = excluded.cutoff_epoch, "
                "weights_json = excluded.weights_json, policy_json = excluded.policy_json, is_active = excluded.is_active",
                (edition_tag, next_rev, cutoff_epoch, weights_str, policy_str, 1 if activate else 0),
            )
            self._append_audit(edition_tag, "EDITION_WRITE", edition_tag, {"rev_no": next_rev, "active": activate})
        return RuleEdition(edition_tag, next_rev, cutoff_epoch, weights_str, policy_str, activate)

    def fetch_edition(self, edition_tag: str | None = None) -> RuleEdition | None:
        query = (
            ("SELECT * FROM timber_rule_editions WHERE edition_tag = ?", (edition_tag,))
            if edition_tag
            else ("SELECT * FROM timber_rule_editions WHERE is_active = 1 LIMIT 1", ())
        )
        row = self._conn.execute(*query).fetchone()
        if not row:
            return None
        return RuleEdition(
            row["edition_tag"], int(row["rev_no"]), int(row["cutoff_epoch"]),
            row["weights_json"], row["policy_json"], bool(row["is_active"]),
        )

    def fetch_checkpoint(self, checkpoint_id: str) -> CheckpointEntry | None:
        """Return a checkpoint row in any lifecycle state (COMMITTED/RETRACTED/ROLLED_BACK)."""
        row = self._conn.execute(
            "SELECT * FROM timber_checkpoints WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        return self._row_to_checkpoint(row) if row else None

    def fetch_receipt(self, commit_token: str) -> CommitReceipt | None:
        """Look up an idempotency receipt without creating one."""
        row = self._conn.execute(
            "SELECT * FROM timber_commit_receipts WHERE commit_token = ?", (commit_token,)
        ).fetchone()
        if not row:
            return None
        return CommitReceipt(
            row["commit_token"], row["checkpoint_id"],
            row["edition_tag"], row["batch_digest"], replayed=True,
        )

    def commit_checkpoint(
        self,
        commit_token: str,
        checkpoint: CheckpointEntry,
        batch_digest: str,
        expected_latest_rev: int | None = None,
    ) -> CommitReceipt:
        """Persist a checkpoint idempotently with optional optimistic lock on edition rev.

        Idempotency semantics:
        * The same ``commit_token`` with the same edition and batch digest replays the
          original receipt without touching any committed state.
        * The same ``commit_token`` with a different digest (material swap) or a different
          edition tag (rule-version swap) raises :class:`CommitTokenConflictError`.
        * A deterministic checkpoint id left behind by a ROLLED_BACK revision is revived when
          the same batch is re-submitted under a new token, so rollback-and-rerun works.
        """
        existing = self._conn.execute(
            "SELECT * FROM timber_commit_receipts WHERE commit_token = ?", (commit_token,)
        ).fetchone()
        if existing:
            if (
                existing["edition_tag"] != checkpoint.edition_tag
                or existing["batch_digest"] != batch_digest
            ):
                raise CommitTokenConflictError(
                    f"Commit token '{commit_token}' is already bound to edition "
                    f"'{existing['edition_tag']}' digest '{existing['batch_digest'][:16]}'; "
                    f"refusing reuse for edition '{checkpoint.edition_tag}' "
                    f"digest '{batch_digest[:16]}' (material/edition swap under same token)"
                )
            return CommitReceipt(
                existing["commit_token"], existing["checkpoint_id"],
                existing["edition_tag"], existing["batch_digest"], replayed=True,
            )

        latest_row = self._conn.execute(
            "SELECT MAX(rev_no) AS max_rev FROM timber_checkpoints WHERE edition_tag = ? AND status = 'COMMITTED'",
            (checkpoint.edition_tag,),
        ).fetchone()
        latest_rev = int(latest_row["max_rev"]) if latest_row and latest_row["max_rev"] is not None else 0
        if expected_latest_rev is not None and latest_rev != expected_latest_rev:
            raise EditionConflictError(
                f"Checkpoint optimistic lock failed for {checkpoint.edition_tag}: "
                f"expected={expected_latest_rev}, latest={latest_rev}"
            )

        prior_row = self._conn.execute(
            "SELECT * FROM timber_checkpoints WHERE checkpoint_id = ?",
            (checkpoint.checkpoint_id,),
        ).fetchone()
        if prior_row and prior_row["status"] == "COMMITTED":
            # Live checkpoint id collision under a brand-new token: deterministic identity
            # is already owned by another submission, so never silently overwrite it.
            raise CommitTokenConflictError(
                f"Checkpoint id '{checkpoint.checkpoint_id}' already committed under another token"
            )

        with self._conn:
            if prior_row is not None:
                # Revive the deterministic slot left by a ROLLED_BACK/RETRACTED revision so a
                # rollback-then-rerun with a fresh token commits cleanly instead of hitting the
                # primary key.
                self._conn.execute(
                    "UPDATE timber_checkpoints SET edition_tag = ?, rev_no = ?, active_log_count = ?, "
                    "weights_json = ?, numerator_json = ?, status = 'COMMITTED' WHERE checkpoint_id = ?",
                    (
                        checkpoint.edition_tag, checkpoint.rev_no, checkpoint.active_log_count,
                        json.dumps(checkpoint.weights_map, sort_keys=True),
                        json.dumps(checkpoint.numerator_map, sort_keys=True),
                        checkpoint.checkpoint_id,
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT INTO timber_checkpoints "
                    "(checkpoint_id, edition_tag, rev_no, active_log_count, weights_json, numerator_json, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        checkpoint.checkpoint_id, checkpoint.edition_tag, checkpoint.rev_no,
                        checkpoint.active_log_count, json.dumps(checkpoint.weights_map, sort_keys=True),
                        json.dumps(checkpoint.numerator_map, sort_keys=True), checkpoint.status,
                    ),
                )
            self._conn.execute(
                "INSERT INTO timber_commit_receipts (commit_token, checkpoint_id, edition_tag, batch_digest) "
                "VALUES (?, ?, ?, ?)",
                (commit_token, checkpoint.checkpoint_id, checkpoint.edition_tag, batch_digest),
            )
            self._append_audit(
                checkpoint.edition_tag, "CHECKPOINT_COMMIT", checkpoint.checkpoint_id,
                {
                    "commit_token": commit_token,
                    "rev_no": checkpoint.rev_no,
                    "logs": checkpoint.active_log_count,
                    "revived": prior_row is not None,
                },
            )
        return CommitReceipt(commit_token, checkpoint.checkpoint_id, checkpoint.edition_tag, batch_digest, False)

    def latest_checkpoint(self, edition_tag: str) -> CheckpointEntry | None:
        row = self._conn.execute(
            "SELECT * FROM timber_checkpoints WHERE edition_tag = ? AND status = 'COMMITTED' "
            "ORDER BY rev_no DESC, checkpoint_id DESC LIMIT 1",
            (edition_tag,),
        ).fetchone()
        return self._row_to_checkpoint(row) if row else None

    def rollback_to_revision(self, edition_tag: str, target_rev: int) -> CheckpointEntry | None:
        """Mark checkpoints newer than target_rev as ROLLED_BACK and return active target."""
        with self._conn:
            self._conn.execute(
                "UPDATE timber_checkpoints SET status = 'ROLLED_BACK' "
                "WHERE edition_tag = ? AND rev_no > ? AND status = 'COMMITTED'",
                (edition_tag, target_rev),
            )
            self._append_audit(edition_tag, "CHECKPOINT_ROLLBACK", f"rev:{target_rev}", {"target_rev": target_rev})
        return self.latest_checkpoint(edition_tag)

    def record_retraction(self, note: RetractionNote) -> RetractionNote:
        """Record a late yard retraction and supersede the affected checkpoint."""
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO timber_retractions "
                "(retraction_id, edition_tag, yard_code, superseded_checkpoint_id, reason) VALUES (?, ?, ?, ?, ?)",
                (note.retraction_id, note.edition_tag, note.yard_code, note.superseded_checkpoint_id, note.reason),
            )
            self._conn.execute(
                "UPDATE timber_checkpoints SET status = 'RETRACTED' WHERE checkpoint_id = ? AND edition_tag = ?",
                (note.superseded_checkpoint_id, note.edition_tag),
            )
            self._append_audit(
                note.edition_tag, "YARD_RETRACTION", note.yard_code,
                {"retraction_id": note.retraction_id, "superseded": note.superseded_checkpoint_id},
            )
        return note

    def log_quarantine(self, lot: QuarantinedLot) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO timber_quarantine_lots "
                "(yard_code, edition_tag, reason_code, mean_rot_index, log_count, preserved_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (lot.yard_code, lot.edition_tag, lot.reason_code, lot.mean_rot_index, lot.log_count, json.dumps(list(lot.preserved_codes))),
            )
            self._append_audit(
                lot.edition_tag, "YARD_QUARANTINE", lot.yard_code,
                {"reason_code": lot.reason_code, "preserved": list(lot.preserved_codes)},
            )

    def list_quarantines(self, edition_tag: str | None = None) -> list[QuarantinedLot]:
        query = (
            ("SELECT * FROM timber_quarantine_lots WHERE edition_tag = ? ORDER BY id ASC", (edition_tag,))
            if edition_tag
            else ("SELECT * FROM timber_quarantine_lots ORDER BY id ASC", ())
        )
        return [
            QuarantinedLot(
                r["yard_code"], r["edition_tag"], r["reason_code"],
                float(r["mean_rot_index"]), int(r["log_count"]), tuple(json.loads(r["preserved_json"])),
            )
            for r in self._conn.execute(*query).fetchall()
        ]

    def list_audit_events(self, edition_tag: str | None = None) -> list[AuditEventRow]:
        query = (
            ("SELECT * FROM timber_audit_trail WHERE edition_tag = ? ORDER BY event_id ASC", (edition_tag,))
            if edition_tag
            else ("SELECT * FROM timber_audit_trail ORDER BY event_id ASC", ())
        )
        return [
            AuditEventRow(int(r["event_id"]), r["edition_tag"], r["category"], r["subject_key"], r["detail_json"])
            for r in self._conn.execute(*query).fetchall()
        ]

    def _append_audit(self, edition_tag: str, category: str, subject_key: str, payload: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO timber_audit_trail (edition_tag, category, subject_key, detail_json) VALUES (?, ?, ?, ?)",
            (edition_tag, category, subject_key, json.dumps(payload, sort_keys=True, ensure_ascii=False)),
        )

    @staticmethod
    def _row_to_checkpoint(row: sqlite3.Row) -> CheckpointEntry:
        return CheckpointEntry(
            checkpoint_id=row["checkpoint_id"],
            edition_tag=row["edition_tag"],
            rev_no=int(row["rev_no"]),
            active_log_count=int(row["active_log_count"]),
            weights_map=json.loads(row["weights_json"]),
            numerator_map=json.loads(row["numerator_json"]),
            status=row["status"],
        )
