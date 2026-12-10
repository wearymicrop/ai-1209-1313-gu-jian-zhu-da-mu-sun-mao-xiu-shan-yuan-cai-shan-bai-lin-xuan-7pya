"""End-to-end orchestration pipeline connecting archive, catalog, norm, fold, accum, fence, and audit."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from timber_select.archive_db import (
    ArchiveVault,
    CommitReceipt,
    CommitTokenConflictError,
    EditionConflictError,
    RetractionNote,
    RuleEdition,
)
from timber_select.beam_catalog import BeamCatalogIntake
from timber_select.batch_dispatch import BatchDispatchArbiter, BatchWorkItem
from timber_select.fit_accum import MortiseFitAccumulator
from timber_select.grain_norm import GrainNormalizer
from timber_select.rot_fence import RotFenceArbiter
from timber_select.selection_audit import SelectionAuditor
from timber_select.yard_fold import YardRationalFolder


def default_data_dir() -> Path:
    """Resolve repository data/ directory relative to package location."""
    return Path(__file__).resolve().parents[2] / "data"


class TimberSelectionPipeline:
    """Coordinates versioned micro-batch timber selection with SQLite WAL persistence."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        policy_path: str | Path | None = None,
    ) -> None:
        self._vault = ArchiveVault(db_path)
        self._policy_path = Path(policy_path) if policy_path else default_data_dir() / "timber_policy.json"
        self._retracted_yards: dict[str, set[str]] = {}
        # Serializes mutating submissions against the ThreadingHTTPServer worker pool so
        # optimistic-lock checks and in-memory accumulator updates form one atomic section.
        self._state_lock = threading.RLock()
        self._active_edition: RuleEdition = self._bootstrap_editions()
        self._accumulator = MortiseFitAccumulator.from_edition(self._active_edition)

    def _bootstrap_editions(self) -> RuleEdition:
        policy_doc = json.loads(self._policy_path.read_text(encoding="utf-8"))
        active_name = policy_doc["active_edition"]
        editions = policy_doc["editions"]
        chosen: RuleEdition | None = None
        for tag, spec in sorted(editions.items()):
            existing = self._vault.fetch_edition(tag)
            if existing is None:
                ed = self._vault.register_edition(
                    edition_tag=tag,
                    cutoff_epoch=int(spec["cutoff_epoch"]),
                    weights=spec["feature_weights"],
                    policy_payload=spec,
                    activate=(tag == active_name),
                )
            else:
                ed = existing
            if tag == active_name:
                chosen = ed
        if chosen is None:
            raise RuntimeError(f"Active edition '{active_name}' not found in {self._policy_path}")
        return chosen

    @property
    def vault(self) -> ArchiveVault:
        return self._vault

    @property
    def active_edition(self) -> RuleEdition:
        return self._active_edition

    def close(self) -> None:
        self._vault.close()

    def load_sample_records(self, batch_path: str | Path | None = None) -> list[dict[str, Any]]:
        target = Path(batch_path) if batch_path else default_data_dir() / "timber_batches.json"
        payload = json.loads(target.read_text(encoding="utf-8"))
        return list(payload.get("records", []))

    def switch_edition(self, edition_tag: str) -> dict[str, Any]:
        """Activate another persisted edition and reset pending accumulator buffers."""
        with self._state_lock:
            target = self._vault.fetch_edition(edition_tag)
            if target is None:
                raise KeyError(f"Unknown edition: {edition_tag}")
            self._active_edition = target
            weights = json.loads(target.weights_json)
            policy = json.loads(target.policy_json)
            latest = self._vault.latest_checkpoint(edition_tag)
            self._accumulator.switch_edition(
                new_edition_tag=target.edition_tag,
                new_weights=latest.weights_map if latest else weights,
                step_rate=float(policy.get("step_rate", 0.08)),
                clip_norm=float(policy.get("clip_norm", 1.5)),
                rev_no=latest.rev_no if latest else 0,
            )
            return {
                "active_edition": target.edition_tag,
                "rev_no": self._accumulator.rev_no,
                "weights": self._accumulator.current_vector().as_float_map(),
            }

    def run_selection(
        self,
        raw_records: list[dict[str, Any]],
        micro_size: int = 3,
        commit_token: str | None = None,
        expected_rev: int | None = None,
    ) -> dict[str, Any]:
        """Run full M1->M5->M6->M7 timber selection and persist an idempotent checkpoint.

        A rejected submission (stale optimistic lock, or a reused token whose material /
        edition changed) never mutates shared state: the in-memory accumulator is restored
        to the last committed checkpoint before the exception propagates, so the next
        submission keeps ranking and weights aligned with the whole-batch baseline.
        """
        with self._state_lock:
            edition = self._active_edition
            excluded = self._retracted_yards.get(edition.edition_tag, set())
            intake = BeamCatalogIntake.from_edition(edition, excluded_yards=excluded)
            normalizer = GrainNormalizer.from_edition(edition)
            current_weights = self._accumulator.current_vector().as_float_map()
            folder = YardRationalFolder(edition.edition_tag, current_weights)
            fence = RotFenceArbiter.from_edition(edition)
            auditor = SelectionAuditor(edition)

            slices = intake.partition_micro_batches(raw_records, micro_size=micro_size, prefix="run")
            full_batch = intake.ingest_records(raw_records, batch_id="digest-view")
            digest = intake.batch_fingerprint(full_batch)
            token = commit_token or f"{edition.edition_tag}:{digest[:16]}"

            # Snapshot the last durable state so any rejection below can fully roll back.
            prev_ckpt = self._vault.latest_checkpoint(edition.edition_tag)
            replay_receipt = self._reject_token_reuse_if_conflicting(token, edition.edition_tag, digest)
            # Idempotent replays short-circuit the optimistic lock: the lock only guards new commits.
            if replay_receipt is None:
                self._reject_stale_revision_before_mutation(edition.edition_tag, expected_rev)

            anchor_table = normalizer.fit_anchor_table(slices)
            envelopes = [normalizer.normalize_batch(slc, anchor_table) for slc in slices]
            folded = folder.fold_envelopes(envelopes)
            fenced = fence.evaluate_selection(folded, self._accumulator.current_vector())

            try:
                self._accumulator.clear_pending()
                self._accumulator.accumulate_envelopes(envelopes, yard_multipliers=fenced.yard_multipliers)
                step = self._accumulator.flush_step()
                ckpt_id = f"ckpt-{edition.edition_tag}-r{step.next_rev_no}-{digest[:8]}"
                ckpt = self._accumulator.to_checkpoint(ckpt_id, active_log_count=folded.total_active)
                receipt = self._vault.commit_checkpoint(
                    commit_token=token,
                    checkpoint=ckpt,
                    batch_digest=digest,
                    expected_latest_rev=expected_rev,
                )
            except (EditionConflictError, CommitTokenConflictError):
                # Rejected submission: undo every in-memory effect so later batches are
                # computed from exactly the last committed snapshot.
                if prev_ckpt is not None:
                    self._accumulator.restore_checkpoint(prev_ckpt)
                else:
                    self._reset_accumulator_to_edition_base(edition)
                raise

            if receipt.replayed and prev_ckpt is not None:
                # Restore persisted checkpoint so duplicate replay never double-updates weights
                self._accumulator.restore_checkpoint(prev_ckpt)
                final_weights = prev_ckpt.weights_map
            else:
                for lot in fenced.quarantine_lots:
                    self._vault.log_quarantine(lot)
                final_weights = step.updated_weights

            recon = auditor.reconcile_fencing(folded, fenced)
            return {
                "edition_tag": edition.edition_tag,
                "commit_token": receipt.commit_token,
                "checkpoint_id": receipt.checkpoint_id,
                "replayed": receipt.replayed,
                "active_logs": folded.total_active,
                "masked_logs": folded.total_masked,
                "global_mean_score": round(folded.global_mean_score, 8),
                "rare_preserved_count": fenced.rare_preserved_count,
                "updated_weights": {k: round(v, 8) for k, v in final_weights.items()},
                "reconciliation": asdict(recon),
                "ranked_candidates": [
                    {
                        "rank": c.rank_index,
                        "log_code": c.log_code,
                        "yard_code": c.yard_code,
                        "adjusted_score": round(c.adjusted_score, 8),
                        "disposition": c.disposition,
                        "diameter_cm": c.diameter_cm,
                    }
                    for c in fenced.ranked_selection
                ],
                "yard_verdicts": {
                    yk: {
                        "status": v.status,
                        "multiplier": v.multiplier,
                        "mean_rot_index": round(v.mean_rot_index, 4),
                        "reason_code": v.reason_code,
                    }
                    for yk, v in fenced.verdicts.items()
                },
            }

    def _reject_token_reuse_if_conflicting(self, token: str, edition_tag: str, digest: str) -> CommitReceipt | None:
        """Validate a reused commit token before any mutation; return receipt for clean replays."""
        row = self._vault.fetch_receipt(token)
        if row is None:
            return None
        if row.edition_tag != edition_tag or row.batch_digest != digest:
            raise CommitTokenConflictError(
                f"Commit token '{token}' already bound to edition '{row.edition_tag}' "
                f"digest '{row.batch_digest[:16]}'; same-token material/edition swap is rejected"
            )
        return row

    def _reject_stale_revision_before_mutation(
        self,
        edition_tag: str,
        expected_rev: int | None,
    ) -> None:
        """Fail the optimistic-lock check up front so rejected submissions stay side-effect free."""
        if expected_rev is None:
            return
        latest = self._vault.latest_checkpoint(edition_tag)
        latest_rev = latest.rev_no if latest is not None else 0
        if latest_rev != expected_rev:
            raise EditionConflictError(
                f"Checkpoint optimistic lock failed for {edition_tag}: "
                f"expected={expected_rev}, latest={latest_rev}"
            )

    def _reset_accumulator_to_edition_base(self, edition: RuleEdition) -> None:
        base_weights = json.loads(edition.weights_json)
        policy = json.loads(edition.policy_json)
        self._accumulator.switch_edition(
            new_edition_tag=edition.edition_tag,
            new_weights=base_weights,
            step_rate=float(policy.get("step_rate", 0.08)),
            clip_norm=float(policy.get("clip_norm", 1.5)),
            rev_no=0,
        )

    def rollback_to_revision(self, target_rev: int) -> dict[str, Any]:
        """Roll persisted checkpoints back to ``target_rev`` and restore accumulator atomically.

        Entry point reused by rollback-then-rerun workflows: after this call the in-memory
        accumulator exactly matches the durable target checkpoint, so a rerun under a new
        commit token deterministically reproduces the whole-batch ranking and weights.
        """
        with self._state_lock:
            edition = self._active_edition
            rolled = self._vault.rollback_to_revision(edition.edition_tag, target_rev=target_rev)
            if rolled is not None:
                self._accumulator.restore_checkpoint(rolled)
            else:
                self._reset_accumulator_to_edition_base(edition)
            return {
                "edition_tag": edition.edition_tag,
                "target_rev": target_rev,
                "restored_checkpoint_id": rolled.checkpoint_id if rolled else None,
                "restored_rev_no": self._accumulator.rev_no,
                "pending_samples": self._accumulator.pending_samples,
                "weights": self._accumulator.current_vector().as_float_map(),
            }

    def retract_yard(self, yard_code: str, reason: str, raw_records: list[dict[str, Any]]) -> dict[str, Any]:
        """Record a late yard retraction, supersede prior checkpoint, and recompute cleanly."""
        with self._state_lock:
            edition = self._active_edition
            latest = self._vault.latest_checkpoint(edition.edition_tag)
            superseded_id = latest.checkpoint_id if latest else "none"
            retraction_id = f"ret-{edition.edition_tag}-{yard_code}"
            self._vault.record_retraction(
                RetractionNote(
                    retraction_id=retraction_id,
                    edition_tag=edition.edition_tag,
                    yard_code=yard_code,
                    superseded_checkpoint_id=superseded_id,
                    reason=reason,
                )
            )
            self._retracted_yards.setdefault(edition.edition_tag, set()).add(yard_code)
            # Reset accumulator back to clean edition weights before recomputing without retracted yard
            base_weights = json.loads(edition.weights_json)
            self._accumulator.switch_edition(edition.edition_tag, base_weights, rev_no=0)
            recomputed = self.run_selection(
                raw_records,
                micro_size=3,
                commit_token=f"recompute-{retraction_id}",
            )
            return {
                "retraction_id": retraction_id,
                "retracted_yard": yard_code,
                "superseded_checkpoint_id": superseded_id,
                "recomputed": recomputed,
            }

    def run_fault_replay(self, raw_records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Run 5-way parity, extreme scale/offset test, optimistic-lock conflict & rollback replay."""
        records = raw_records if raw_records is not None else self.load_sample_records()
        auditor = SelectionAuditor(self._active_edition)
        parity = auditor.run_five_way_parity(records, micro_size=3)
        extreme = auditor.run_extreme_scale_check()

        # Verify rollback cleans dirty pending state and restores exact checkpoint revision
        base_run = self.run_selection(records, micro_size=3, commit_token="fault-base-1")
        ckpt_rev = self._accumulator.rev_no
        lock_blocked = False
        try:
            self.run_selection(records, micro_size=3, commit_token="fault-stale-lock", expected_rev=999)
        except EditionConflictError:
            lock_blocked = True

        # The rejected optimistic-lock submission must leave no trace on subsequent state
        rejected_isolation_clean = (
            self._accumulator.rev_no == ckpt_rev
            and self._accumulator.pending_samples == 0
        )

        # Dirty pending state + rollback check. Capture the advance-run signature: it is the
        # whole-batch baseline that the post-rollback rerun must reproduce exactly.
        advance_run = self.run_selection(records, micro_size=2, commit_token="fault-advance-2")
        advance_ranking = tuple(c["log_code"] for c in advance_run["ranked_candidates"])
        advance_weights = dict(advance_run["updated_weights"])
        advance_mean = advance_run["global_mean_score"]
        rollback_info = self.rollback_to_revision(target_rev=ckpt_rev)
        rolled = self._vault.latest_checkpoint(self._active_edition.edition_tag)
        rollback_clean = (
            rolled is not None
            and rolled.rev_no == ckpt_rev
            and self._accumulator.pending_samples == 0
            and self._accumulator.rev_no == ckpt_rev
            and rollback_info["restored_rev_no"] == ckpt_rev
        )

        # Rollback then rerun under a brand-new token: the deterministic rev slot is revived
        # and ranking/weights must exactly match the original whole-batch advance submission.
        rerun = self.run_selection(records, micro_size=2, commit_token="fault-rerun-3")
        rerun_ranking = tuple(c["log_code"] for c in rerun["ranked_candidates"])
        rerun_weights = dict(rerun["updated_weights"])
        rerun_parity_ok = (
            not rerun["replayed"]
            and rerun_ranking == advance_ranking
            and rerun_weights == advance_weights
            and rerun["global_mean_score"] == advance_mean
            and rerun["checkpoint_id"] == advance_run["checkpoint_id"]
        )
        return {
            "edition_tag": self._active_edition.edition_tag,
            "five_way_parity": {
                "passed": parity.passed,
                "ranking_identical": parity.ranking_identical,
                "max_score_drift": parity.max_score_drift,
                "max_weight_drift": parity.max_weight_drift,
            },
            "extreme_scale": extreme,
            "optimistic_lock_blocked": lock_blocked,
            "rejected_submission_isolated": rejected_isolation_clean,
            "rollback_clean": rollback_clean,
            "rollback_rerun_parity_ok": rerun_parity_ok,
            "base_checkpoint": base_run["checkpoint_id"],
            "advance_checkpoint": advance_run["checkpoint_id"],
            "rerun_checkpoint": rerun["checkpoint_id"],
        }

    def plan_batch_dispatch(self, queue: list[dict[str, Any]]) -> dict[str, Any]:
        """Decide which queued batch to run next and return the policy basis for the choice.

        Runnable (``READY``) batches always jump ahead of batches still blocked on material
        (``WAITING_MATERIAL``); among runnable batches the earliest on-site intake deadline
        wins, with submission time then batch_id as deterministic tie-breakers.
        """
        items: list[BatchWorkItem] = []
        for raw in queue:
            status = str(raw.get("status") or "").strip()
            items.append(
                BatchWorkItem(
                    batch_id=str(raw.get("batch_id") or "").strip(),
                    status=status,
                    entry_deadline_epoch=int(raw.get("entry_deadline_epoch", 0) or 0),
                    submitted_epoch=int(raw.get("submitted_epoch", 0) or 0),
                )
            )
        decision = BatchDispatchArbiter().select_next(items)
        return {
            "selected_batch_id": decision.selected_batch_id,
            "ready_count": decision.ready_count,
            "waiting_count": decision.waiting_count,
            "policy": decision.policy,
            "reason_codes": list(decision.reason_codes),
            "considered_batch_ids": list(decision.considered_batch_ids),
            "ranking": list(decision.ranking),
        }

    def ledger_snapshot(self) -> dict[str, Any]:
        """Summarize active edition, latest checkpoint, quarantines, and audit log count."""
        ed = self._active_edition
        latest = self._vault.latest_checkpoint(ed.edition_tag)
        quarantines = self._vault.list_quarantines(ed.edition_tag)
        events = self._vault.list_audit_events(ed.edition_tag)
        return {
            "edition_tag": ed.edition_tag,
            "journal_mode": self._vault.journal_mode(),
            "latest_checkpoint": asdict(latest) if latest else None,
            "quarantine_count": len(quarantines),
            "audit_event_count": len(events),
            "retracted_yards": sorted(self._retracted_yards.get(ed.edition_tag, ())),
        }
