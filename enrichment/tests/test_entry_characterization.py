"""Characterization of the python -m enrichment env wiring (offline: fake Salesforce and pipeline)."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import enrichment.__main__ as entry

# Every knob main() reads, cleared before each run so the developer's shell cannot leak in.
ENV_KNOBS = (
    "APPLY", "VERBOSE", "DEQUEUE_HOLDOUTS", "DB_ONLY", "SKIP_CLASSIFY", "LIMIT", "OFFSET", "QUEUE_OFFSET",
    "STATES", "STAGES", "LEAD_STAGES", "IDS", "RUN_DIR", "APPLY_EXISTING", "LLM_CLASSIFIED", "OWNERS",
    "OWNERS_EXCLUDE", "SITE_TYPE", "METRO_CLASSIFICATION", "CARRIER_LIKE", "RERUN_SITES_FROM",
    "RERUN_HOLDOUTS_FROM", "RERUN_SKIP_APPLIED", "REUSE_CHIPS_FROM", "SKIP_FROM",
)


class EntryCharacterization(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        self.sf_class = mock.MagicMock(name="SalesforceClient")
        self.run = mock.MagicMock(name="run_enrichment", return_value={"apply": {"failed": 0}})
        self.paused = mock.MagicMock(name="apply_paused_run", return_value={"apply": {"failed": 0}})

    def _main(self, env=None):
        base = {k: v for k, v in os.environ.items() if k not in ENV_KNOBS}
        base.update({"SITE_ORCHESTRATOR_DATA": self.data, **(env or {})})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, base, clear=True), \
                mock.patch.object(entry, "SalesforceClient", self.sf_class), \
                mock.patch.object(entry, "run_enrichment", self.run), \
                mock.patch.object(entry, "apply_paused_run", self.paused), \
                mock.patch.object(entry, "default_run_dir", return_value=Path("runs/fixed")), \
                contextlib.redirect_stdout(buf):
            rc = entry.main()
        return rc, buf.getvalue()

    def test_defaults_reach_run_enrichment(self):
        rc, text = self._main()
        self.assertEqual(rc, 0)
        self.run.assert_called_once()
        kw = self.run.call_args.kwargs
        self.assertEqual(
            {k: kw[k] for k in ("apply", "db_only", "dequeue_holdouts", "verbose", "llm_classified",
                                "limit", "offset", "run_dir")},
            {"apply": True, "db_only": False, "dequeue_holdouts": True, "verbose": False,
             "llm_classified": False, "limit": None, "offset": 0, "run_dir": Path("runs/fixed")},
        )
        self.assertIn("queue LIMIT: none", text)
        self.assertIn("=== AUTHENTICATE SALESFORCE ===", text)

    def test_db_only_turns_off_the_default_holdout_dequeue(self):
        _rc, text = self._main({"DB_ONLY": "1"})
        kw = self.run.call_args.kwargs
        self.assertTrue(kw["db_only"])
        self.assertFalse(kw["dequeue_holdouts"])
        self.assertIn("DB_ONLY=1", text)

    def test_skip_classify_is_an_alias_of_db_only(self):
        self._main({"SKIP_CLASSIFY": "yes"})
        self.assertTrue(self.run.call_args.kwargs["db_only"])

    def test_explicit_dequeue_flag_beats_the_db_only_default(self):
        self._main({"DB_ONLY": "1", "DEQUEUE_HOLDOUTS": "1"})
        self.assertTrue(self.run.call_args.kwargs["dequeue_holdouts"])

    def test_truthy_parsing_for_apply_verbose_dequeue_and_llm_flags(self):
        self._main({"APPLY": "0", "VERBOSE": "TRUE", "DEQUEUE_HOLDOUTS": "no", "LLM_CLASSIFIED": "yes"})
        kw = self.run.call_args.kwargs
        self.assertEqual((kw["apply"], kw["verbose"], kw["dequeue_holdouts"], kw["llm_classified"]),
                         (False, True, False, True))

    def test_scope_lists_limit_and_offset_are_parsed(self):
        self._main({"LIMIT": "25", "OFFSET": "3", "STAGES": "Outreach - Verified, New/Unreviewed",
                    "STATES": "tx,ca", "IDS": "A1, A2", "OWNERS": "Site Acquisition Team"})
        kw = self.run.call_args.kwargs
        self.assertEqual((kw["limit"], kw["offset"]), (25, 3))
        self.assertEqual(kw["stages"], ["Outreach - Verified", "New/Unreviewed"])
        self.assertEqual(kw["states"], ["TX", "CA"])
        self.assertEqual(kw["site_ids"], ["A1", "A2"])
        self.assertEqual(kw["owners"], ["Site Acquisition Team"])

    def test_qualified_stage_is_refused_before_salesforce_is_touched(self):
        for env in ({"STAGES": "Outreach - Verified,Qualified (Converted)"}, {"LEAD_STAGES": "qualified (converted)"}):
            with self.subTest(env=env), self.assertRaises(SystemExit) as cm:
                self._main(env)
            self.assertIn("Qualified (Converted) is never selected", str(cm.exception))
        self.sf_class.assert_not_called()
        self.run.assert_not_called()

    def test_apply_existing_routes_to_paused_run_with_the_same_flags(self):
        rc, _text = self._main({"APPLY_EXISTING": "1", "RUN_DIR": "runs/paused", "APPLY": "1",
                                "VERBOSE": "1", "DEQUEUE_HOLDOUTS": "0", "LIMIT": "5"})
        self.assertEqual(rc, 0)
        self.run.assert_not_called()
        kw = self.paused.call_args.kwargs
        self.assertEqual(kw["run_dir"], Path("runs/paused"))
        self.assertEqual({k: kw[k] for k in ("apply", "db_only", "dequeue_holdouts", "verbose", "max_sites")},
                         {"apply": True, "db_only": False, "dequeue_holdouts": False, "verbose": True,
                          "max_sites": 5})

    def test_apply_existing_without_run_dir_exits(self):
        with self.assertRaises(SystemExit) as cm:
            self._main({"APPLY_EXISTING": "1"})
        self.assertIn("APPLY_EXISTING=1 requires RUN_DIR", str(cm.exception))
        self.paused.assert_not_called()

    def test_failed_applies_exit_2(self):
        self.paused.return_value = {"apply": {"failed": 1}}
        rc, _text = self._main({"APPLY_EXISTING": "1", "RUN_DIR": "runs/paused"})
        self.assertEqual(rc, 2)

    def test_failed_site_writes_in_a_normal_run_exit_2(self):
        self.run.return_value = {"apply": {"failed": 3}}
        rc, _text = self._main()
        self.assertEqual(rc, 2)

    def test_summary_without_apply_block_exits_0(self):
        self.run.return_value = {}
        rc, _text = self._main()
        self.assertEqual(rc, 0)

    def test_rerun_sites_from_skips_applied_and_passes_the_data_runs_root(self):
        calls = []

        def fake_site_ids(specs, *, runs_root, skip_applied=False, stages=None):
            calls.append((tuple(specs), Path(runs_root), skip_applied))
            return ["B"] if skip_applied else ["A", "B"]

        with mock.patch.object(entry, "site_ids_from_run_specs", side_effect=fake_site_ids), \
                mock.patch.object(entry, "resolve_reuse_chips_dirs", return_value=["chips"]) as resolve:
            _rc, text = self._main({"RERUN_SITES_FROM": "2026-10-01"})
        runs_root = Path(self.data) / "runs"
        self.assertEqual(calls, [(("2026-10-01",), runs_root, True), (("2026-10-01",), runs_root, False)])
        self.assertIn("rerun sites from 2026-10-01: 1 id(s) (1 already applied, skipped)", text)
        kw = self.run.call_args.kwargs
        self.assertEqual(kw["site_ids"], ["B"])
        resolve.assert_called_once_with(["2026-10-01"], runs_root=runs_root)
        self.assertEqual(kw["reuse_chips_dirs"], ["chips"])

    def test_rerun_holdouts_from_adds_holdout_ids_and_dedupes_against_ids(self):
        calls = []

        def fake_holdout_ids(specs, *, runs_root):
            calls.append((tuple(specs), Path(runs_root)))
            return ["H1", "H2"]

        with mock.patch.object(entry, "holdout_ids_from_run_specs", side_effect=fake_holdout_ids), \
                mock.patch.object(entry, "resolve_reuse_chips_dirs", return_value=["chips"]) as resolve:
            _rc, text = self._main({"RERUN_HOLDOUTS_FROM": "2026-10-01", "IDS": "A, H1"})
        runs_root = Path(self.data) / "runs"
        self.assertEqual(calls, [(("2026-10-01",), runs_root)])
        self.assertIn("rerun holdouts from 2026-10-01: 2 id(s)", text)
        kw = self.run.call_args.kwargs
        self.assertEqual(kw["site_ids"], ["A", "H1", "H2"])
        resolve.assert_called_once_with(["2026-10-01"], runs_root=runs_root)


class SkipIdsCharacterization(unittest.TestCase):
    def test_no_specs_skip_nothing(self):
        self.assertEqual(entry.skip_ids_from_specs(None), [])
        self.assertEqual(entry.skip_ids_from_specs([]), [])

    def test_sql_spec_reads_processed_ids_sorted_and_never_scans_run_folders(self):
        with mock.patch("enrichment.metrics_store.processed_ids", return_value={"B", "A"}), \
                mock.patch.object(entry, "site_ids_from_run_specs") as from_runs:
            self.assertEqual(entry.skip_ids_from_specs(["SQL"]), ["A", "B"])
        from_runs.assert_not_called()

    def test_run_specs_read_with_no_stage_filter_then_sql_ids_appended_deduped(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"SITE_ORCHESTRATOR_DATA": tmp}), \
                mock.patch.object(entry, "site_ids_from_run_specs", return_value=["B", "C"]) as from_runs, \
                mock.patch("enrichment.metrics_store.processed_ids", return_value={"A", "B"}):
            ids = entry.skip_ids_from_specs(["2026-10-01", "sql"])
        self.assertEqual(ids, ["B", "C", "A"])
        from_runs.assert_called_once_with(["2026-10-01"], runs_root=Path(tmp) / "runs", stages=[])


if __name__ == "__main__":
    unittest.main()
