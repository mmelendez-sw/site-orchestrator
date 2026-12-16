"""Geocode Site__c records that have a confirmed Site_Type__c but no lat/lng.

Uses the US Census Geocoder batch endpoint (free, no key required).

    python scripts/geocode_missing_coords.py              # dry-run, all types
    python scripts/geocode_missing_coords.py --site-type Rooftop
    python scripts/geocode_missing_coords.py --limit 500
    python scripts/geocode_missing_coords.py --apply      # write to Salesforce

Dry-run (default) queries SF, geocodes every address, and writes a plan CSV
to <data>/geocode/<stamp>/plan.csv showing what would be written.  Pass
--apply to write Site_Latitude__c / Site_Longitude__c back to Salesforce.

Address priority: Standardized_Site_Street__c → Site_Street__c (same for
City/State/Zip).  Records with no usable street are skipped and noted in the
plan as address_missing.  Records the Census returns no match for are noted as
no_match and not written.

Census batch endpoint:  https://geocoding.geo.census.gov/geocoder/locations/addressbatch
Input CSV format:  UniqueID,Street,City,State,ZIP  (ZIP optional)
Response CSV:  ID,InputAddr,Match,MatchType,ParsedAddr,Coordinates,TigerLineId,Side
Coordinates column is "lon,lat" (longitude first).
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from enrichment.constants import EXCLUDED_STAGE_FILTER  # noqa: E402
from enrichment.sf_ops import COLLECTION_LIMIT, query_all  # noqa: E402
from enrichment.stage_guard import QUALIFIED_REFUSAL, qualified_keys, site_key  # noqa: E402
from paths import data_root  # noqa: E402
from salesforce.sf_client import SalesforceClient  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)

CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_BENCHMARK = "Public_AR_Current"
CENSUS_CHUNK = 1000  # max per Census request

SOQL_FIELDS = (
    "Id",
    "Site_Street__c",
    "Site_City__c",
    "Site_State__c",
    "Site_Zip_Code__c",
    "Standardized_Site_Street__c",
    "Standardized_Site_City__c",
    "Standardized_Site_State__c",
    "Standardized_Site_Zip_Code__c",
    "Site_Type__c",
)


def _build_query(*, site_type: str | None, limit: int | None) -> str:
    excluded = ", ".join(f"'{stage}'" for stage in EXCLUDED_STAGE_FILTER)
    filters = [
        "Site_Type__c != null",
        "LLM_Classified__c = false",
        "Site_Latitude__c = null",
        f"Stage__c NOT IN ({excluded})",
    ]
    if site_type:
        escaped = site_type.replace("'", "\\'")
        filters.append(f"Site_Type__c = '{escaped}'")
    where = " AND ".join(filters)
    fields = ", ".join(SOQL_FIELDS)
    q = f"SELECT {fields} FROM Site__c WHERE {where} ORDER BY CreatedDate ASC"
    if limit:
        q += f" LIMIT {limit}"
    return q


def _pick(row: dict, std_field: str, raw_field: str) -> str:
    """Return standardized value if present, else raw, else empty string."""
    val = (row.get(std_field) or "").strip()
    if val:
        return val
    return (row.get(raw_field) or "").strip()


def _build_address(row: dict) -> tuple[str, str, str, str]:
    street = _pick(row, "Standardized_Site_Street__c", "Site_Street__c")
    city = _pick(row, "Standardized_Site_City__c", "Site_City__c")
    state = _pick(row, "Standardized_Site_State__c", "Site_State__c")
    zip_code = _pick(row, "Standardized_Site_Zip_Code__c", "Site_Zip_Code__c")
    return street, city, state, zip_code


def _geocode_chunk(rows: list[dict]) -> dict[str, tuple[float, float] | None]:
    """Submit up to CENSUS_CHUNK records to Census Geocoder; return {id: (lat, lng)}."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    id_index: dict[str, str] = {}  # census row index → sf_id
    idx = 1
    for row in rows:
        street, city, state, zip_code = _build_address(row)
        if not street:
            continue
        label = str(idx)
        id_index[label] = row["Id"]
        writer.writerow([label, street, city, state, zip_code])
        idx += 1

    csv_bytes = buf.getvalue().encode("utf-8")
    if not csv_bytes.strip():
        return {}

    resp = requests.post(
        CENSUS_URL,
        files={"addressFile": ("addresses.csv", csv_bytes, "text/plain")},
        data={"benchmark": CENSUS_BENCHMARK},
        timeout=120,
    )
    resp.raise_for_status()

    results: dict[str, tuple[float, float] | None] = {}
    reader = csv.reader(io.StringIO(resp.text))
    for line in reader:
        if len(line) < 6:
            continue
        label, _input_addr, match, _match_type, _parsed, coords, *_ = line + [""] * 7
        sf_id = id_index.get(label.strip())
        if sf_id is None:
            continue
        if match.strip().lower() == "match" and coords.strip():
            try:
                lon_str, lat_str = coords.strip().split(",")
                results[sf_id] = (float(lat_str), float(lon_str))
            except ValueError:
                results[sf_id] = None
        else:
            results[sf_id] = None
    return results


def _geocode_all(
    rows: list[dict],
) -> dict[str, tuple[float, float] | None]:
    """Geocode all rows in CENSUS_CHUNK-sized batches."""
    out: dict[str, tuple[float, float] | None] = {}
    total_chunks = (len(rows) + CENSUS_CHUNK - 1) // CENSUS_CHUNK
    for i in range(0, len(rows), CENSUS_CHUNK):
        chunk = rows[i : i + CENSUS_CHUNK]
        chunk_num = i // CENSUS_CHUNK + 1
        logger.info("  Census batch %d/%d (%d records)…", chunk_num, total_chunks, len(chunk))
        out.update(_geocode_chunk(chunk))
        if chunk_num < total_chunks:
            time.sleep(1)  # be a good citizen
    return out


