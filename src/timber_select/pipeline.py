"""End-to-end orchestration pipeline connecting archive, catalog, norm, fold, accum, fence, and audit."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from timber_select.archive_db import (
    ArchiveVault,
    CheckpointEntry,
    EditionConflictError,
    RetractionNote,
    RuleEdition,
)
from timber_select.beam_catalog import BeamCatalogIntake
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
        """Run full M1->M5->M6->M7 timber selection and persist an idempotent checkpoint."""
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

        anchor_table = normalizer.fit_anchor_table(slices)
        envelopes = [normalizer.normalize_batch(slc, anchor_table) for slc in slices]
        folded = folder.fold_envelopes(envelopes)
        fenced = fence.evaluate_selection(folded, self._accumulator.current_vector())

        # Check idempotency before mutating accumulator weights
        prev_ckpt = self._vault.latest_checkpoint(edition.edition_tag)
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

    def retract_yard(self, yard_code: str, reason: str, raw_records: list[dict[str, Any]]) -> dict[str, Any]:
        """Record a late yard retraction, supersede prior checkpoint, and recompute cleanly."""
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

        # Dirty pending state + rollback check
        self.run_selection(records, micro_size=2, commit_token="fault-advance-2")
        rolled = self._vault.rollback_to_revision(self._active_edition.edition_tag, target_rev=ckpt_rev)
        if rolled is not None:
            self._accumulator.restore_checkpoint(rolled)
        rollback_clean = (
            rolled is not None
            and rolled.rev_no == ckpt_rev
            and self._accumulator.pending_samples == 0
            and self._accumulator.rev_no == ckpt_rev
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
            "rollback_clean": rollback_clean,
            "base_checkpoint": base_run["checkpoint_id"],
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
