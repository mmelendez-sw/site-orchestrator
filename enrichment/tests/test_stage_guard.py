"""Qualified (Converted) is never selected and never written (enrichment/stage_guard.py)."""

from __future__ import annotations

import re
import unittest
from datetime import date
from types import SimpleNamespace

from enrichment.connectx_audit import build_connectx_audit_query
from enrichment.constants import QUALIFIED_STAGE
from enrichment.reconcile_pull import PullCandidate, apply_pull
from enrichment.reconcile_swaps import apply_plan
from enrichment.sf_ops import (
    apply_one_update,
    apply_updates_batch,
    build_blank_site_type_query,
    build_sites_by_ids_query,
    update_site,
    update_sites_collection,
)
from enrichment.stage_guard import (
    QUALIFIED_REFUSAL,
    QualifiedSiteRefusedError,
    is_refusal,
    qualified_keys,
    reject_qualified_stages,
    site_key,
)

QID = "a0ZUq000004BGxvMAG"  # Qualified (Converted)
WID = "a0ZUq000004AjVJMA0"  # fixture Id, not Qualified (each test sets its stage)
POOL = "0053l00000G05h9AAB"
REP = "0056O00000EpUOgQAN"
ALL_EXCLUDED = "'Working-Connected', 'Working - Connected', 'Qualified (Converted)', 'Unqualified'"


class _Sobject:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def update(self, record_id, payload, headers=None):
        self.calls.append((record_id, dict(payload)))
        return 204


class _SF:
    """Stands in for simple_salesforce: live stages by Id, a SOQL lookup, sObject and composite PATCH."""

    def __init__(self, stages=None, lookup_error=None):
        self.stages = dict(stages or {})
        self.lookup_error = lookup_error
        self.Site__c = _Sobject()
        self.soql: list[str] = []
        self.patches: list[dict] = []

    def query_all(self, soql):
        self.soql.append(soql)
        if self.lookup_error is not None:
            raise self.lookup_error
        wanted = {site_key(i) for i in re.findall(r"'([^']*)'", soql.split(") AND Stage__c")[0])}
        rows = [
            {"Id": sid, "Stage__c": stage}
            for sid, stage in self.stages.items()
            if stage == QUALIFIED_STAGE and site_key(sid) in wanted
        ]
        return {"records": rows}

    def restful(self, path, method="GET", json=None, headers=None, **_kwargs):
        self.patches.append(json)
        return [{"success": True, "errors": []} for _ in json["records"]]


def _client(sf):
    return SimpleNamespace(sf=sf)


def _row(sf_id):
    return {
        "Id": sf_id,
        "naip_site_type": "tower",
        "payload": {
            "Site_Latitude__c": 1.0,
            "Site_Longitude__c": 2.0,
            "Site_Type__c": "Monopole",
            "Verified_Site__c": True,
            "Verified_Site_Source__c": "FCC",
            "LLM_Classified__c": True,
        },
    }


class SelectionTests(unittest.TestCase):
    def test_naming_qualified_is_refused_whatever_the_spacing_or_case(self):
        for name in (f" {QUALIFIED_STAGE} ", QUALIFIED_STAGE.lower(), QUALIFIED_STAGE.upper()):
            with self.subTest(name=name), self.assertRaises(ValueError):
                reject_qualified_stages(["Outreach", name])

    def test_blank_site_query_refuses_a_qualified_override(self):
        with self.assertRaises(ValueError):
            build_blank_site_type_query(stages=(QUALIFIED_STAGE,))

    def test_blank_site_query_excludes_all_four_by_default(self):
        self.assertIn(f"Stage__c NOT IN ({ALL_EXCLUDED})", build_blank_site_type_query())

    def test_working_connected_and_unqualified_stay_selectable_by_name(self):
        soql = build_blank_site_type_query(stages=("Working - Connected", "Unqualified"))
        self.assertIn("Stage__c IN ('Working - Connected', 'Unqualified')", soql)
        self.assertIn("Stage__c NOT IN ('Working-Connected', 'Qualified (Converted)')", soql)

    def test_explicit_id_batches_still_leave_all_four_out(self):
        soql = build_sites_by_ids_query([QID, WID])
        self.assertIn(f"Stage__c NOT IN ({ALL_EXCLUDED})", soql)

    def test_connectx_audit_refuses_a_qualified_stage(self):
        with self.assertRaises(ValueError):
            build_connectx_audit_query(stages=[QUALIFIED_STAGE])


