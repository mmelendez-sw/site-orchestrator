"""CSV output helpers for enrichment runs."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

_RUN_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DETAIL_COLUMNS: tuple[str, ...] = (
    "Id",
    "sf_lat",
    "sf_lng",
    "Site_Street__c",
    "Site_City__c",
    "Site_State__c",
    "Site_Zip_Code__c",
    "Stage__c",
    "Owner__c",
    "OwnerId",
    "Carrier_Leasing_Source__c",
    "Metro_Classification__c",
    "match_source",
    "match_distance_m",
    "match_selection_reason",
    "match_candidate_count",
    "match_runner_up_gap_m",
    "match_record_id",
    "match_asr_number",
    "match_asset_type",
    "match_sources",
    "db_site_type",
    "site_type_kept",
    "registry_density",
    "density_tier",
    "registry_review",
    "naip_confirm",
    "address_match",
    "registry_address",
    "registry_height_m",
    "naip_check",
    "naip_check_conf",
    "naip_check_evidence",
    "naip_check_date",
    "naip_check_chip",
    "classify_lat",
    "classify_lng",
    "classify_coord_source",
    "footprint_status",
    "footprint_source",
    "footprint_building_id",
    "footprint_distance_m",
    "footprint_area_m2",
    "footprint_height_m",
    "footprint_floors",
    "consistency_check",
    "consistency_second",
    "gemini_cell_confidence",
    "update_clear_holdout",
    "address_query",
    "address_lat",
    "address_lng",
    "address_geocode_source",
    "address_matched",
    "pin_address_offset_m",
    "pin_address_mismatch",
    "naip_site_type",
    "naip_tower_subtype",
    "naip_site_confidence",
    "naip_cell_equipment",
    "cell_equipment_confidence",
    "cell_equipment_evidence",
    "cell_gear_kind",
    "site_evidence",
    "gemini_cell_equipment",
    "claude_cell_equipment",
    "cell_models_agree",
    "dual_model_resolution",
    "classification_stage",
    "pre_dispute_site_type",
    "pre_dispute_other_locked",
    "dispute_sides_bought",
    "dispute_gemini_relooks",
    "vert_first_lock",
    "nearmap_tier",
    "nearmap_views",
    "imagery_used",
    "primary_model",
    "escalation_model",
    "escalation_reason",
    "naip_screen_site_type",
    "naip_screen_site_confidence",
    "naip_screen_cell_equipment",
    "second_nearmap",
    "nearmap_bytes",
    "nearmap_tiles",
    "nearmap_cache_hits",
    "nearmap_spend",
    "supplemental_views",
    "supplemental_sources",
    "supplemental_requests",
    "supplemental_billable",
    "supplemental_cache_hits",
    "uls_nearest_m",
    "uls_count",
    "uls_call_signs",
    "opencellid_nearest_m",
    "opencellid_count",
    "osm_antenna_count",
    "signal_strength",
    "outcome_class",
    "asset_lat",
    "asset_lon",
    "asset_offset_m",
    "asset_coord_source",
    "asset_box_2d",
    "asset_view",
    "bucket",
    "holdout_reason",
    "update_lat",
    "update_lng",
    "update_coord_source",
    "update_site_type",
    "update_verified_site",
    "update_verified_site_source",
    "audit_verdict",
    "audit_reason",
    "update_owner_id",
    "update_stage",
    "update_unqualified_reason",
    "update_unqualified_note",
    "update_unqualified_date",
    "attempted_at",
    "sf_update_status",
    "sf_update_error",
    "error",
    "detector_score",
    "detector_band",
)

CANDIDATE_COLUMNS: tuple[str, ...] = (
    "Id",
    "match_source",
    "match_distance_m",
    "update_lat",
    "update_lng",
    "update_coord_source",
    "update_site_type",
    "update_verified_site",
    "update_verified_site_source",
    "attempted_at",
    "sf_update_status",
    "sf_update_error",
    "naip_site_type",
    "naip_tower_subtype",
    "naip_site_confidence",
    "nearmap_tier",
    "imagery_used",
    "primary_model",
    "escalation_model",
    "Site_Street__c",
    "Site_City__c",
    "Site_State__c",
    "Site_Zip_Code__c",
)

HOLDOUT_COLUMNS: tuple[str, ...] = (
    "Id",
    "bucket",
    "holdout_reason",
    "match_source",
    "match_distance_m",
    "naip_site_type",
    "naip_tower_subtype",
    "naip_site_confidence",
    "naip_cell_equipment",
    "nearmap_tier",
    "imagery_used",
    "primary_model",
    "escalation_model",
    "classify_lat",
    "classify_lng",
    "asset_lat",
    "asset_lon",
    "Site_Street__c",
    "Site_City__c",
    "Site_State__c",
    "Site_Zip_Code__c",
)


def write_csv(path: Path, rows: Iterable[dict[str, Any]], columns: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    materialised = list(rows)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in materialised:
            writer.writerow({col: row.get(col, "") for col in columns})


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    """Every row of a CSV written by a run or a reconcile; empty when the file is absent."""
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def write_csv_rows(
    path: Path,
    rows: Iterable[dict[str, Any]],
    columns: Sequence[str],
    *,
    append: bool = False,
) -> None:
    """Write rows under ``columns``. Appending to an existing file adds no second header,
    so a ledger can grow across runs and still read back as one table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not append or not path.is_file()
    with path.open("w" if fresh else "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), extrasaction="ignore")
        if fresh:
            writer.writeheader()
        writer.writerows(rows)


class CsvAppender:
    """Append rows to a CSV as they finish (header once, flushed per row).

    Keeps a crash-safe file on disk without rewriting every prior row after
    each site. ``truncate=True`` starts a fresh file.
    """

    def __init__(self, path: Path, columns: Sequence[str], *, truncate: bool = False) -> None:
        self.path = path
        self.columns = list(columns)
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = truncate or not path.is_file() or path.stat().st_size == 0
        self._handle = path.open("w" if fresh else "a", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(
            self._handle, fieldnames=self.columns, extrasaction="ignore"
        )
        if fresh:
            self._writer.writeheader()
            self._handle.flush()

    def append(self, row: dict[str, Any]) -> None:
        self._writer.writerow({col: row.get(col, "") for col in self.columns})
        self._handle.flush()

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()


def expand_run_specs(specs: Sequence[str] | None, *, runs_root: Path) -> list[Path]:
    """Resolve run-folder names or ``YYYY-MM-DD`` prefixes to existing directories.

    Date prefixes expand to matching folders under ``runs_root``, newest name
    first so later chip reuse prefers the latest JPEGs.
    """
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in specs or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if _RUN_DATE_PREFIX.match(text):
            matches = sorted(
                (path for path in runs_root.glob(f"{text}*") if path.is_dir()),
                key=lambda path: path.name,
                reverse=True,
            )
            if not matches:
                raise FileNotFoundError(
                    f"No run folders matching {text}* under {runs_root}"
                )
            candidates = matches
        else:
            path = Path(text)
            if not path.is_absolute():
                path = runs_root / text
            if not path.is_dir():
                raise FileNotFoundError(f"Run folder not found: {path}")
            candidates = [path]
        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(resolved)
    return found


def holdout_ids_from_run_specs(specs: Sequence[str], *, runs_root: Path) -> list[str]:
    """Load unique Salesforce Ids from holdout CSVs of one or more run folders.

    Each spec is a run directory name under ``runs_root``, a ``YYYY-MM-DD``
    prefix, or a path to a directory / holdout CSV. ``IDS=`` can then
    re-classify dequeued holdouts (the by-Id query ignores LLM_Holdout).
    """
    from enrichment.constants import HOLDOUT_CSV

    seen: set[str] = set()
    ordered: list[str] = []
    csv_paths: list[Path] = []
    leftover: list[str] = []
    for raw in specs:
        text = str(raw or "").strip()
        if not text:
            continue
        path = Path(text)
        if not path.is_absolute() and not _RUN_DATE_PREFIX.match(text):
            path = runs_root / text
        if path.is_file():
            csv_paths.append(path)
        else:
            leftover.append(text)
    for run_dir in expand_run_specs(leftover, runs_root=runs_root):
        holdout = run_dir / HOLDOUT_CSV
        if holdout.is_file():
            csv_paths.append(holdout)
    for path in csv_paths:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                sf_id = str(row.get("Id") or row.get("sf_id") or "").strip()
                if sf_id and sf_id not in seen:
                    seen.add(sf_id)
                    ordered.append(sf_id)
    return ordered


def site_ids_from_run_specs(
    specs: Sequence[str],
    *,
    runs_root: Path,
    stages: Sequence[str] | None = None,
    skip_applied: bool = False,
) -> list[str]:
    """Load unique Salesforce Ids from enrichment_detail.csv of prior runs.

    Defaults to Outreach - Verified. Newest matching run folders are read
    first; a site classified in multiple runs is kept once.
    ``skip_applied`` drops Ids that already have ``sf_update_status=updated``
    in any of those runs.
    """
    from enrichment.constants import DEFAULT_STAGE_FILTER, DETAIL_CSV

    stage_set = {
        str(stage).strip()
        for stage in (DEFAULT_STAGE_FILTER if stages is None else stages)
        if str(stage).strip()
    }
    # Each detail CSV is parsed once; the skip set and the ordering pass both read this.
    scanned: list[list[tuple[str, str, str]]] = []
    for run_dir in expand_run_specs(specs, runs_root=runs_root):
        path = run_dir / DETAIL_CSV
        if not path.is_file():
            continue
        with path.open(newline="", encoding="utf-8") as handle:
            scanned.append(
                [
                    (
                        str(row.get("Stage__c") or "").strip(),
                        str(row.get("Id") or row.get("sf_id") or "").strip(),
                        str(row.get("sf_update_status") or "").strip().lower(),
                    )
                    for row in csv.DictReader(handle)
                ]
            )
    applied = (
        {sf_id for rows in scanned for _stage, sf_id, status in rows if status == "updated" and sf_id}
        if skip_applied
        else set()
    )
    seen: set[str] = set()
    ordered: list[str] = []
    for rows in scanned:
        for stage, sf_id, _status in rows:
            if stage_set and stage not in stage_set:
                continue
            if not sf_id or sf_id in seen or sf_id in applied:
                continue
            seen.add(sf_id)
            ordered.append(sf_id)
    return ordered
