"""Pull not-worked ConnectX rooftops to the pool, and refill from the owed ledger."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from enrichment import reconcile_pull
from enrichment.constants import SITE_ACQ_TEAM_OWNER_ID as POOL
from enrichment.outputs import read_csv_rows, write_csv_rows
from enrichment.reconcile_pull import (
    PullCandidate,
    apply_pull,
    build_pull_query,
    rep_touched_ids,
    select_candidates,
)
from enrichment.reconcile_swaps import (
    Loss,
    Stock,
    filter_live,
    losses_from_pull_ledger,
    per_rep_summary,
    plan_swaps,
)

MATT = "0056O00000EpUOgQAN"
AUTO = "005Uq00000IiMk1IAF"
JEREMY = "005JEREMY0000001AA"
DARREN = "005DARREN0000001AA"


def _rec(sf_id, owner=JEREMY, name="Jeremy Scott", state="co", modified_by=MATT):
    return {"Id": sf_id, "Name": f"site {sf_id}", "OwnerId": owner, "Owner__c": name,
            "Site_State__c": state, "Site_Assignment_Date__c": "2026-09-22",
            "LastModifiedById": modified_by}


class _HistorySF:
    def __init__(self, history):
        self.history = history
        self.soql: list[str] = []
        self.patches: list[dict] = []

    def query_all(self, soql):
        self.soql.append(soql)
        return {"records": self.history}

    def restful(self, path, method, json):
        self.patches.append(json)
        return [{"success": r["id"] != "FAIL", "errors": [] if r["id"] != "FAIL"
                 else [{"statusCode": "X", "message": "nope"}]} for r in json["records"]]


class PullTests(unittest.TestCase):
    def test_query_targets_not_worked_rep_connectx_rooftops(self):
        soql = build_pull_query(assigned_on="2026-09-22", pool_owner_id=POOL)
        for clause in (
            "Site_Assignment_Date__c = 2026-09-22",
            "Carrier_Leasing_Source__c LIKE '%ConnectX%'",
            "LLM_Classified__c = true",
            "Site_Type__c = 'Rooftop'",
            "Stage__c = 'New/Unreviewed'",
            f"OwnerId != '{POOL}'",
            "Owner.Type = 'User'",
        ):
            self.assertIn(clause, soql)

    def test_rep_edits_keep_the_site_with_the_rep(self):
        recs = [_rec("A"), _rec("B", modified_by=JEREMY), _rec("C", modified_by=AUTO)]
        sf = _HistorySF([{"ParentId": "C", "CreatedById": JEREMY},
                         {"ParentId": "A", "CreatedById": AUTO}])
        touched = rep_touched_ids(sf, recs, assigned_on="2026-09-22",
                                  non_rep={MATT[:15], AUTO[:15]})
        self.assertEqual(touched, {"B", "C"})
        self.assertIn("CreatedDate > 2026-09-22T23:59:59-05:00", sf.soql[0])

    def test_select_skips_touched_pulled_other_reps_and_limit(self):
        recs = [_rec("A"), _rec("B"), _rec("C"), _rec("D", owner=DARREN, name="Darren Katz"),
                _rec("E")]
        out, kept = select_candidates(
            recs, touched={"B"}, already_pulled={"C"}, reps={"jeremy scott"}, limit=1
        )
        self.assertEqual([c.site_id for c in out], ["A"])
        self.assertEqual(out[0].state, "CO")
        self.assertEqual(
            dict(kept), {"rep_touched": 1, "already_pulled": 1, "other_rep": 1, "over_limit": 1}
        )

    def test_apply_moves_to_pool_and_records_failures(self):
        sf = _HistorySF([])
        cands = [PullCandidate("A", "a", JEREMY, "Jeremy Scott", "CO", "2026-09-22"),
                 PullCandidate("FAIL", "f", JEREMY, "Jeremy Scott", "CO", "2026-09-22")]
        rows = apply_pull(sf, cands, pool_owner_id=POOL)
        self.assertEqual(sf.patches[0]["records"][0],
                         {"attributes": {"type": "Site__c"}, "id": "A", "OwnerId": POOL})
        self.assertEqual([r["status"] for r in rows], ["applied", "failed"])
        self.assertEqual(rows[1]["error"], "X: nope")


class FillFromLedgerTests(unittest.TestCase):
    def _ledger(self):
        return [
            {"site_id": "J1", "rep_owner_id": JEREMY, "rep_name": "Jeremy Scott",
             "state": "CO", "status": "applied"},
            {"site_id": "J2", "rep_owner_id": JEREMY, "rep_name": "Jeremy Scott",
             "state": "CO", "status": "applied"},
            {"site_id": "J3", "rep_owner_id": JEREMY, "rep_name": "Jeremy Scott",
             "state": "NY", "status": "applied"},
            {"site_id": "D1", "rep_owner_id": DARREN, "rep_name": "Darren Katz",
             "state": "IL", "status": "applied"},
            {"site_id": "X", "rep_owner_id": DARREN, "rep_name": "Darren Katz",
             "state": "IL", "status": "failed"},
        ]

    def test_own_site_first_reserved_and_round_robin(self):
        losses = losses_from_pull_ledger(self._ledger())
        self.assertEqual([sw.lost_id for sw in losses], ["J1", "J2", "J3", "D1"])
        # J2 confirmed (own site), D1 confirmed, plus two pool rooftops.
        stock = [Stock("D1", "IL"), Stock("J2", "CO"), Stock("P_CO", "CO"), Stock("P_TX", "TX")]
        plan = plan_swaps(losses, stock)
        got = [(r["lost_id"], r["replacement_id"], r["match"]) for r in plan]
        # Round robin: J1, D1, J2, J3. J1 must not take J2 (reserved for its owner).
        self.assertEqual(
            got,
            [
                ("J1", "P_CO", "same_state"),
                ("D1", "D1", "own_site"),
                ("J2", "J2", "own_site"),
                ("J3", "P_TX", "any_state"),
            ],
        )

    def test_shortfall_is_shared_across_reps(self):
        losses = losses_from_pull_ledger(self._ledger())
        plan = plan_swaps(losses, [Stock("P1", "TX"), Stock("P2", "TX")])
        filled = {r["rep_name"] for r in plan if r["status"] == "planned"}
        self.assertEqual(filled, {"Jeremy Scott", "Darren Katz"})

    def test_pulled_loss_live_check_does_not_require_unqualified(self):
        class SF:
            def query_all(self, soql):
                if "FROM User" in soql:
                    return {"records": [{"Id": JEREMY}]}
                return {"records": [
                    {"Id": "J1", "OwnerId": POOL, "Stage__c": "New/Unreviewed"},
                    {"Id": "J2", "OwnerId": JEREMY, "Stage__c": "New/Unreviewed"},
                ]}

        losses = [Loss("J1", JEREMY, "Jeremy Scott", "CO", "pull"),
                  Loss("J2", JEREMY, "Jeremy Scott", "CO", "pull")]
        kept, _stock, notes = filter_live(SF(), losses, [], POOL)
        self.assertEqual([sw.lost_id for sw in kept], ["J1"])
        self.assertIn("back with the rep", notes[0])

    def test_per_rep_summary(self):
        owed = losses_from_pull_ledger(self._ledger())
        ledger = [{"rep_owner_id": JEREMY, "lost_id": "J1"}]
        plan = [{"rep_owner_id": JEREMY, "status": "planned"},
                {"rep_owner_id": DARREN, "status": "waiting"}]
        summary = per_rep_summary(owed, ledger, plan)
        self.assertEqual(summary["Jeremy Scott"],
                         {"owed": 3, "filled": 1, "planned": 1, "open": 1})
        self.assertEqual(summary["Darren Katz"],
                         {"owed": 1, "filled": 0, "planned": 0, "open": 1})


class BridgeStockTests(unittest.TestCase):
    def test_audit_stock_is_preferred_over_bridge(self):
        losses = [Loss("J1", JEREMY, "Jeremy Scott", "NY", "pull"),
                  Loss("J2", JEREMY, "Jeremy Scott", "NY", "pull")]
        stock = [Stock("A_TX", "TX"), Stock("B_NY", "NY", "bridge"), Stock("A_NY", "NY")]
        plan = plan_swaps(losses, stock)
        self.assertEqual(
            [(r["replacement_id"], r["stock_source"]) for r in plan],
            [("A_NY", "audit"), ("B_NY", "bridge")],
        )

    def test_bridge_stock_allows_its_stages_only(self):
        class SF:
            def query_all(self, soql):
                if "FROM User" in soql:
                    return {"records": []}
                return {"records": [
                    {"Id": "B_OV", "OwnerId": POOL, "Stage__c": "Outreach - Verified",
                     "Site_Type__c": "Rooftop"},
                    {"Id": "B_MKT", "OwnerId": POOL, "Stage__c": "Marketing",
                     "Site_Type__c": "Rooftop"},
                    {"Id": "A_OV", "OwnerId": POOL, "Stage__c": "Outreach - Verified",
                     "Site_Type__c": "Rooftop"},
                ]}

        stock = [Stock("B_OV", "NY", "bridge"), Stock("B_MKT", "NY", "bridge"),
                 Stock("A_OV", "NY")]
        _losses, kept, _notes = filter_live(SF(), [], stock, POOL)
        self.assertEqual([s.site_id for s in kept], ["B_OV"])


class _MainSF:
    """Salesforce stand-in for reconcile_pull.main(): the candidate query returns ``records``,
    the User lookup returns the non-rep users, nothing is Qualified, and PATCH refuses ``fail``."""

    def __init__(self, records, *, fail=()):
        self.records = records
        self.fail = set(fail)
        self.patches: list[dict] = []

    def query_all(self, soql):
        if soql.startswith("SELECT Id, Name, OwnerId"):
            return {"records": self.records}
        if "FROM User" in soql:
            return {"records": [{"Id": MATT}, {"Id": AUTO}]}
        return {"records": []}  # rep history, and the Qualified guard

    def restful(self, path, method, json):
        self.patches.append(json)
        results = []
        for rec in json["records"]:
            ok = rec["id"] not in self.fail
            results.append({"success": ok, "errors": [] if ok else [{"statusCode": "X", "message": "nope"}]})
        return results


class PullMainTests(unittest.TestCase):
    """main(): the plan file, the apply writes and the ledger, with Salesforce and .env stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        self.swaps = Path(self.data) / "swaps"

    def _main(self, sf, **env):
        # clear=True: a shell or .env value for the owner, reps or limits cannot change the run.
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SITE_ORCHESTRATOR_DATA": self.data, **env}, clear=True), \
                mock.patch.object(reconcile_pull, "load_dotenv"), \
                mock.patch("salesforce.sf_client.SalesforceClient", return_value=mock.Mock(sf=sf)), \
                contextlib.redirect_stdout(out):
            rc = reconcile_pull.main()
        return rc, out.getvalue()

    def _only(self, pattern):
        found = sorted(self.swaps.glob(pattern))
        self.assertEqual(len(found), 1, msg=pattern)
        return found[0]

    def test_dry_run_writes_the_plan_and_nothing_else(self):
        sf = _MainSF([_rec("A"), _rec("B")])
        rc, text = self._main(sf)
        self.assertEqual(rc, 0)
        self.assertIn("dry run", text)
        self.assertEqual(sf.patches, [])
        plan = self._only("*_pull_plan.csv")
        self.assertEqual(plan.read_text(encoding="utf-8").splitlines()[0],
                         ",".join(reconcile_pull.PULL_COLUMNS))
        self.assertEqual([(r["site_id"], r["status"]) for r in read_csv_rows(plan)],
                         [("A", "planned"), ("B", "planned")])
        self.assertFalse((self.swaps / reconcile_pull.PULL_LEDGER_CSV).exists())

    def test_apply_appends_to_the_ledger_once_and_skips_pulled_sites(self):
        # A was pulled on an earlier run; B moves to the pool; Salesforce refuses FAIL.
        ledger = self.swaps / reconcile_pull.PULL_LEDGER_CSV
        write_csv_rows(ledger, [{"pulled_at": "2026-12-01T09:00:00", "site_id": "A", "name": "site A",
                                 "rep_owner_id": JEREMY, "rep_name": "Jeremy Scott", "state": "CO",
                                 "assigned_on": "2026-09-22", "status": "applied", "error": ""}],
                       reconcile_pull.PULL_COLUMNS)
        sf = _MainSF([_rec("A"), _rec("B"), _rec("FAIL")], fail={"FAIL"})
        rc, text = self._main(sf, PULL_APPLY="1")
        self.assertEqual(rc, 1)
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], ["B", "FAIL"])
        self.assertEqual(sf.patches[0]["records"][0]["OwnerId"], POOL)
        rows = read_csv_rows(ledger)
        self.assertEqual([(r["site_id"], r["status"]) for r in rows],
                         [("A", "applied"), ("B", "applied"), ("FAIL", "failed")])
        self.assertEqual(rows[2]["error"], "X: nope")
        self.assertEqual(ledger.read_text(encoding="utf-8").count("pulled_at,"), 1)
        self.assertIn("pulled 1, failed 1", text)


if __name__ == "__main__":
    unittest.main()