def _write_plan(
    plan_path: Path,
    rows: list[dict],
    coords: dict[str, tuple[float, float] | None],
) -> tuple[int, int, int]:
    """Write plan CSV; return (match, no_match, skipped)."""
    matched = no_match = skipped = 0
    with plan_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "sf_id", "site_type", "street", "city", "state", "zip",
                "outcome", "lat", "lng",
            ],
        )
        writer.writeheader()
        for row in rows:
            sf_id = row["Id"]
            street, city, state, zip_code = _build_address(row)
            if not street:
                skipped += 1
                writer.writerow({
                    "sf_id": sf_id,
                    "site_type": row.get("Site_Type__c", ""),
                    "street": "", "city": city, "state": state, "zip": zip_code,
                    "outcome": "address_missing", "lat": "", "lng": "",
                })
                continue
            result = coords.get(sf_id)
            if result is None:
                no_match += 1
                writer.writerow({
                    "sf_id": sf_id,
                    "site_type": row.get("Site_Type__c", ""),
                    "street": street, "city": city, "state": state, "zip": zip_code,
                    "outcome": "no_match", "lat": "", "lng": "",
                })
            else:
                matched += 1
                lat, lng = result
                writer.writerow({
                    "sf_id": sf_id,
                    "site_type": row.get("Site_Type__c", ""),
                    "street": street, "city": city, "state": state, "zip": zip_code,
                    "outcome": "match", "lat": lat, "lng": lng,
                })
    return matched, no_match, skipped


def _apply(
    client: SalesforceClient,
    rows: list[dict],
    coords: dict[str, tuple[float, float] | None],
    apply_log_path: Path,
) -> tuple[int, int]:
    """Write lat/lng to SF for matched records; return (written, failed)."""
    written = failed = 0
    with apply_log_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["sf_id", "lat", "lng", "outcome", "error"]
        )
        writer.writeheader()
        ids_to_write = [
            row["Id"] for row in rows
            if coords.get(row["Id"]) is not None
        ]
        # Chunk into Salesforce's collection limit.
        for i in range(0, len(ids_to_write), COLLECTION_LIMIT):
            batch_ids = ids_to_write[i : i + COLLECTION_LIMIT]
            refused = qualified_keys(client.sf, batch_ids)
            for sf_id in batch_ids:
                lat, lng = coords[sf_id]  # type: ignore[misc]
                if site_key(sf_id) in refused:
                    failed += 1
                    writer.writerow({
                        "sf_id": sf_id, "lat": lat, "lng": lng,
                        "outcome": "error", "error": QUALIFIED_REFUSAL,
                    })
                    continue
                try:
                    client.sf.Site__c.update(
                        sf_id,
                        {"Site_Latitude__c": lat, "Site_Longitude__c": lng},
                    )
                    written += 1
                    writer.writerow({
                        "sf_id": sf_id, "lat": lat, "lng": lng,
                        "outcome": "written", "error": "",
                    })
                except Exception as exc:
                    failed += 1
                    writer.writerow({
                        "sf_id": sf_id, "lat": lat, "lng": lng,
                        "outcome": "error", "error": str(exc),
                    })
    return written, failed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site-type", help="Filter to one Site_Type__c value, e.g. Rooftop")
    parser.add_argument("--limit", type=int, help="Max records to query from SF")
    parser.add_argument("--apply", action="store_true", help="Write geocoded coords to Salesforce")
    args = parser.parse_args()

    stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
    out_dir = data_root() / "geocode" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    client = SalesforceClient()

    logger.info("Querying Salesforce…")
    soql = _build_query(site_type=args.site_type, limit=args.limit)
    rows = query_all(client, soql)
    logger.info("  %d records with missing coords", len(rows))

    if not rows:
        logger.info("Nothing to geocode.")
        return

    has_address = sum(1 for r in rows if _build_address(r)[0])
    logger.info("  %d have a street address (will be submitted to Census)", has_address)
    logger.info("  %d have no street (will be skipped)", len(rows) - has_address)

    logger.info("Geocoding via Census Geocoder…")
    coords = _geocode_all(rows)

    plan_path = out_dir / "plan.csv"
    matched, no_match, skipped = _write_plan(plan_path, rows, coords)

    print()
    print(f"{'='*55}")
    print(f"  Records queried:    {len(rows)}")
    print(f"  Address missing:    {skipped}  (skipped — no street)")
    print(f"  Census match:       {matched}  (ready to write)")
    print(f"  Census no-match:    {no_match}  (skipped — Census found nothing)")
    print(f"{'='*55}")
    print(f"  Plan CSV:  {plan_path}")
    print()

    if not args.apply:
        print("Dry-run complete.  Pass --apply to write coordinates to Salesforce.")
        return

    if matched == 0:
        print("Nothing to write.")
        return

    logger.info("Writing %d lat/lng values to Salesforce…", matched)
    apply_log = out_dir / "apply_log.csv"
    written, failed = _apply(client, rows, coords, apply_log)

    print(f"  Written:  {written}")
    print(f"  Failed:   {failed}")
    print(f"  Apply log: {apply_log}")


if __name__ == "__main__":
    main()
