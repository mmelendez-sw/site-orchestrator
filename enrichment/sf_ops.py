"""Salesforce query + update helpers for enrichment."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from enrichment.coerce import is_missing, to_bool, to_float
from enrichment.constants import (
    DEFAULT_OWNER_FILTER,
    DEFAULT_STAGE_FILTER,
    EXCLUDED_STAGE_FILTER,
    SF_QUERY_FIELDS,
)
from enrichment.stage_guard import (
    QUALIFIED_REFUSAL,
    QualifiedSiteRefusedError,
    is_refusal,
    qualified_keys,
    reject_qualified_stages,
    site_key,
)
from envutil import env_csv, env_str
from salesforce.field_map import OBJECT_NAME
from salesforce.sf_client import SalesforceClient

logger = logging.getLogger(__name__)

# Site fields written for tower/rooftop enrichment (vs LLM_Classified__c-only updates).
ENRICHMENT_FIELDS = frozenset(
    {
        "Site_Latitude__c",
        "Site_Longitude__c",
        "Site_Type__c",
        "Verified_Site__c",
        "Verified_Site_Source__c",
    }
)


def is_enrichment_payload(payload: dict[str, Any] | None) -> bool:
    """True when the payload updates tower/site fields, not only LLM_Classified__c."""
    if not payload:
        return False
    return bool(ENRICHMENT_FIELDS.intersection(payload))


def attempted_field() -> str | None:
    """Site__c DateTime stamped on every attempted site; LLM_ATTEMPTED_FIELD=0 turns it off."""
    text = env_str("LLM_ATTEMPTED_FIELD", "LLM_Last_Attempted_Date__c")
    if text.lower() in {"0", "false", "no", "off", "none"}:
        return None
    return text


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_attempted(payload: dict[str, Any], row: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add the attempt timestamp (the row's ``attempted_at``, else now) to a payload."""
    field = attempted_field()
    if field:
        payload[field] = str((row or {}).get("attempted_at") or "").strip() or utc_now_iso()
    return payload


def is_attempt_only_payload(payload: dict[str, Any] | None) -> bool:
    """True when the payload only records that the site was attempted."""
    field = attempted_field()
    return bool(payload) and field is not None and set(payload) == {field}


def parse_carrier_like(raw: str | None, *, default: str | None = None) -> str | None:
    """Carrier_Leasing_Source__c LIKE needle from env/CLI.

    Unset/blank → no carrier filter. Set ``CARRIER_LIKE=NFL`` (or any needle)
    to add LIKE '%value%'. ``none`` / ``all`` / ``*`` also omit the filter.
    """
    return _parse_optional_filter(raw, default=default)


def parse_metro_classification(
    raw: str | None, *, default: str = "Major NFL Metro"
) -> str | None:
    """Metro_Classification__c exact value from env/CLI.

    Unset/blank → ``default`` (Major NFL Metro). ``none`` / ``all`` / ``*``
    omit the filter.
    """
    return _parse_optional_filter(raw, default=default)


def parse_owners(
    raw: str | None,
    *,
    default: Sequence[str] | None = DEFAULT_OWNER_FILTER,
) -> list[str] | None:
    """Owner__c IN-list from env/CLI.

    Unset/blank → ``default``. ``none`` / ``all`` / ``*`` omit the owner IN-list.
    Comma-separated picklist values otherwise. Use ``OWNERS_EXCLUDE`` for
    ``Owner__c NOT IN``.
    """
    text = "" if raw is None else str(raw).strip()
    if not text:
        if default is None:
            return None
        return [str(v).strip() for v in default if str(v).strip()]
    if text.lower() in {"none", "all", "*"}:
        return None
    return [part.strip() for part in text.split(",") if part.strip()] or None


def parse_site_type(raw: str | None, *, default: str | None = None) -> str | None:
    """Site_Type__c filter from env/CLI.

    Unset/blank → ``default`` (None = blank Site_Type only).
    ``none`` / ``any`` / ``all`` / ``*`` omit the Site_Type filter.
    Any other value is an exact picklist match (e.g. Rooftop).
    """
    text = "" if raw is None else str(raw).strip()
    if not text:
        return default
    if text.lower() in {"none", "any", "all", "*"}:
        return "any"
    return text


def _parse_optional_filter(raw: str | None, *, default: str | None) -> str | None:
    text = "" if raw is None else str(raw).strip()
    if not text:
        if default is None or not str(default).strip():
            return None
        text = str(default).strip()
    if text.lower() in {"none", "all", "*"}:
        return None
    return text