class LookupTests(unittest.TestCase):
    def test_no_ids_means_no_lookup(self):
        sf = _SF()
        self.assertEqual(qualified_keys(sf, []), set())
        self.assertEqual(sf.soql, [])

    def test_flags_only_qualified_sites_and_matches_15_char_ids(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE, WID: "Working - Connected"})
        self.assertEqual(qualified_keys(sf, [QID[:15], WID]), {site_key(QID)})
        self.assertIn("AND Stage__c = 'Qualified (Converted)'", sf.soql[0])

    def test_lookup_failure_propagates(self):
        sf = _SF(lookup_error=RuntimeError("salesforce down"))
        with self.assertRaises(RuntimeError):
            qualified_keys(sf, [QID])

    def test_quotes_in_ids_are_escaped(self):
        sf = _SF()
        qualified_keys(sf, ["a0Z'OR'1"])
        self.assertIn(r"'a0Z\'OR\'1'", sf.soql[0])

    def test_is_refusal_only_matches_the_refusal_text(self):
        self.assertTrue(is_refusal(QUALIFIED_REFUSAL))
        self.assertFalse(is_refusal("boom"))
        self.assertFalse(is_refusal(None))


class SfOpsWriteGuardTests(unittest.TestCase):
    def test_update_site_refuses_a_qualified_site_and_sends_nothing(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE})
        with self.assertRaises(QualifiedSiteRefusedError):
            update_site(_client(sf), QID, {"Site_Type__c": "Rooftop"})
        self.assertEqual(sf.Site__c.calls, [])

    def test_update_site_writes_a_working_connected_site(self):
        sf = _SF(stages={WID: "Working - Connected"})
        update_site(_client(sf), WID, {"Site_Type__c": "Rooftop"})
        self.assertEqual(sf.Site__c.calls, [(WID, {"Site_Type__c": "Rooftop"})])

    def test_collection_drops_qualified_rows_and_reports_them_in_place(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE, WID: "Working - Connected"})
        outcomes = update_sites_collection(_client(sf), [(QID, {"A": 1}), (WID, {"A": 2})])
        self.assertEqual(outcomes, [QUALIFIED_REFUSAL, None])
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], [WID])

    def test_collection_of_only_qualified_rows_sends_no_patch(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE})
        self.assertEqual(update_sites_collection(_client(sf), [(QID, {"A": 1})]), [QUALIFIED_REFUSAL])
        self.assertEqual(sf.patches, [])

    def test_collection_fails_closed_when_the_lookup_fails(self):
        sf = _SF(lookup_error=RuntimeError("salesforce down"))
        with self.assertRaises(RuntimeError):
            update_sites_collection(_client(sf), [(WID, {"A": 1})])
        self.assertEqual(sf.patches, [])

    def test_single_row_for_a_qualified_site_gets_no_holdout_retry(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE})
        entry = apply_one_update(_client(sf), _row(QID), dry_run=False, verbose=False)
        self.assertFalse(entry["success"])
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["error"], QUALIFIED_REFUSAL)
        self.assertEqual(sf.Site__c.calls, [])

    def test_batch_refuses_the_qualified_row_and_writes_the_rest(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE, WID: "Working - Connected"})
        entries = apply_updates_batch(_client(sf), [_row(QID), _row(WID)], verbose=False)
        self.assertEqual(entries[0]["status"], "failed")
        self.assertEqual(entries[0]["error"], QUALIFIED_REFUSAL)
        self.assertTrue(entries[1]["success"])
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], [WID])


class ReconcileWriteGuardTests(unittest.TestCase):
    def test_pull_never_moves_a_qualified_site_to_the_pool(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE, WID: "New/Unreviewed"})
        cands = [
            PullCandidate(QID, "qualified", REP, "Rep", "NY", "2026-09-22"),
            PullCandidate(WID, "new", REP, "Rep", "NY", "2026-09-22"),
        ]
        rows = apply_pull(sf, cands, pool_owner_id=POOL)
        by_site = {r["site_id"]: r for r in rows}
        self.assertEqual(by_site[QID]["status"], "failed")
        self.assertEqual(by_site[QID]["error"], QUALIFIED_REFUSAL)
        self.assertEqual(by_site[WID]["status"], "applied")
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], [WID])

    def test_swap_never_assigns_a_qualified_replacement(self):
        sf = _SF(stages={QID: QUALIFIED_STAGE})
        plan = [
            {"status": "planned", "replacement_id": QID, "rep_owner_id": REP},
            {"status": "planned", "replacement_id": WID, "rep_owner_id": REP},
        ]
        apply_plan(sf, plan, today=date(2026, 12, 16))
        self.assertEqual((plan[0]["status"], plan[0]["error"]), ("failed", QUALIFIED_REFUSAL))
        self.assertEqual(plan[1]["status"], "applied")
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], [WID])


if __name__ == "__main__":
    unittest.main()
