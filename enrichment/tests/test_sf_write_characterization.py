"""Characterization tests for Salesforce writes, reconcile planning and the CSV ledgers.

Each test pins a behavior a refactor could change silently: apply result labels,
the planned-only swap limit, duplicate-id ordering, run-spec skip sets, ledger
bytes, the audit keep mode, the bulk-insert switch and the token retry.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from enrichment import connectx_audit, mssql, outputs, reconcile_pull, reconcile_swaps, sf_ops
from enrichment.constants import SITE_ACQ_TEAM_OWNER_ID as POOL
from enrichment.reconcile_swaps import Loss, Stock

REP = "0056O00000EpUOgQAN"
JEREMY = "005JEREMY0000001AA"
HOLDOUT_OWNER = "005HOLDOUT00000AA"

# Golden bytes from the pre-refactor writers: one header, CRLF endings, extra keys dropped.
SWAP_LEDGER_BYTES = (
    b"swapped_at,source,lost_id,rep_owner_id,rep_name,lost_state,replacement_id,"
    b"replacement_state,stock_source,match,status,error\r\n"
    b"2026-12-16T10:00:00Z,audit,a0ZAAAAAAAAAAAAAAA,0056O00000EpUOgQAN,Rep A,CO,"
    b"a0ZBBBBBBBBBBBBBBB,CO,audit,same_state,applied,\r\n"
    b',,a0ZCCCCCCCCCCCCCCC,,,,,,,,failed,"REQUIRED_FIELD_MISSING: ""Site"", x"\r\n'
)
PULL_PLAN_BYTES = (
    b"pulled_at,site_id,name,rep_owner_id,rep_name,state,assigned_on,status,error\r\n"
    b",a0ZAAAAAAAAAAAAAAA,Tower Rd,,,,,planned,\r\n"
)


def _sfid(letter: str) -> str:
    """An 18-character Site__c Id; the same letter always gives the same 15-character prefix."""
    return "a0Z" + letter * 15


class QuerySitesByIdsTests(unittest.TestCase):
    def test_duplicate_ids_repeat_their_row_in_request_order(self):
        sf = mock.Mock()
        sf.query.return_value = {
            "done": True,
            "records": [{"Id": _sfid("A"), "attributes": {"type": "Site__c"}}, {"Id": _sfid("B")}],
        }
        got = sf_ops.query_sites_by_ids(SimpleNamespace(sf=sf), [_sfid("A"), _sfid("B"), _sfid("A"), " "])
        self.assertEqual([row["Id"] for row in got], [_sfid("A"), _sfid("B"), _sfid("A")])
        self.assertNotIn("attributes", got[0])


class ApplyResultLabelTests(unittest.TestCase):
    def test_result_line_names_the_would_be_write_on_a_dry_run(self):
        env = {
            "DUPLICATE_FLAG_FIELD": "Potential_Duplicate__c",
            "LLM_ATTEMPTED_FIELD": "LLM_Last_Attempted_Date__c",
        }
        cases = [
            (
                {"LLM_Classified__c": False, "LLM_Holdout__c": True},
                "updated_holdout_after_error",
                "SF holdout | apply error fallback | dequeued (LLM_Classified=false, LLM_Holdout=true)",
                "SF dry-run (not written) | apply error fallback | dequeued (LLM_Classified=false, LLM_Holdout=true)",
            ),
            (
                {"Potential_Duplicate__c": True, "LLM_Classified__c": True},
                "",
                "SF written | duplicate rule hit | Potential_Duplicate=true (queue flags unchanged)",
                "SF dry-run (not written) | duplicate rule hit | Potential_Duplicate=true (queue flags unchanged)",
            ),
            (
                {"LLM_Last_Attempted_Date__c": "2026-12-16T14:00:00Z"},
                "",
                "SF attempt | attempt date only (queue flags unchanged) | attempted=2026-12-16T14:00:00Z",
                "SF dry-run (not written) | attempt date only (queue flags unchanged) | attempted=2026-12-16T14:00:00Z",
            ),
            (
                {"Stage__c": "Unqualified", "Unqualified_Reason__c": "No Site/Decommissioned", "OwnerId": POOL},
                "",
                f"SF written | Unqualified (No Site/Decommissioned) | owner={POOL}",
                f"SF dry-run (not written) | Unqualified (No Site/Decommissioned) | owner={POOL}",
            ),
            (
                {"LLM_Classified__c": True},
                "",
                "SF written | LLM_Classified=true (no site type)",
                "SF dry-run (not written) | LLM_Classified=true (no site type)",
            ),
            (
                {"LLM_Classified__c": False, "LLM_Holdout__c": True},
                "",
                "SF holdout | dequeued (LLM_Classified=false, LLM_Holdout=true, no site fields written)",
                "SF dry-run (not written) | dequeued (LLM_Classified=false, LLM_Holdout=true, no site fields written)",
            ),
            (
                {
                    "Site_Type__c": "Monopole",
                    "Site_Latitude__c": 43.0,
                    "Site_Longitude__c": -89.0,
                    "Verified_Site__c": True,
                    "Verified_Site_Source__c": "FCC",
                    "LLM_Classified__c": True,
                    "LLM_Holdout__c": False,
                },
                "",
                "SF written | LLM_Classified=true | LLM_Holdout=false | verified=FCC | type=Monopole"
                " | 43.0, -89.0 | attempted=—",
                "SF dry-run (not written) | LLM_Classified=true | LLM_Holdout=false | verified=FCC"
                " | type=Monopole | 43.0, -89.0 | attempted=—",
            ),
        ]
        with mock.patch.dict(os.environ, env):
            for payload, status, live, dry in cases:
                with self.subTest(payload=payload):
                    got_live = sf_ops._format_apply_result(dict(payload), dry_run=False, status=status)
                    got_dry = sf_ops._format_apply_result(dict(payload), dry_run=True, status=status)
                    self.assertEqual(got_live, live)
                    self.assertEqual(got_dry, dry)


class PlanSwapsLimitTests(unittest.TestCase):
    def test_limit_counts_planned_rows_and_stops_before_the_next_loss(self):
        losses = [Loss("L1", REP, "A", "CO"), Loss("L2", JEREMY, "B", "CO"), Loss("L3", REP, "A", "CO")]
        stock = [Stock("S_CO1", "CO"), Stock("S_CO2", "CO")]

        def rows(limit=None):
            plan = reconcile_swaps.plan_swaps(losses, stock, limit=limit)
            return [(r["lost_id"], r["replacement_id"], r["status"], r["match"]) for r in plan]

        self.assertEqual(rows(1), [("L1", "S_CO1", "planned", "same_state")])
        self.assertEqual(
            rows(2),
            [("L1", "S_CO1", "planned", "same_state"), ("L2", "S_CO2", "planned", "same_state")],
        )
        self.assertEqual(
            rows(),
            [
                ("L1", "S_CO1", "planned", "same_state"),
                ("L2", "S_CO2", "planned", "same_state"),
                ("L3", "", "waiting", "no_stock"),
            ],
        )


class SelectCandidatesTests(unittest.TestCase):
    def test_already_pulled_matches_on_the_15_character_prefix(self):
        records = [
            {"Id": _sfid(letter), "Name": letter, "OwnerId": JEREMY, "Owner__c": "Jeremy Scott", "Site_State__c": "co"}
            for letter in "ABC"
        ]
        out, kept = reconcile_pull.select_candidates(
            records,
            touched={_sfid("C")[:15]},
            already_pulled={_sfid("A")[:15] + "ZZZ"},
        )
        self.assertEqual([c.site_id for c in out], [_sfid("B")])
        self.assertEqual(dict(kept), {"already_pulled": 1, "rep_touched": 1})


class SiteIdsFromRunsTests(unittest.TestCase):
    def test_skip_applied_and_stage_filter_over_the_listed_runs(self):
        bodies = {
            "2026-12-02_b": (
                "Id,Stage__c,sf_update_status\n"
                "A1,Outreach - Verified,updated\n"
                "A2,Outreach - Verified,failed\n"
                "A3,Outreach,updated\n"
            ),
            "2026-12-01_a": (
                "Id,Stage__c,sf_update_status\n"
                "A2,Outreach - Verified,\n"
                "A4,Outreach - Verified,updated\n"
                "A5,Outreach - Verified,\n"
                "A1,Outreach - Verified,\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, body in bodies.items():
                (root / name).mkdir()
                (root / name / "enrichment_detail.csv").write_text(body, encoding="utf-8")
            specs = list(bodies)

            def ids(**kwargs):
                return outputs.site_ids_from_run_specs(specs, runs_root=root, **kwargs)

            self.assertEqual(ids(), ["A1", "A2", "A4", "A5"])
            self.assertEqual(ids(skip_applied=True), ["A2", "A5"])
            self.assertEqual(ids(stages=["Outreach"]), ["A3"])
            self.assertEqual(ids(stages=[]), ["A1", "A2", "A3", "A4", "A5"])


class HoldoutIdsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs = Path(tmp.name) / "runs"
        (self.runs / "2026-12-02_run").mkdir(parents=True)
        (self.runs / "2026-12-02_run" / "holdout_rooftop_other.csv").write_text(
            "Id\nA9\nA1\n", encoding="utf-8"
        )
        self.first = Path(tmp.name) / "a.csv"
        self.second = Path(tmp.name) / "b.csv"
        self.first.write_text("Id,Name\nA1,x\nA2,y\nA1,z\n,blank\n", encoding="utf-8")
        self.second.write_text("sf_id,Id\nA3,\nA2,\n", encoding="utf-8")

    def ids(self, specs):
        return outputs.holdout_ids_from_run_specs(specs, runs_root=self.runs)

    def test_csv_files_and_run_dates_feed_one_deduplicated_list(self):
        self.assertEqual(self.ids([str(self.first), "2026-12-02"]), ["A1", "A2", "A9"])

    def test_absolute_csv_paths_need_no_run_folder(self):
        self.assertEqual(self.ids([str(self.first), str(self.second)]), ["A1", "A2", "A3"])
        self.assertEqual(self.ids([]), [])

    def test_unknown_run_names_raise_file_not_found(self):
        with self.assertRaisesRegex(FileNotFoundError, "Run folder not found"):
            self.ids(["2026-12-03_zzz"])
        with self.assertRaisesRegex(FileNotFoundError, r"No run folders matching 2026-12-03\*"):
            self.ids(["2026-12-03"])


class LedgerFileTests(unittest.TestCase):
    def test_swap_ledger_appends_under_one_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "swaps" / "swap_ledger.csv"
            first = [{
                "swapped_at": "2026-12-16T10:00:00Z",
                "lost_id": _sfid("A"),
                "rep_owner_id": REP,
                "rep_name": "Rep A",
                "lost_state": "CO",
                "source": "audit",
                "replacement_id": _sfid("B"),
                "replacement_state": "CO",
                "stock_source": "audit",
                "match": "same_state",
                "status": "applied",
                "error": "",
                "not_a_ledger_column": "dropped",
            }]
            second = [{"lost_id": _sfid("C"), "status": "failed", "error": 'REQUIRED_FIELD_MISSING: "Site", x'}]
            outputs.write_csv_rows(path, first, reconcile_swaps.LEDGER_COLUMNS, append=True)
            outputs.write_csv_rows(path, second, reconcile_swaps.LEDGER_COLUMNS, append=True)
            self.assertEqual(path.read_bytes(), SWAP_LEDGER_BYTES)

    def test_pull_plan_is_written_fresh_with_every_pull_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "swaps" / "pull_plan.csv"
            row = dict.fromkeys(reconcile_pull.PULL_COLUMNS, "")
            row.update(site_id=_sfid("A"), name="Tower Rd", status="planned")
            outputs.write_csv_rows(path, [row], reconcile_pull.PULL_COLUMNS)
            self.assertEqual(path.read_bytes(), PULL_PLAN_BYTES)

    def test_ledger_readers_accept_a_bom_and_a_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.csv"
            self.assertEqual(reconcile_pull.read_pull_ledger(path), [])
            self.assertEqual(reconcile_swaps.read_ledger(path), [])
            path.write_bytes(b"\xef\xbb\xbfsite_id,status\r\nA,applied\r\n")
            expected = [{"site_id": "A", "status": "applied"}]
            self.assertEqual(reconcile_pull.read_pull_ledger(path), expected)
            self.assertEqual(reconcile_swaps.read_ledger(path), expected)


class AuditKeepModeTests(unittest.TestCase):
    """AUDIT_HOLDOUT_OWNER=keep leaves unconfirmed rows in their book; another owner holds them out."""

    TODAY = date(2026, 12, 16)

    def stamp(self, row, owner):
        return connectx_audit.stamp_audit_verdict(dict(row), run_id="RUN", holdout_owner=owner, today=self.TODAY)

    def test_keep_leaves_an_unconfirmed_row_in_place(self):
        row = {"Id": _sfid("A"), "bucket": ""}
        expected = {**row, "audit_verdict": "inconclusive", "audit_reason": "no_nearmap_obliques"}
        for owner in ("keep", "KEEP"):
            with self.subTest(owner=owner):
                self.assertEqual(self.stamp(row, owner), expected)

    def test_another_owner_holds_an_unconfirmed_row_out(self):
        self.assertEqual(
            self.stamp({"Id": _sfid("A"), "bucket": ""}, HOLDOUT_OWNER),
            {
                "Id": _sfid("A"),
                "bucket": "audit_holdout",
                "update_owner_id": HOLDOUT_OWNER,
                "audit_verdict": "inconclusive",
                "audit_reason": "no_nearmap_obliques",
            },
        )

    def test_errored_rows_stay_queued_for_a_retry_under_either_owner(self):
        row = {"Id": _sfid("A"), "bucket": "", "error": "boom"}
        expected = {**row, "audit_verdict": "inconclusive", "audit_reason": "error"}
        for owner in ("keep", HOLDOUT_OWNER):
            with self.subTest(owner=owner):
                self.assertEqual(self.stamp(row, owner), expected)


TOKEN_ENV = {
    "AZURE_SQL_SERVER": "srv.example.test",
    "AZURE_SQL_DATABASE": "db1",
    "AZURE_SQL_ODBC_AUTHENTICATION": "",
    "AZURE_SQL_UID": "",
    "AZURE_SQL_PWD": "",
    "AZURE_SQL_WAKE_RETRIES": "1",
}


class _FakePyodbc:
    """Each connect() pops the next outcome: an exception is raised, anything else is returned."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[tuple] = []

    def connect(self, conn_str, timeout=None, attrs_before=None):
        self.calls.append((timeout, attrs_before[mssql.SQL_COPT_SS_ACCESS_TOKEN]))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TokenConnectTests(unittest.TestCase):
    def connect(self, outcomes, tokens=(b"first", b"second")):
        fake = _FakePyodbc(outcomes)
        with (
            mock.patch.dict(os.environ, TOKEN_ENV),
            mock.patch.dict(sys.modules, {"pyodbc": fake}),
            mock.patch.object(mssql, "_access_token_struct", side_effect=list(tokens)),
        ):
            try:
                return mssql.connect_mssql(), fake.calls
            except RuntimeError as exc:
                return exc, fake.calls

    def test_expired_token_is_refreshed_and_the_connect_retried_once(self):
        result, calls = self.connect([RuntimeError("token is expired"), "CONN"])
        self.assertEqual(result, "CONN")
        self.assertEqual(calls, [(30, b"first"), (30, b"second")])

    def test_a_second_expiry_is_raised_without_a_third_attempt(self):
        result, calls = self.connect([RuntimeError("token is expired"), RuntimeError("token is expired")])
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(str(result), "token is expired")
        self.assertEqual(len(calls), 2)

    def test_other_login_failures_are_raised_on_the_first_attempt(self):
        result, calls = self.connect([RuntimeError("login failed for user 'x'")], tokens=(b"first",))
        self.assertEqual(str(result), "login failed for user 'x'")
        self.assertEqual(calls, [(30, b"first")])


