"""Micro-batch ingestion, empty-slot masking, and cutoff-window isolation for timber logs."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Iterable

from timber_select.archive_db.contracts import RuleEdition

from .contracts import (
    IntakeSummary,
    MaskedTimberBatch,
    TimberLogEntry,
    YardWindowRule,
)

FEATURE_KEYS = ("moisture_pct", "grain_mpa", "shrink_ratio", "ring_density")


class BeamCatalogIntake:
    """Validates raw yard manifests, masks empty padding slots, and blocks future leakage."""

    def __init__(self, window_rule: YardWindowRule) -> None:
        self._rule = window_rule

    @classmethod
    def from_edition(
        cls,
        edition: RuleEdition,
        excluded_yards: Iterable[str] = (),
        min_epoch: int = 0,
    ) -> BeamCatalogIntake:
        rule = YardWindowRule(
            edition_tag=edition.edition_tag,
            cutoff_epoch=edition.cutoff_epoch,
            min_epoch=min_epoch,
            excluded_yards=frozenset(excluded_yards),
        )
        return cls(rule)

    @property
    def edition_tag(self) -> str:
        return self._rule.edition_tag

    @property
    def cutoff_epoch(self) -> int:
        return self._rule.cutoff_epoch

    def ingest_records(
        self,
        raw_records: Iterable[dict[str, Any]],
        batch_id: str = "batch-0",
    ) -> MaskedTimberBatch:
        """Convert raw dictionary records into a canonical masked timber batch."""
        seen_keys: set[str] = set()
        total_seen = 0
        empty_slots = 0
        future_filtered = 0
        duplicates = 0
        retracted = 0
        parsed_entries: list[TimberLogEntry] = []

        # Deterministic deduplication regardless of input record arrival order
        ordered_raw = sorted(
            enumerate(raw_records),
            key=lambda pair: (
                str(pair[1].get("log_code") or "").strip(),
                str(pair[1].get("yard_code") or "").strip(),
                int(pair[1].get("logged_epoch", 0) or 0),
                pair[0],
            ),
        )

        for _, raw in ordered_raw:
            total_seen += 1
            log_code = str(raw.get("log_code") or "").strip()
            yard_code = str(raw.get("yard_code") or "").strip()
            species = str(raw.get("species") or "unknown").strip()
            logged_epoch = int(raw.get("logged_epoch", 0) or 0)
            explicit_empty = bool(raw.get("is_empty_slot", False))

            if explicit_empty or not log_code or not yard_code:
                empty_slots += 1
                parsed_entries.append(
                    self._build_masked_entry(raw, log_code, yard_code, species, logged_epoch, "EMPTY_SLOT")
                )
                continue

            if yard_code in self._rule.excluded_yards:
                retracted += 1
                parsed_entries.append(
                    self._build_masked_entry(raw, log_code, yard_code, species, logged_epoch, "YARD_RETRACTED")
                )
                continue

            if logged_epoch > self._rule.cutoff_epoch or logged_epoch < self._rule.min_epoch:
                future_filtered += 1
                parsed_entries.append(
                    self._build_masked_entry(raw, log_code, yard_code, species, logged_epoch, "OUT_OF_WINDOW")
                )
                continue

            dedup_key = f"{yard_code}::{log_code}"
            if dedup_key in seen_keys:
                duplicates += 1
                parsed_entries.append(
                    self._build_masked_entry(raw, log_code, yard_code, species, logged_epoch, "DUPLICATE_LOG")
                )
                continue
            seen_keys.add(dedup_key)

            parsed_entries.append(
                TimberLogEntry(
                    log_code=log_code,
                    yard_code=yard_code,
                    species=species,
                    logged_epoch=logged_epoch,
                    moisture_pct=self._clean_optional_float(raw.get("moisture_pct")),
                    grain_mpa=self._clean_optional_float(raw.get("grain_mpa")),
                    shrink_ratio=self._clean_optional_float(raw.get("shrink_ratio")),
                    ring_density=self._clean_optional_float(raw.get("ring_density")),
                    diameter_cm=self._safe_nonneg(raw.get("diameter_cm")),
                    rot_index=self._safe_nonneg(raw.get("rot_index")),
                    target_fit=self._safe_float(raw.get("target_fit"), 0.0),
                    is_active=True,
                    mask_reason="",
                )
            )

        active_count = sum(1 for item in parsed_entries if item.is_active)
        summary = IntakeSummary(
            edition_tag=self._rule.edition_tag,
            total_seen=total_seen,
            active_count=active_count,
            empty_slot_count=empty_slots,
            future_filtered_count=future_filtered,
            duplicate_dropped_count=duplicates,
            retracted_yard_count=retracted,
        )
        return MaskedTimberBatch(
            edition_tag=self._rule.edition_tag,
            batch_id=batch_id,
            entries=tuple(parsed_entries),
            summary=summary,
        )

    def partition_micro_batches(
        self,
        raw_records: list[dict[str, Any]],
        micro_size: int,
        prefix: str = "mb",
    ) -> list[MaskedTimberBatch]:
        """Slice raw records into fixed-size micro-batches while preserving global dedup."""
        if micro_size <= 0:
            raise ValueError("micro_size must be positive")
        # First normalize & deduplicate on full stream, then slice preserving masks
        full_batch = self.ingest_records(raw_records, batch_id=f"{prefix}-all")
        slices: list[MaskedTimberBatch] = []
        entries = list(full_batch.entries)
        if not entries:
            return [full_batch]
        for idx in range(0, len(entries), micro_size):
            chunk = tuple(entries[idx : idx + micro_size])
            active = sum(1 for item in chunk if item.is_active)
            empty_c = sum(1 for item in chunk if item.mask_reason == "EMPTY_SLOT")
            fut_c = sum(1 for item in chunk if item.mask_reason == "OUT_OF_WINDOW")
            dup_c = sum(1 for item in chunk if item.mask_reason == "DUPLICATE_LOG")
            ret_c = sum(1 for item in chunk if item.mask_reason == "YARD_RETRACTED")
            summary = IntakeSummary(
                edition_tag=self._rule.edition_tag,
                total_seen=len(chunk),
                active_count=active,
                empty_slot_count=empty_c,
                future_filtered_count=fut_c,
                duplicate_dropped_count=dup_c,
                retracted_yard_count=ret_c,
            )
            slices.append(
                MaskedTimberBatch(
                    edition_tag=self._rule.edition_tag,
                    batch_id=f"{prefix}-{idx // micro_size}",
                    entries=chunk,
                    summary=summary,
                )
            )
        return slices

    @staticmethod
    def batch_fingerprint(batch: MaskedTimberBatch) -> str:
        """Compute order-invariant SHA-256 digest of active timber records."""
        canonical = [
            {
                "log_code": item.log_code,
                "yard_code": item.yard_code,
                "logged_epoch": item.logged_epoch,
                "moisture_pct": item.moisture_pct,
                "grain_mpa": item.grain_mpa,
                "shrink_ratio": item.shrink_ratio,
                "ring_density": item.ring_density,
                "diameter_cm": item.diameter_cm,
                "rot_index": item.rot_index,
                "target_fit": item.target_fit,
            }
            for item in sorted(
                (entry for entry in batch.entries if entry.is_active),
                key=lambda x: (x.yard_code, x.log_code),
            )
        ]
        blob = json.dumps(
            {"edition_tag": batch.edition_tag, "active": canonical},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    @staticmethod
    def _clean_optional_float(val: Any) -> float | None:
        if val is None:
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num):
            return None
        return num

    @staticmethod
    def _safe_float(val: Any, fallback: float) -> float:
        try:
            num = float(val)
        except (TypeError, ValueError):
            return fallback
        return num if math.isfinite(num) else fallback

    @staticmethod
    def _safe_nonneg(val: Any) -> float:
        num = BeamCatalogIntake._safe_float(val, 0.0)
        return num if num >= 0.0 else 0.0

    def _build_masked_entry(
        self,
        raw: dict[str, Any],
        log_code: str,
        yard_code: str,
        species: str,
        logged_epoch: int,
        reason: str,
    ) -> TimberLogEntry:
        return TimberLogEntry(
            log_code=log_code,
            yard_code=yard_code,
            species=species,
            logged_epoch=logged_epoch,
            moisture_pct=None,
            grain_mpa=None,
            shrink_ratio=None,
            ring_density=None,
            diameter_cm=0.0,
            rot_index=0.0,
            target_fit=0.0,
            is_active=False,
            mask_reason=reason,
        )
