"""Qualified (Converted) is an opportunity: no run selects it and no write touches it.

Selection drops the stage unconditionally, and naming it in STAGES / LEAD_STAGES is
an error. Every Site__c PATCH checks the live Stage__c first and fails closed: if
that lookup errors, nothing is sent.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from enrichment.constants import QUALIFIED_STAGE

REFUSAL_PREFIX = "refused: "
QUALIFIED_REFUSAL = f"{REFUSAL_PREFIX}{QUALIFIED_STAGE} sites are never written"


class QualifiedSiteRefusedError(RuntimeError):
    """A write was held back because the live Site__c is Qualified (Converted)."""

    def __init__(self) -> None:
        super().__init__(QUALIFIED_REFUSAL)


def reject_qualified_stages(stages: Iterable[str]) -> None:
    """Raise ValueError if a run asks to select Qualified (Converted).

    Case-insensitive, because Salesforce string comparison in SOQL is case-insensitive.
    """
    if any(str(stage).strip().casefold() == QUALIFIED_STAGE.casefold() for stage in stages):
        raise ValueError(f"{QUALIFIED_STAGE} is never selected: remove it from STAGES / LEAD_STAGES")


def is_refusal(error: Any) -> bool:
    """True for a Qualified refusal. Such a write is never retried or held out."""
    return str(error or "").startswith(REFUSAL_PREFIX)


def site_key(sf_id: Any) -> str:
    """15-char Site__c Id, so the 15- and 18-char spellings of one record compare equal."""
    return str(sf_id or "").strip()[:15]


def qualified_keys(sf: Any, sf_ids: Iterable[Any]) -> set[str]:
    """site_key() of each Id whose live Stage__c is Qualified (Converted).

    ``sf`` is the simple_salesforce client. Raises when the lookup fails, so the
    caller sends no write it could not check.
    """
    ids = sorted({str(i).strip() for i in sf_ids if str(i or "").strip()})
    if not ids:
        return set()
    quoted = ", ".join("'" + i.replace("\\", "\\\\").replace("'", "\\'") + "'" for i in ids)
    soql = (
        f"SELECT Id, Stage__c FROM Site__c WHERE Id IN ({quoted}) "
        f"AND Stage__c = '{QUALIFIED_STAGE}'"
    )
    records = sf.query_all(soql)["records"]
    return {site_key(r["Id"]) for r in records if r.get("Stage__c") == QUALIFIED_STAGE}
