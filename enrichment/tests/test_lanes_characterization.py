"""Characterization of the lane runner paths touched by the round-2 cleanup (offline, fakes only)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from enrichment import lanes, metrics
from enrichment.lanes import LaneRunner, build_plan, build_pool_queue, month_to_date_mb
from enrichment.tests.test_lanes import FakeLauncher, FakeProc, ids


class MonthToDateCharacterization(unittest.TestCase):
    def test_shared_ledger_bytes_become_mb_plus_prior_use(self):
        with mock.patch.dict(os.environ, {"NEARMAP_PRIOR_USE_MB": "2.25"}), \
                mock.patch.object(metrics, "shared_month_to_date_nearmap_bytes",
                                  return_value=5 * lanes.MB + 524288):
            self.assertEqual(month_to_date_mb(), 7.75)

    def test_falls_back_to_per_site_ledger_when_shared_function_is_missing(self):
        with mock.patch.dict(os.environ, {"NEARMAP_PRIOR_USE_MB": "0"}), \
                mock.patch.object(metrics, "shared_month_to_date_nearmap_bytes", None), \
                mock.patch.object(metrics, "month_to_date_nearmap_bytes", return_value=7 * lanes.MB):
            self.assertEqual(month_to_date_mb(), 7.0)

    def test_prior_use_alone_when_no_ledger_function_is_callable(self):
        with mock.patch.dict(os.environ, {"NEARMAP_PRIOR_USE_MB": "12.5"}), \
                mock.patch.object(metrics, "shared_month_to_date_nearmap_bytes", None), \
                mock.patch.object(metrics, "month_to_date_nearmap_bytes", None):
            self.assertEqual(month_to_date_mb(), 12.5)

    def test_unparsable_prior_use_counts_as_zero(self):
        with mock.patch.dict(os.environ, {"NEARMAP_PRIOR_USE_MB": "lots"}), \
                mock.patch.object(metrics, "shared_month_to_date_nearmap_bytes", return_value=3 * lanes.MB):
            self.assertEqual(month_to_date_mb(), 3.0)

    def test_result_is_bytes_times_one_over_mb_plus_prior_exactly(self):
        for raw_bytes in (0, 1, 1234567, 10**9 + 7):
            for prior in ("0", "0.1", "2750"):
                with self.subTest(raw_bytes=raw_bytes, prior=prior), \
                        mock.patch.dict(os.environ, {"NEARMAP_PRIOR_USE_MB": prior}), \
                        mock.patch.object(metrics, "shared_month_to_date_nearmap_bytes",
                                          return_value=raw_bytes):
                    expected = float(raw_bytes) * (1.0 / lanes.MB) + float(prior)
                    self.assertEqual(month_to_date_mb(), expected)


class WriteStatusCharacterization(unittest.TestCase):
    def test_write_status_echoes_one_table_and_writes_status_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = build_plan(ids(4), lanes=2, batch=2, runs_root=root, lanes_dir=root,
                              stamp="S", name="pool", suffix="_x")
            out: list[str] = []
            runner = LaneRunner(plan=plan, env_for=lambda b: {}, flush_env_for=None,
                                lanes_dir=root, out=out.append)
            status = runner.write_status()
            self.assertEqual(len(out), 1)
            self.assertIn("running 0", out[0])
            written = json.loads((root / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(written["sites_done"], 0)
            self.assertEqual([b["state"] for b in written["batches"]], ["queued"] * 2)
            self.assertEqual(status["batches"], written["batches"])


class TerminateCharacterization(unittest.TestCase):
    def test_terminate_stops_launching_kills_running_batches_and_names_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = build_plan(ids(4), lanes=2, batch=2, runs_root=root, lanes_dir=root,
                              stamp="S", name="pool", suffix="_x")
            out: list[str] = []
            runner = LaneRunner(plan=plan, env_for=lambda b: {}, flush_env_for=None,
                                lanes_dir=root, out=out.append)
            first, second = FakeProc({}, immediate=False), FakeProc({}, immediate=False)
            runner._procs.update({"L1_C1": first, "L2_C2": second})
            runner.terminate("test stop", grace_s=1)
            self.assertTrue(first.terminated and second.terminated)
            self.assertEqual(runner.stop_reason, "test stop")
            self.assertTrue(any(m.endswith("stop launching new batches: test stop") for m in out))
            self.assertTrue(any(m.endswith("terminated 2 running batch(es): ['L1_C1', 'L2_C2']") for m in out))


class MainDryRunCharacterization(unittest.TestCase):
    def _dry_run(self, *extra_args):
        with tempfile.TemporaryDirectory() as tmp:
            ids_file = Path(tmp) / "ids.txt"
            ids_file.write_text("\n".join(ids(5)), encoding="utf-8")
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"SITE_ORCHESTRATOR_DATA": tmp}), \
                    mock.patch("dotenv.load_dotenv"), contextlib.redirect_stdout(buf):
                rc = lanes.main(["--ids-file", str(ids_file), "--lanes", "2", "--batch", "2", "--dry-run",
                                 "--gemini-rpm-total", "30", "--claude-rpm-total", "20", *extra_args],
                                launcher=FakeLauncher())
            return rc, buf.getvalue()

    def test_apply_zero_is_announced_as_dry_run_with_no_flush(self):
        rc, text = self._dry_run("--env", "APPLY=0")
        self.assertEqual(rc, 0)
        self.assertIn("APPLY=0: dry-run batches, no flush", text)
        self.assertIn("dry run: nothing launched", text)

    def test_default_apply_has_no_dry_run_note_and_prints_the_lane_plan(self):
        rc, text = self._dry_run()
        self.assertEqual(rc, 0)
        self.assertNotIn("APPLY=0", text)
        self.assertIn("5 sites -> 3 batch(es) of <= 2 over 2 lane(s)", text)
        self.assertIn("  lane 1: C1(2), C3(1)", text)
        self.assertIn("  lane 2: C2(2)", text)


class PoolQueueCharacterization(unittest.TestCase):
    def test_queue_drops_prior_audits_and_counts_matches(self):
        rows = [{"Id": "a0Z000000000001AAA"}, {"Id": ""}, {"Id": "a0Z000000000002AAA"},
                {"Id": "a0Z000000000003AAA"}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("enrichment.sf_ops.query_all", return_value=rows) as query, \
                mock.patch("enrichment.connectx_audit.prior_audit_ids", return_value=["a0Z000000000002"]):
            queue, found, dropped = build_pool_queue(object(), Path(tmp))
        self.assertEqual(queue, ["a0Z000000000001AAA", "a0Z000000000003AAA"])
        self.assertEqual((found, dropped), (3, 1))
        soql = query.call_args.args[1]
        self.assertIn("'New/Unreviewed'", soql)
        self.assertIn("OwnerId = '", soql)


if __name__ == "__main__":
    unittest.main()
