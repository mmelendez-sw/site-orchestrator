"""Hot swap: losses, verified pool stock, matching, live checks, and the write."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from enrichment import reconcile_pull, reconcile_swaps
from enrichment.constants import SITE_ACQ_TEAM_OWNER_ID as POOL
from enrichment.outputs import read_csv_rows, write_csv_rows
from enrichment.reconcile_swaps import (
    Loss,
    Stock,
    apply_plan,
    collect_losses,
    collect_stock,
    filter_live,
    plan_swaps,
)

REP = "005REP000000001AAA"
RUN = Path("2026-10-08_010000_connectx_audit")


def _row(**kw) -> tuple[Path, bool, dict]:
    live = kw.pop("live", True)
    return RUN, live, kw


class CollectTests(unittest.TestCase):
    def test_losses_are_rep_sites_the_audit_unqualified(self):
        rows = [
            _row(Id="L1", OwnerId=REP, Owner__c="Jeremy Scott", Site_State__c="co",
                 audit_verdict="no_asset", sf_update_status="unqualified"),
            _row(Id="POOLNA", OwnerId=POOL, audit_verdict="no_asset",
                 sf_update_status="unqualified"),
            _row(Id="DRY", OwnerId=REP, audit_verdict="no_asset",
                 sf_update_status="unqualified", live=False),
            _row(Id="FAILED", OwnerId=REP, audit_verdict="no_asset", sf_update_status="failed"),
            _row(Id="OLD", Owner__c="Jeremy Scott", audit_verdict="no_asset",
                 sf_update_status="unqualified"),  # no OwnerId recorded
        ]
        self.assertEqual(
            collect_losses(rows, POOL),
            [Loss("L1", REP, "Jeremy Scott", "CO")],
        )

    def test_stock_is_pool_rooftops_confirmed_and_not_handed_out(self):
        rows = [
            _row(Id="S1", OwnerId=POOL, Site_State__c="NY", audit_verdict="confirmed",
                 update_site_type="Rooftop", sf_update_status="updated"),
            _row(Id="S2", Owner__c="Site Acquisition Team", Site_State__c="IL",
                 audit_verdict="confirmed", update_site_type="Rooftop",
                 sf_update_status="updated"),  # older run without OwnerId
            _row(Id="TOWER", OwnerId=POOL, audit_verdict="confirmed",
                 update_site_type="Monopole", sf_update_status="updated"),
            _row(Id="GIVEN", OwnerId=POOL, audit_verdict="confirmed", update_site_type="Rooftop",
                 sf_update_status="updated", update_owner_id=REP),
            _row(Id="REPS", OwnerId=REP, audit_verdict="confirmed", update_site_type="Rooftop",
                 sf_update_status="updated"),
        ]
        self.assertEqual(collect_stock(rows, POOL), [Stock("S1", "NY"), Stock("S2", "IL")])


class PlanTests(unittest.TestCase):
    def test_same_state_first_then_any_then_waiting(self):
        losses = [Loss("L1", REP, "A", "CO"), Loss("L2", REP, "A", "TX"), Loss("L3", REP, "A", "CO")]
        stock = [Stock("S_NY", "NY"), Stock("S_CO", "CO")]
        plan = plan_swaps(losses, stock)
        self.assertEqual(
            [(r["lost_id"], r["replacement_id"], r["match"], r["status"]) for r in plan],
            [
                ("L1", "S_CO", "same_state", "planned"),
                ("L2", "S_NY", "any_state", "planned"),
                ("L3", "", "no_stock", "waiting"),
            ],
        )

    def test_ledger_and_limit(self):
        losses = [Loss("L1", REP, "A", "CO"), Loss("L2", REP, "A", "CO")]
        stock = [Stock("S1", "CO"), Stock("S2", "CO")]
        plan = plan_swaps(losses, stock, used_losses={"L1"}, used_stock={"S1"})
        self.assertEqual([(r["lost_id"], r["replacement_id"]) for r in plan], [("L2", "S2")])
        self.assertEqual(len(plan_swaps(losses, stock, limit=1)), 1)


class _FakeSF:
    def __init__(self, sites: dict, active: set[str]):
        self.sites = sites
        self.active = active
        self.patches: list[dict] = []

    def query_all(self, soql):
        ids = [p.strip(" '") for p in soql.split("IN (")[1].rstrip(")").split(",")]
        if "FROM User" in soql:
            return {"records": [{"Id": i} for i in ids if i in self.active]}
        return {"records": [dict(self.sites[i], Id=i) for i in ids if i in self.sites]}

    def restful(self, path, method, json):
        self.patches.append(json)
        return [{"success": True} for _ in json["records"]]


class LiveCheckTests(unittest.TestCase):
    def test_filter_live_drops_stale_losses_and_stock(self):
        sf = _FakeSF(
            {
                "L_OK": {"OwnerId": "0056O00000EpUOgQAN", "Stage__c": "Unqualified"},
                "L_BACK": {"OwnerId": REP, "Stage__c": "Unqualified"},
                "L_REOPENED": {"OwnerId": POOL, "Stage__c": "New/Unreviewed"},
                "S_OK": {"OwnerId": POOL, "Stage__c": "New/Unreviewed", "Site_Type__c": "Rooftop"},
                "S_TAKEN": {"OwnerId": REP, "Stage__c": "New/Unreviewed", "Site_Type__c": "Rooftop"},
                "S_WORKED": {"OwnerId": POOL, "Stage__c": "Outreach", "Site_Type__c": "Rooftop"},
            },
            active={REP},
        )
        losses = [Loss(i, REP, "A", "CO") for i in ("L_OK", "L_BACK", "L_REOPENED")]
        losses.append(Loss("L_INACTIVE", "005GONE", "B", "CO"))
        sf.sites["L_INACTIVE"] = {"OwnerId": POOL, "Stage__c": "Unqualified"}
        stock = [Stock(i, "CO") for i in ("S_OK", "S_TAKEN", "S_WORKED")]
        kept_losses, kept_stock, notes = filter_live(sf, losses, stock, POOL)
        self.assertEqual([sw.lost_id for sw in kept_losses], ["L_OK"])
        self.assertEqual([s.site_id for s in kept_stock], ["S_OK"])
        self.assertEqual(len(notes), 5)

    def test_apply_writes_owner_and_assignment_date(self):
        sf = _FakeSF({}, set())
        plan = plan_swaps([Loss("L1", REP, "A", "CO")], [Stock("S1", "CO")])
        apply_plan(sf, plan, today=date(2026, 10, 8))
        (body,) = sf.patches
        self.assertEqual(
            body["records"],
            [{"attributes": {"type": "Site__c"}, "id": "S1", "OwnerId": REP,
              "Site_Assignment_Date__c": "2026-10-08"}],
        )
        self.assertEqual(plan[0]["status"], "applied")


class _SwapMainSF:
    """Salesforce stand-in for reconcile_swaps.main(): live owner/stage/type by Id, the
    active-user check, no Qualified sites, and a PATCH that refuses the ``fail`` ids."""

    def __init__(self, sites, *, active, fail=()):
        self.sites = sites
        self.active = set(active)
        self.fail = set(fail)
        self.patches: list[dict] = []

    def query_all(self, soql):
        ids = [p.strip().strip("'") for p in soql.split("IN (", 1)[1].split(")", 1)[0].split(",")]
        if "FROM User" in soql:
            return {"records": [{"Id": i} for i in ids if i in self.active]}
        if "AND Stage__c" in soql:  # the Qualified guard
            return {"records": []}
        return {"records": [dict(self.sites[i], Id=i) for i in ids if i in self.sites]}

    def restful(self, path, method, json):
        self.patches.append(json)
        results = []
        for rec in json["records"]:
            ok = rec["id"] not in self.fail
            results.append({"success": ok, "errors": [] if ok else [{"statusCode": "X", "message": "nope"}]})
        return results


SWAP_SITES = {
    "L1": {"OwnerId": POOL, "Stage__c": "New/Unreviewed"},
    "L2": {"OwnerId": POOL, "Stage__c": "New/Unreviewed"},
    "S1": {"OwnerId": POOL, "Stage__c": "New/Unreviewed", "Site_Type__c": "Rooftop"},
    "S2": {"OwnerId": POOL, "Stage__c": "New/Unreviewed", "Site_Type__c": "Rooftop"},
}
STOCK_ROWS = [
    _row(Id="S1", OwnerId=POOL, Site_State__c="co", audit_verdict="confirmed",
         update_site_type="Rooftop", sf_update_status="updated"),
    _row(Id="S2", OwnerId=POOL, Site_State__c="ny", audit_verdict="confirmed",
         update_site_type="Rooftop", sf_update_status="updated"),
]


class SwapMainTests(unittest.TestCase):
    """main(): owed slots from the pull ledger, stock from a stubbed audit, writes to a fake Salesforce."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        self.swaps = Path(self.data) / "swaps"
        # Two sites a pull moved to the pool, both owed back to the same rep.
        write_csv_rows(self.swaps / reconcile_pull.PULL_LEDGER_CSV, [
            {"site_id": "L1", "rep_owner_id": REP, "rep_name": "Jeremy Scott", "state": "CO", "status": "applied"},
            {"site_id": "L2", "rep_owner_id": REP, "rep_name": "Jeremy Scott", "state": "NY", "status": "applied"},
        ], reconcile_pull.PULL_COLUMNS)

    def _main(self, sf, **env):
        # clear=True: a shell or .env value for the owner, reps or bridge cannot change the run.
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SITE_ORCHESTRATOR_DATA": self.data, **env}, clear=True), \
                mock.patch.object(reconcile_swaps, "load_dotenv"), \
                mock.patch.object(reconcile_swaps, "iter_audit_rows", return_value=STOCK_ROWS), \
                mock.patch("salesforce.sf_client.SalesforceClient", return_value=mock.Mock(sf=sf)), \
                contextlib.redirect_stdout(out):
            rc = reconcile_swaps.main()
        return rc, out.getvalue()

    def _only(self, pattern):
        found = sorted(self.swaps.glob(pattern))
        self.assertEqual(len(found), 1, msg=pattern)
        return found[0]

    def test_dry_run_writes_only_the_plan(self):
        sf = _SwapMainSF(SWAP_SITES, active=[REP])
        rc, text = self._main(sf)
        self.assertEqual(rc, 0)
        self.assertIn("dry run", text)
        self.assertEqual(sf.patches, [])
        plan = read_csv_rows(self._only("*_swap_plan.csv"))
        self.assertEqual([(r["lost_id"], r["replacement_id"], r["status"]) for r in plan],
                         [("L1", "S1", "planned"), ("L2", "S2", "planned")])
        self.assertFalse((self.swaps / reconcile_swaps.LEDGER_CSV).exists())

    def test_apply_appends_fills_once_and_reports_refusals(self):
        # An earlier fill is already in the ledger; Salesforce refuses S2.
        write_csv_rows(self.swaps / reconcile_swaps.LEDGER_CSV, [
            {"swapped_at": "2026-10-01T09:00:00", "source": "pull", "lost_id": "OLD",
             "rep_owner_id": REP, "rep_name": "Jeremy Scott", "lost_state": "CO",
             "replacement_id": "OLDSTOCK", "replacement_state": "CO", "stock_source": "audit",
             "match": "same_state", "status": "applied", "error": ""},
        ], reconcile_swaps.LEDGER_COLUMNS)
        sf = _SwapMainSF(SWAP_SITES, active=[REP], fail={"S2"})
        rc, text = self._main(sf, SWAP_APPLY="1")
        self.assertEqual(rc, 1)
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], ["S1", "S2"])
        self.assertEqual(sf.patches[0]["records"][0]["OwnerId"], REP)
        ledger = self.swaps / reconcile_swaps.LEDGER_CSV
        rows = read_csv_rows(ledger)
        self.assertEqual([(r["lost_id"], r["replacement_id"], r["status"]) for r in rows],
                         [("OLD", "OLDSTOCK", "applied"), ("L1", "S1", "applied"), ("L2", "S2", "failed")])
        self.assertEqual(rows[2]["error"], "X: nope")
        self.assertEqual(ledger.read_text(encoding="utf-8").count("swapped_at,"), 1)
        self.assertIn("applied 1, failed 1", text)
        # The plan file records the outcome each row reached.
        plan = read_csv_rows(self._only("*_swap_plan.csv"))
        self.assertEqual([r["status"] for r in plan], ["applied", "failed"])


if __name__ == "__main__":
    unittest.main()