def parse_not_attempted_since(raw: str | None) -> str | None:
    """NOT_ATTEMPTED_SINCE → SOQL datetime literal (YYYY-MM-DD, UTC midnight),
    ``never`` (only sites never attempted), or None."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.lower() == "never":
        return "never"
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"NOT_ATTEMPTED_SINCE must be YYYY-MM-DD, got {text!r}") from exc
    return day.strftime("%Y-%m-%dT00:00:00Z")


def _soql_quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _soql_in(values: Sequence[str]) -> str:
    return ", ".join(_soql_quote(v) for v in values)


def build_blank_site_type_query(
    *,
    stages: Sequence[str] = DEFAULT_STAGE_FILTER,
    owners: Sequence[str] | None = DEFAULT_OWNER_FILTER,
    exclude_owners: Sequence[str] | None = None,
    fields: Sequence[str] = SF_QUERY_FIELDS,
    carrier_like: str | None = None,
    metro_classification: str | None = "Major NFL Metro",
    states: Sequence[str] | None = None,
    llm_classified: bool = False,
    site_type: str | None = None,
    not_attempted_since: str | None = None,
    exclude_site_types: Sequence[str] | None = None,
) -> str:
    """SOQL for enrichment queue sites.

    `not_attempted_since` (SOQL datetime literal) keeps only sites never
    attempted or last attempted before it; ``never`` keeps only the never
    attempted. `exclude_site_types` drops those picklist values (blank stays).

    Default: blank ``Site_Type__c``. Pass ``site_type='Rooftop'`` to audit
    rows that already have that picklist value. Pass ``any`` / ``all`` / ``*``
    to omit the Site_Type filter (Nearmap rooftop confirm).

    `carrier_like` filters Carrier_Leasing_Source__c with LIKE '%value%'.
    Pass None/"" to skip the carrier filter (the default).
    `metro_classification` filters Metro_Classification__c with an exact
    match, or IN (...) for a comma list. Pass None/"" to skip.
    `owners` None/empty omits the Owner__c IN-list (any owner).
    `exclude_owners` adds Owner__c NOT IN (...) and still includes blank owner.
    `states` filters Site_State__c IN (...); pass None/empty for all states.
    `llm_classified` defaults False (sites not yet LLM-classified). True selects
    the already-flagged NFL re-queue.
    `Working-Connected` / `Qualified (Converted)` stay excluded unless listed
    in `stages`.
    """
    field_list = ", ".join(fields)
    reject_qualified_stages(stages)
    classified_sql = "true" if llm_classified else "false"
    wanted_type = (site_type or "").strip()
    clauses: list[str] = []
    if wanted_type.lower() not in {"any", "all", "*", "none"}:
        if wanted_type:
            clauses.append(f"Site_Type__c = {_soql_quote(wanted_type)}")
        else:
            clauses.append("(Site_Type__c = null OR Site_Type__c = '')")
    clauses.extend(
        [
            f"LLM_Classified__c = {classified_sql}",
            "(LLM_Holdout__c = false OR LLM_Holdout__c = null)",
            "Site_Latitude__c != null AND Site_Latitude__c != ''",
            "Site_Longitude__c != null AND Site_Longitude__c != ''",
            f"Stage__c IN ({_soql_in(stages)})",
        ]
    )
    owner_list = [str(v).strip() for v in (owners or []) if str(v).strip()]
    if owner_list:
        clauses.append(f"Owner__c IN ({_soql_in(owner_list)})")
    excluded_owners = [
        str(v).strip() for v in (exclude_owners or []) if str(v).strip()
    ]
    if excluded_owners:
        clauses.append(
            "(Owner__c = null OR Owner__c = '' OR "
            f"Owner__c NOT IN ({_soql_in(excluded_owners)}))"
        )
    requested = {str(s).strip() for s in stages if str(s).strip()}
    excluded = [
        stage for stage in EXCLUDED_STAGE_FILTER if stage not in requested
    ]
    if excluded:
        clauses.append(f"Stage__c NOT IN ({_soql_in(excluded)})")
    carrier = (carrier_like or "").strip()
    if carrier:
        escaped = carrier.replace("\\", "\\\\").replace("'", "\\'")
        clauses.insert(1, f"Carrier_Leasing_Source__c LIKE '%{escaped}%'")
    metros = [m.strip() for m in (metro_classification or "").split(",") if m.strip()]
    if len(metros) == 1:
        clauses.insert(1, f"Metro_Classification__c = {_soql_quote(metros[0])}")
    elif metros:
        clauses.insert(1, f"Metro_Classification__c IN ({_soql_in(metros)})")
    clean_states = [
        str(s).strip().upper() for s in (states or []) if str(s).strip()
    ]
    if clean_states:
        clauses.append(f"Site_State__c IN ({_soql_in(clean_states)})")
    field = attempted_field()
    if not_attempted_since == "never" and field:
        clauses.append(f"{field} = null")
    elif not_attempted_since and field:
        clauses.append(f"({field} = null OR {field} < {not_attempted_since})")
    excluded_types = [t.strip() for t in (exclude_site_types or []) if t.strip()]
    if excluded_types:
        clauses.append(
            f"(Site_Type__c = null OR Site_Type__c NOT IN ({_soql_in(excluded_types)}))"
        )
    return (
        f"SELECT {field_list} FROM {OBJECT_NAME} WHERE "
        + " AND ".join(clauses)
        + " ORDER BY Id"
    )


def build_sites_by_ids_query(
    ids: Sequence[str],
    *,
    fields: Sequence[str] = SF_QUERY_FIELDS,
) -> str:
    """SOQL for an explicit Site__c Id list. Excluded stages are never returned."""
    clean = [str(i).strip() for i in ids if str(i).strip()]
    if not clean:
        raise ValueError("build_sites_by_ids_query requires at least one Id")
    field_list = ", ".join(fields)
    return (
        f"SELECT {field_list} FROM {OBJECT_NAME} "
        f"WHERE Id IN ({_soql_in(clean)}) "
        f"AND Stage__c NOT IN ({_soql_in(list(EXCLUDED_STAGE_FILTER))})"
    )


def query_all(client: SalesforceClient, soql: str) -> list[dict[str, Any]]:
    """Run SOQL and follow nextRecordsUrl until exhausted."""
    result = client.sf.query(soql)
    records = list(result.get("records") or [])
    while not result.get("done", True) and result.get("nextRecordsUrl"):
        result = client.sf.query_more(result["nextRecordsUrl"], identifier_is_url=True)
        records.extend(result.get("records") or [])
    # Strip Salesforce attribute metadata.
    cleaned: list[dict[str, Any]] = []
    for row in records:
        cleaned.append({k: v for k, v in row.items() if k != "attributes"})
    return cleaned


def query_blank_site_type_sites(
    client: SalesforceClient,
    *,
    stages: Sequence[str] = DEFAULT_STAGE_FILTER,
    owners: Sequence[str] | None = DEFAULT_OWNER_FILTER,
    exclude_owners: Sequence[str] | None = None,
    carrier_like: str | None = None,
    metro_classification: str | None = "Major NFL Metro",
    states: Sequence[str] | None = None,
    llm_classified: bool = False,
    site_type: str | None = None,
) -> list[dict[str, Any]]:
    soql = build_blank_site_type_query(
        stages=stages,
        owners=owners,
        exclude_owners=exclude_owners,
        carrier_like=carrier_like,
        metro_classification=metro_classification,
        states=states,
        llm_classified=llm_classified,
        site_type=site_type,
        not_attempted_since=parse_not_attempted_since(env_str("NOT_ATTEMPTED_SINCE")),
        exclude_site_types=env_csv("SITE_TYPE_EXCLUDE"),
    )
    logger.info("Salesforce SOQL: %s", soql)
    return query_all(client, soql)


# Stay under Salesforce SOQL length limits on large chip-reuse reruns.
_SF_ID_QUERY_CHUNK = 200


def query_sites_by_ids(
    client: SalesforceClient,
    ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Fetch Site__c rows by Id, preserving the requested order."""
    clean = [str(sid).strip() for sid in ids if str(sid).strip()]
    by_id: dict[str, dict[str, Any]] = {}
    for start in range(0, len(clean), _SF_ID_QUERY_CHUNK):
        chunk = clean[start : start + _SF_ID_QUERY_CHUNK]
        soql = build_sites_by_ids_query(chunk)
        logger.info("Salesforce SOQL: %s", soql)
        for row in query_all(client, soql):
            key = str(row.get("Id") or "").strip()
            if key:
                by_id[key] = row
    ordered: list[dict[str, Any]] = []
    for sid in clean:
        if sid in by_id:
            ordered.append(by_id[sid])
    return ordered