class _BulkCursor:
    """Accepts any SQL and returns no rows; records each executemany call."""

    def __init__(self):
        self.executemany_calls: list[tuple[str, list]] = []

    def execute(self, sql, *args):
        pass

    def executemany(self, sql, rows):
        self.executemany_calls.append((sql, list(rows)))

    def fetchall(self):
        return []


class _CursorWithoutSwitch(_BulkCursor):
    @property
    def fast_executemany(self):  # assignment raises AttributeError, as on a driver without the switch
        return False


class BulkInsertSwitchTests(unittest.TestCase):
    def test_fast_executemany_is_switched_on_when_the_driver_has_it(self):
        cursor = _BulkCursor()
        self.assertEqual(mssql._bulk_chunk(cursor, [], 100.0), ({}, {}, {}))
        self.assertIs(cursor.fast_executemany, True)
        self.assertEqual(len(cursor.executemany_calls), 1)
        sql, rows = cursor.executemany_calls[0]
        self.assertTrue(sql.startswith("INSERT INTO "))
        self.assertEqual(rows, [])

    def test_a_driver_without_the_switch_still_inserts(self):
        cursor = _CursorWithoutSwitch()
        self.assertEqual(mssql._bulk_chunk(cursor, [], 100.0), ({}, {}, {}))
        self.assertIs(cursor.fast_executemany, False)
        self.assertEqual(len(cursor.executemany_calls), 1)


if __name__ == "__main__":
    unittest.main()