def parse_sf_lat_lng(row: dict[str, Any]) -> tuple[float, float] | None:
    """The Salesforce pin as (lat, lng), or None when the site has no usable pin.

    Blank or non-numeric values are missing. So is an exact (0, 0) pin, Salesforce's
    blank-coordinate default (Null Island), which is not a site. Callers skip it:
    the prefetches look nothing up, and ``_prepare_site`` gives it the
    ``missing_sf_coordinates`` holdout.
    """
    lat_raw = row.get("Site_Latitude__c")
    lng_raw = row.get("Site_Longitude__c")
    if is_missing(lat_raw) or is_missing(lng_raw):
        return None
    try:
        lat, lng = float(lat_raw), float(lng_raw)
    except (TypeError, ValueError):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    return lat, lng


# When the Salesforce write fails, dequeue with the same flags as imagery holdouts.
# LLM_Classified=false + LLM_Holdout=true leaves the blank-Site_Type queue.
APPLY_ERROR_HOLDOUT_PAYLOAD = {
    "LLM_Classified__c": False,
    "LLM_Holdout__c": True,
}


def build_update_payload(
    *,
    latitude: float | None = None,
    longitude: float | None = None,
    site_type: str | None = None,
    verified_site: bool | None = None,
    verified_site_source: str | None = None,
    llm_classified: bool | None = None,
    llm_holdout: bool | None = None,
    test_batch_flag: bool | None = None,
) -> dict[str, Any]:
    """Build a Site__c update payload (only set fields)."""
    payload: dict[str, Any] = {}
    if latitude is not None:
        payload["Site_Latitude__c"] = latitude
    if longitude is not None:
        payload["Site_Longitude__c"] = longitude
    if site_type:
        payload["Site_Type__c"] = site_type
    if verified_site is not None:
        payload["Verified_Site__c"] = verified_site
    if verified_site_source:
        payload["Verified_Site_Source__c"] = verified_site_source
    if llm_classified is not None:
        payload["LLM_Classified__c"] = llm_classified
    if llm_holdout is not None:
        payload["LLM_Holdout__c"] = llm_holdout
    if test_batch_flag is not None:
        payload["Test_Batch_Flag__c"] = test_batch_flag
    return payload


def apply_queue_flags(
    payload: dict[str, Any],
    *,
    write_holdout: bool = True,
) -> dict[str, Any]:
    """Set LLM_Classified / LLM_Holdout from whether site enrichment fields are present.

    Successful enrichment: LLM_Classified=true, LLM_Holdout=false.
    Holdout / dequeue-only: LLM_Classified=false, LLM_Holdout=true.
    ``write_holdout=False`` (DB-only batch): LLM_Classified=true for every
    processed row (hits and misses). Hits also get site fields. Do not write
    LLM_Holdout.
    """
    out = dict(payload)
    is_enrich = is_enrichment_payload(out)
    if write_holdout:
        out["LLM_Classified__c"] = is_enrich
        out["LLM_Holdout__c"] = not is_enrich
    else:
        out["LLM_Classified__c"] = True
    return out


def _is_holdout_fallback_payload(payload: dict[str, Any] | None) -> bool:
    """True when this payload is the error/holdout dequeue (no site fields)."""
    if not payload:
        return False
    return (
        payload.get("LLM_Classified__c") is False
        and payload.get("LLM_Holdout__c") is True
        and "Site_Type__c" not in payload
        and "Site_Latitude__c" not in payload
    )


def update_site(
    client: SalesforceClient,
    record_id: str,
    payload: dict[str, Any],
    *,
    verbose: bool = False,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Update one Site__c row. Raises on API failure; caller should catch per-row.

    Raises QualifiedSiteRefusedError, sending nothing, when the live site is Qualified (Converted).
    """
    if not record_id:
        raise ValueError("Salesforce Id is required for update")
    if not payload:
        raise ValueError("Update payload is empty")
    if qualified_keys(client.sf, [record_id]):
        raise QualifiedSiteRefusedError()
    if verbose:
        logger.info("SF update %s payload=%s", record_id, payload)
    sobject = getattr(client.sf, OBJECT_NAME)
    if headers:
        result = sobject.update(record_id, payload, headers=headers)
    else:
        result = sobject.update(record_id, payload)
    # simple_salesforce returns HTTP status int on success for update.
    return {"id": record_id, "status": result, "success": True}


def build_row_payload(row: dict[str, Any], *, write_holdout: bool = True) -> dict[str, Any]:
    """Salesforce payload for one detail row: site fields, queue flags, attempt date.

    ``attempt_only`` rows (no decision to write) carry just the attempt date.
    """
    if to_bool(row.get("attempt_only")) is True:
        return stamp_attempted({}, row)
    return stamp_attempted(_decision_payload(row, write_holdout=write_holdout), row)


def _decision_payload(row: dict[str, Any], *, write_holdout: bool) -> dict[str, Any]:
    from enrichment.connectx_audit import (
        audit_holdout_payload,
        confirmed_owner_id,
        is_audit_holdout_row,
        is_unqualify_row,
        unqualify_payload,
    )

    if is_audit_holdout_row(row):
        return audit_holdout_payload(row)
    if is_unqualify_row(row):
        return unqualify_payload(row)
    payload = row.get("payload")
    if not isinstance(payload, dict):
        site_fields = build_update_payload(
            latitude=to_float(row.get("update_lat")),
            longitude=to_float(row.get("update_lng")),
            site_type=(row.get("update_site_type") or None) or None,
            verified_site=to_bool(row.get("update_verified_site")),
            verified_site_source=(row.get("update_verified_site_source") or None)
            or None,
        )
        payload = apply_queue_flags(site_fields, write_holdout=write_holdout)
        owner_id = confirmed_owner_id(row)
        if owner_id:
            payload["OwnerId"] = owner_id
        if to_bool(row.get("update_clear_holdout")) is True and is_enrichment_payload(payload):
            payload["LLM_Holdout__c"] = False
        return payload
    # Preserve explicit queue flags on prebuilt payloads; fill any gaps.
    payload = dict(payload)
    is_enrich = is_enrichment_payload(payload)
    if "LLM_Classified__c" not in payload:
        payload["LLM_Classified__c"] = True if not write_holdout else is_enrich
    if write_holdout and "LLM_Holdout__c" not in payload:
        payload["LLM_Holdout__c"] = not is_enrich
    if not write_holdout:
        payload.pop("LLM_Holdout__c", None)
    return payload


def _row_sf_id(row: dict[str, Any]) -> str:
    return str(row.get("Id") or row.get("sf_id") or "").strip()


def validate_row_payload(row: dict[str, Any], payload: dict[str, Any]) -> None:
    """Raise ValueError when a row must not write these site fields."""
    if not _row_sf_id(row):
        raise ValueError("Missing Salesforce Id")
    naip_site_type = str(row.get("naip_site_type") or "").strip().lower()
    payload_site_type = str(payload.get("Site_Type__c") or "").strip()
    db_skip = str(row.get("holdout_reason") or "").strip() == "skip_classify_db_hit"
    if is_enrichment_payload(payload) and naip_site_type not in {"tower", "rooftop"}:
        if not (db_skip and payload_site_type):
            raise ValueError(
                f"Salesforce updates require NAIP site_type=tower|rooftop; got "
                f"{naip_site_type or 'blank'}"
            )
    if not payload:
        raise ValueError("Empty update payload")


def _new_entry(sf_id: str, payload: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {
        "Id": sf_id,
        "success": False,
        "dry_run": dry_run,
        "error": "",
        "status": "",
        "payload": payload,
    }


def duplicate_flag_field() -> str | None:
    """Site__c checkbox ticked when a write hits a duplicate rule; DUPLICATE_FLAG_FIELD=0 turns it off."""
    text = env_str("DUPLICATE_FLAG_FIELD", "Potential_Duplicate__c")
    if text.lower() in {"0", "false", "no", "off", "none"}:
        return None
    return text


# Saves through duplicate-rule matches; sent only with the duplicate-flag retry.
ALLOW_DUPLICATES_HEADER = {"Sforce-Duplicate-Rule-Header": "allowSave=true"}


def _flags_duplicate(entry: dict[str, Any]) -> bool:
    """True when the failed write hit a duplicate rule and the flag is not yet sent."""
    field = duplicate_flag_field()
    return (
        field is not None
        and "DUPLICATES_DETECTED" in str(entry.get("error") or "")
        and field not in (entry.get("payload") or {})
    )


def _wants_holdout(entry: dict[str, Any], *, error_holdout: bool) -> bool:
    return (
        error_holdout
        and not _is_holdout_fallback_payload(entry["payload"])
        and not is_attempt_only_payload(entry["payload"])
    )


def _needs_error_fallback(
    entry: dict[str, Any], *, error_holdout: bool, dry_run: bool
) -> bool:
    """Retry a failed write: holdout dequeue, and/or tick the duplicate flag."""
    return (
        not dry_run
        and bool(entry["Id"])
        and not is_refusal(entry.get("error"))
        and (_wants_holdout(entry, error_holdout=error_holdout) or _flags_duplicate(entry))
    )


def _fallback_payload(entry: dict[str, Any], *, error_holdout: bool) -> dict[str, Any]:
    """Retry payload. A duplicate-rule block is not a data error: resend the
    original write plus the duplicate flag (saved through the rule). Any other
    failure retries with the holdout flags (when the mode dequeues failures)
    and the failed write's attempt date."""
    if _flags_duplicate(entry):
        return {**(entry.get("payload") or {}), duplicate_flag_field(): True}
    payload: dict[str, Any] = {}
    if _wants_holdout(entry, error_holdout=error_holdout):
        payload.update(APPLY_ERROR_HOLDOUT_PAYLOAD)
    field = attempted_field()
    if field and (entry.get("payload") or {}).get(field):
        payload[field] = entry["payload"][field]
    return payload


def _retry_headers(payload: dict[str, Any]) -> dict[str, str] | None:
    field = duplicate_flag_field()
    return ALLOW_DUPLICATES_HEADER if field and payload.get(field) is True else None


def _mark_fallback(
    entry: dict[str, Any],
    payload: dict[str, Any],
    fallback_error: str | None,
) -> None:
    """Record the outcome of the retry after a failed write."""
    original = entry["error"]
    entry["payload"] = payload
    if fallback_error is None:
        entry["success"] = True
        dequeued = payload.get("LLM_Holdout__c") is True
        if dequeued:
            entry["status"], what = "updated_holdout_after_error", "dequeued LLM_Holdout=true"
        elif _is_duplicate_flag_only(payload):
            entry["status"], what = "duplicate_flagged", "flagged potential duplicate"
        else:
            entry["status"], what = "updated_after_duplicate", "saved through the duplicate rule, flagged"
        entry["error"] = f"fallback after apply error: {original}"
        logger.warning("SF write failed for %s — %s: %s", entry["Id"], what, original)
    else:
        entry["status"] = "failed"
        entry["error"] = (
            f"holdout fallback also failed: {fallback_error} (original: {original})"
        )
        logger.warning("holdout fallback failed for %s: %s", entry["Id"], fallback_error)


def apply_one_update(
    client: SalesforceClient,
    row: dict[str, Any],
    *,
    dry_run: bool = False,
    verbose: bool = True,
    write_holdout: bool = True,
    error_holdout: bool = True,
) -> dict[str, Any]:
    """Update a single enrichment candidate row; never raises.

    Eligible tower/rooftop writes: LLM_Classified__c=true, LLM_Holdout__c=false.
    Holdouts (no site fields): LLM_Classified__c=false, LLM_Holdout__c=true so
    they leave the blank-Site_Type enrichment queue and are flagged as holdouts.
    ``write_holdout=False`` (DB-only): successful rows get LLM_Classified=true
    and no LLM_Holdout. Hits also get site type/coords.

    If the Salesforce write fails (duplicates, API errors), retries once with
    LLM_Classified=false + LLM_Holdout=true so the site still dequeues, unless
    ``error_holdout=False`` (rooftop NAIP confirm: leave the row unchanged).
    """
    from enrichment import progress

    sf_id = _row_sf_id(row)
    payload = build_row_payload(row, write_holdout=write_holdout)
    entry = _new_entry(sf_id, payload, dry_run=dry_run)
    try:
        validate_row_payload(row, payload)
        if dry_run:
            entry["success"] = True
            entry["status"] = "dry_run"
            if verbose:
                progress.result(_format_apply_result(payload, dry_run=True))
            return entry
        update_site(client, sf_id, payload, verbose=False)
        entry["success"] = True
        entry["status"] = "updated"
        if verbose:
            progress.result(_format_apply_result(payload, dry_run=False))
        return entry
    except Exception as exc:  # noqa: BLE001 — per-row resilience
        entry["error"] = str(exc)
        entry["status"] = "failed"
        if not _needs_error_fallback(entry, error_holdout=error_holdout, dry_run=dry_run):
            logger.warning("update failed for %s: %s", sf_id, exc)
            if verbose:
                progress.warn(f"SF update failed — continuing: {exc}")
            return entry
    retry = _fallback_payload(entry, error_holdout=error_holdout)
    try:
        update_site(client, sf_id, retry, verbose=False, headers=_retry_headers(retry))
        _mark_fallback(entry, retry, None)
        if verbose:
            progress.warn(f"SF write failed — {_format_apply_result(retry, dry_run=False)}")
    except Exception as fallback_exc:  # noqa: BLE001
        _mark_fallback(entry, retry, str(fallback_exc))
        if verbose:
            progress.warn(f"SF update failed — continuing: {entry['error']}")
    return entry


def _is_duplicate_flag_only(payload: dict[str, Any]) -> bool:
    """Duplicate-flag retry that left the queue flags alone (no holdout dequeue)."""
    field = duplicate_flag_field()
    return (
        field is not None
        and payload.get(field) is True
        and payload.get("LLM_Holdout__c") is not True
        and not is_enrichment_payload(payload)
    )


def status_from_entry(entry: dict[str, Any]) -> str:
    """detail-row ``sf_update_status`` for one apply result."""
    if entry.get("dry_run"):
        return "dry_run"
    if not entry.get("success"):
        return "failed"
    payload = entry.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    if is_attempt_only_payload(payload):
        return "stamped"
    if _is_duplicate_flag_only(payload):
        return "duplicate_flagged"
    if payload.get("Stage__c") == "Unqualified":
        return "unqualified"
    if is_enrichment_payload(payload):
        return "updated"
    if payload.get("LLM_Holdout__c") is True:
        return "dequeued"
    if payload.get("LLM_Classified__c"):
        return "classified_only"
    return "dequeued"


def _format_apply_result(
    payload: dict[str, Any],
    *,
    dry_run: bool,
    status: str = "",
) -> str:
    """Human-readable apply line: enrichment details, or holdout dequeue."""
    dry_prefix = "SF dry-run"
    dup_field = duplicate_flag_field()
    dup = " + Potential_Duplicate=true" if dup_field and payload.get(dup_field) is True else ""
    if status == "updated_holdout_after_error" or (
        dup and payload.get("LLM_Holdout__c") is True
    ):
        label = f"{dry_prefix} (not written)" if dry_run else "SF holdout"
        return f"{label} | apply error fallback | dequeued (LLM_Classified=false, LLM_Holdout=true){dup}"
    if _is_duplicate_flag_only(payload):
        label = f"{dry_prefix} (not written)" if dry_run else "SF written"
        return f"{label} | duplicate rule hit | Potential_Duplicate=true (queue flags unchanged)"
    if is_attempt_only_payload(payload):
        afield = attempted_field()
        attempt = payload.get(afield, "—") if afield else "—"
        label = f"{dry_prefix} (not written)" if dry_run else "SF attempt"
        return f"{label} | attempt date only (queue flags unchanged) | attempted={attempt}"
    if payload.get("Stage__c") == "Unqualified":
        label = f"{dry_prefix} (not written)" if dry_run else "SF written"
        return (
            f"{label} | Unqualified ({payload.get('Unqualified_Reason__c') or '—'}) | "
            f"owner={payload.get('OwnerId') or 'unchanged'}"
        )
    if not is_enrichment_payload(payload):
        if payload.get("LLM_Classified__c") and payload.get("LLM_Holdout__c") is not True:
            label = f"{dry_prefix} (not written)" if dry_run else "SF written"
            return f"{label} | LLM_Classified=true (no site type)"
        label = f"{dry_prefix} (not written)" if dry_run else "SF holdout"
        return f"{label} | dequeued (LLM_Classified=false, LLM_Holdout=true, no site fields written)"

    site_type = payload.get("Site_Type__c") or "—"
    verified = payload.get("Verified_Site_Source__c") or "—"
    lat = payload.get("Site_Latitude__c")
    lng = payload.get("Site_Longitude__c")
    coords = f"{lat}, {lng}" if lat is not None and lng is not None else "coords unchanged"
    classified = payload.get("LLM_Classified__c")
    holdout = payload.get("LLM_Holdout__c")
    afield = attempted_field()
    attempt = payload.get(afield, "—") if afield else "—"
    cls_str = f" | LLM_Classified={str(classified).lower()}" if classified is not None else ""
    hld_str = f" | LLM_Holdout={str(holdout).lower()}" if holdout is not None else ""
    label = f"{dry_prefix} (not written)" if dry_run else "SF written"
    return f"{label}{cls_str}{hld_str} | verified={verified} | type={site_type} | {coords} | attempted={attempt}"


# ---------------------------- sObject Collections ---------------------------

# Salesforce caps sObject Collections at 200 records per request.
COLLECTION_LIMIT = 200


def _collection_errors(result: dict[str, Any]) -> str:
    errors = result.get("errors") or []
    return "; ".join(
        f"{err.get('statusCode') or 'ERROR'}: {err.get('message') or ''}".strip()
        for err in errors
        if isinstance(err, dict)
    ) or "unknown Salesforce error"


def update_sites_collection(
    client: SalesforceClient,
    updates: Sequence[tuple[str, dict[str, Any]]],
    *,
    headers: dict[str, str] | None = None,
) -> list[str | None]:
    """PATCH up to 200 Site__c rows in one call. Per-row error text or None.

    ``allOrNone=false``: each record succeeds or fails independently. A Qualified
    (Converted) row is not sent and gets QUALIFIED_REFUSAL. Raises only when the whole
    request fails (transport / auth) or the Qualified lookup fails.
    """
    if not updates:
        return []
    if len(updates) > COLLECTION_LIMIT:
        raise ValueError(f"at most {COLLECTION_LIMIT} records per collection call")
    refused = qualified_keys(client.sf, [sf_id for sf_id, _ in updates])
    sent = [(sf_id, payload) for sf_id, payload in updates if site_key(sf_id) not in refused]
    outcomes: list[str | None] = []
    if sent:
        body = {
            "allOrNone": False,
            "records": [
                {"attributes": {"type": OBJECT_NAME}, "id": sf_id, **payload}
                for sf_id, payload in sent
            ],
        }
        kwargs = {"headers": headers} if headers else {}
        response = client.sf.restful("composite/sobjects", method="PATCH", json=body, **kwargs)
        if not isinstance(response, list) or len(response) != len(sent):
            raise RuntimeError(f"unexpected sObject Collections reply: {response!r}")
        outcomes = [
            None if (item or {}).get("success") else _collection_errors(item or {})
            for item in response
        ]
    sent_outcomes = iter(outcomes)
    return [
        QUALIFIED_REFUSAL if site_key(sf_id) in refused else next(sent_outcomes)
        for sf_id, _ in updates
    ]


def _send_updates(
    client: SalesforceClient,
    updates: Sequence[tuple[str, dict[str, Any]]],
    *,
    headers: dict[str, str] | None = None,
) -> list[str | None]:
    """One PATCH for a single row, sObject Collections for several."""
    if len(updates) == 1:
        sf_id, payload = updates[0]
        try:
            update_site(client, sf_id, payload, verbose=False, headers=headers)
            return [None]
        except Exception as exc:  # noqa: BLE001
            return [str(exc)]
    return update_sites_collection(client, updates, headers=headers)


def apply_updates_batch(
    client: SalesforceClient,
    rows: Iterable[dict[str, Any]],
    *,
    dry_run: bool = False,
    verbose: bool = True,
    write_holdout: bool = True,
    error_holdout: bool = True,
    chunk_size: int = COLLECTION_LIMIT,
) -> list[dict[str, Any]]:
    """Apply many rows with the same rules as ``apply_one_update``.

    Rows go out in sObject Collections chunks. Failed records get the same
    LLM_Holdout retry, also batched. If a whole collection call fails, that
    chunk falls back to row-by-row ``apply_one_update``.
    """
    from enrichment import progress

    rows_list = list(rows)
    chunk_size = max(1, min(COLLECTION_LIMIT, int(chunk_size)))
    entries: list[dict[str, Any]] = []
    for start in range(0, len(rows_list), chunk_size):
        chunk_entries: list[dict[str, Any]] = []
        prepared: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for row in rows_list[start : start + chunk_size]:
            payload = build_row_payload(row, write_holdout=write_holdout)
            entry = _new_entry(_row_sf_id(row), payload, dry_run=dry_run)
            try:
                validate_row_payload(row, payload)
            except ValueError as exc:
                entry["error"] = str(exc)
                entry["status"] = "failed"
            else:
                if dry_run:
                    entry["success"] = True
                    entry["status"] = "dry_run"
                else:
                    prepared.append((row, entry))
            chunk_entries.append(entry)
        entries.extend(chunk_entries)
        if dry_run:
            continue
        handled: set[int] = set()
        if prepared:
            try:
                errors = _send_updates(
                    client, [(entry["Id"], entry["payload"]) for _row, entry in prepared]
                )
            except Exception as exc:  # noqa: BLE001 — whole call failed
                logger.warning(
                    "sObject Collections call failed (%s); applying row by row", exc
                )
                for row, entry in prepared:
                    entry.update(
                        apply_one_update(
                            client,
                            row,
                            dry_run=False,
                            verbose=False,
                            write_holdout=write_holdout,
                            error_holdout=error_holdout,
                        )
                    )
                    handled.add(id(entry))
            else:
                for (_row, entry), error in zip(prepared, errors):
                    if error is None:
                        entry["success"] = True
                        entry["status"] = "updated"
                    else:
                        entry["error"] = error
                        entry["status"] = "failed"
        _fallback_failed(
            client,
            [entry for entry in chunk_entries if id(entry) not in handled],
            error_holdout=error_holdout,
        )
    for index, entry in enumerate(entries, start=1):
        entry["index"] = index
        if verbose:
            if entry.get("success"):
                progress.result(
                    f"{entry['Id']} | "
                    + _format_apply_result(
                        entry.get("payload") or {},
                        dry_run=dry_run,
                        status=str(entry.get("status") or ""),
                    )
                )
            else:
                progress.warn(
                    f"{entry['Id']} | SF update failed — continuing: "
                    f"{entry.get('error') or 'unknown'}"
                )
    return entries


def _fallback_failed(
    client: SalesforceClient,
    entries: list[dict[str, Any]],
    *,
    error_holdout: bool,
) -> None:
    """Retry every failed entry that qualifies: one batch per header set
    (duplicate-flag retries save through the duplicate rule)."""
    groups: dict[bool, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for entry in entries:
        if entry["status"] != "failed" or not _needs_error_fallback(
            entry, error_holdout=error_holdout, dry_run=False
        ):
            continue
        retry = _fallback_payload(entry, error_holdout=error_holdout)
        groups.setdefault(_retry_headers(retry) is not None, []).append((entry, retry))
    for allow_duplicates, batch in groups.items():
        headers = ALLOW_DUPLICATES_HEADER if allow_duplicates else None
        try:
            errors = _send_updates(
                client, [(entry["Id"], retry) for entry, retry in batch], headers=headers
            )
        except Exception as exc:  # noqa: BLE001
            errors = [str(exc)] * len(batch)
        for (entry, retry), error in zip(batch, errors):
            _mark_fallback(entry, retry, error)
