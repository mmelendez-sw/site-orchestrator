"""Characterization of spend totals, the file lock, cost gates, and run recording.

Pins current behaviour so refactors can be checked against it. Offline: the
metrics folder is a temp directory, the SQL writer is patched, and the lock
tests substitute msvcrt/fcntl and the os module's ``name``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from classifier import imagery
from enrichment import budget, cost_policy, metrics
from enrichment.mssql import ProximityHit

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
UNIQUE = "unique DB hit ≤25 m"
ON_STRUCTURE = "DB hit on-structure ≤5 m"
SEEK_START = ("lseek", 0, os.SEEK_SET)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _hit(distance_m: float, *, pin: float | None = None, candidates: int | None = None,
         gap: float | None = None) -> ProximityHit:
    return ProximityHit(
        source="FCC", distance_m=distance_m, latitude=43.0, longitude=-89.0,
        distance_to_pin_m=pin, candidate_count=candidates, runner_up_gap_m=gap,
    )


class BudgetClampTests(unittest.TestCase):
    def test_budget_report_clamps_each_negative_or_unreadable_row_to_zero(self):
        # Goes through budget_report, which exists on both trees, so the same test checks the baseline too.
        values = [7, "12.9", 3.9, 0, -5, "-5", None, "", "abc", "nan", [1]]
        expected = [7, 12, 3, 0, 0, 0, 0, 0, 0, 0, 0]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _write_jsonl(root / metrics.NEARMAP_PURCHASES_JSONL, [
            {"at": "2026-12-02T10:00:00Z", "bytes": value, "purpose": f"case{index}"}
            for index, value in enumerate(values)
        ])
        with mock.patch.object(budget, "prior_nearmap_bytes", return_value=0):
            rep = budget.budget_report(month="2026-12", root=root)
        self.assertEqual(rep["by_purpose"], {f"case{i}": n for i, n in enumerate(expected)})
        self.assertEqual(rep["purchases_bytes"], sum(expected))

    def test_kpi_helper_keeps_negative_values(self):
        # Found, not changed: _int_or_zero (KPI and month totals) keeps negatives.
        self.assertEqual(metrics._int_or_zero(-5), -5)
        self.assertEqual(metrics._int_or_zero("junk"), 0)


class MonthlySpendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _write_jsonl(self.root / metrics.NEARMAP_PURCHASES_JSONL, [
            {"at": "2026-12-02T10:00:00Z", "bytes": 100, "purpose": "pack"},
            {"at": "2026-12-05T10:00:00Z", "bytes": -50, "purpose": "pack"},
            {"at": "2026-12-06T10:00:00Z", "bytes": "junk", "purpose": "wide"},
            {"at": "2026-11-30T23:59:00Z", "bytes": 999, "purpose": "pack"},
        ])
        _write_jsonl(self.root / metrics.NEARMAP_USAGE_JSONL, [
            {"at": "2026-12-03T10:00:00Z", "bytes": 40},
            {"at": "2026-12-03T10:00:00Z", "bytes": 60, metrics.USAGE_IN_PURCHASES_KEY: True},
            {"at": "2026-11-03T10:00:00Z", "bytes": 500},
        ])

    def test_purchase_total_for_the_month_keeps_negative_rows(self):
        self.assertEqual(metrics.month_to_date_nearmap_purchase_bytes(now=NOW, root=self.root), 50)

    def test_legacy_total_counts_only_usage_rows_not_flagged_as_in_the_ledger(self):
        self.assertEqual(metrics.legacy_month_to_date_nearmap_bytes(now=NOW, root=self.root), 40)

    def test_shared_total_is_legacy_plus_purchases(self):
        self.assertEqual(metrics.shared_month_to_date_nearmap_bytes(now=NOW, root=self.root), 90)

    def test_shared_budget_clamps_each_row_so_it_reads_higher_than_the_kpi_total(self):
        # Found, not changed: the budget clamps the -50 row to zero (140), the KPI total keeps it (90).
        shared = imagery.NearmapBudget(1, 90, shared=True, root=self.root, refresh_s=0, now=lambda: NOW)
        self.assertEqual(shared.spent, 140)

    def test_budget_report_splits_match_the_ledger_rows(self):
        with mock.patch.object(budget, "prior_nearmap_bytes", return_value=0):
            rep = budget.budget_report(month="2026-12", root=self.root)
        self.assertEqual(
            (rep["purchases_bytes"], rep["legacy_usage_bytes"], rep["usage_ledger_bytes"]),
            (100, 40, 100),
        )
        self.assertEqual(rep["total_bytes"], 140)


class AutoSkipClassifyReasonTests(unittest.TestCase):
    def _reason(self, hit, *, allow_cluster=True):
        return cost_policy.auto_skip_classify_reason(
            hit, confident_m=25, on_structure_m=5, ambiguity_gap_m=15,
            force=True, allow_on_structure_cluster=allow_cluster,
        )

    def test_decision_table(self):
        cases = [
            (None, True, None),
            (_hit(30), True, None),
            (_hit(10), True, UNIQUE),
            (_hit(3), True, ON_STRUCTURE),
            (_hit(3, candidates=3), True, ON_STRUCTURE),
            (_hit(3, candidates=3), False, None),
            (_hit(3, candidates=3, gap=20), False, UNIQUE),
            (_hit(3, candidates=1), False, ON_STRUCTURE),
            (_hit(12, candidates=2), True, None),
            (_hit(12, candidates=2, gap=14.9), True, None),
            (_hit(12, candidates=2, gap=15), True, UNIQUE),
            (_hit(12, candidates=1), True, UNIQUE),
            (_hit(12, candidates=0), True, UNIQUE),
            (_hit(20, pin=2, candidates=2), True, ON_STRUCTURE),
            (_hit(4, pin=8), True, UNIQUE),
            (_hit(4, pin=8, candidates=2, gap=20), True, UNIQUE),
        ]
        for index, (hit, allow, expected) in enumerate(cases):
            with self.subTest(case=index):
                self.assertEqual(self._reason(hit, allow_cluster=allow), expected)

    def test_env_flag_off_disables_the_gate_unless_forced(self):
        with mock.patch.dict(os.environ, {"AUTO_SKIP_CLASSIFY": "0"}):
            self.assertIsNone(cost_policy.auto_skip_classify_reason(_hit(3), force=False))
            self.assertEqual(self._reason(_hit(3)), ON_STRUCTURE)


class _FakeOs:
    """Stands in for the metrics module's ``os``: real calls, a fake ``name``, and a recorded ``lseek``."""

    def __init__(self, name: str, log: list, *, fail_lseek: bool = False) -> None:
        self.name = name
        self._log = log
        self._fail_lseek = fail_lseek

    def __getattr__(self, attr: str):
        return getattr(os, attr)

    def lseek(self, fd, pos, how):
        self._log.append(("lseek", pos, how))
        if self._fail_lseek:
            raise OSError(22, "seek failed")
        return os.lseek(fd, pos, how)


class _FakeMsvcrt:
    LK_UNLCK = 0
    LK_NBLCK = 2

    def __init__(self, log: list, busy: int = 0) -> None:
        self._log = log
        self._busy = busy

    def locking(self, fd, mode, nbytes):
        self._log.append(("locking", mode, nbytes))
        if mode == self.LK_NBLCK and self._busy > 0:
            self._busy -= 1
            raise OSError(36, "lock held elsewhere")


class _FakeFcntl:
    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def __init__(self, log: list, busy: int = 0) -> None:
        self._log = log
        self._busy = busy

    def flock(self, fd, op):
        self._log.append(("flock", op))
        if op == self.LOCK_EX | self.LOCK_NB and self._busy > 0:
            self._busy -= 1
            raise BlockingIOError(11, "lock held elsewhere")


class InterprocessLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock_path = Path(tmp.name) / "sub" / "run.lock"

    @contextlib.contextmanager
    def _platform(self, os_name, module_name, module, log, *, fail_lseek=False):
        proxy = _FakeOs(os_name, log, fail_lseek=fail_lseek)
        with mock.patch.dict(sys.modules, {module_name: module}), \
                mock.patch.object(metrics, "os", proxy), \
                mock.patch("time.sleep", lambda seconds: log.append(("sleep", seconds))):
            yield

    def test_windows_branch_rewinds_before_locking_and_before_unlocking(self):
        log: list = []
        msvcrt = _FakeMsvcrt(log)
        with self._platform("nt", "msvcrt", msvcrt, log):
            with metrics._interprocess_lock(self.lock_path):
                log.append(("body",))
        self.assertEqual(log, [
            SEEK_START, ("locking", msvcrt.LK_NBLCK, 1), ("body",),
            SEEK_START, ("locking", msvcrt.LK_UNLCK, 1),
        ])

    def test_windows_branch_retries_a_busy_lock_with_a_rewind_before_each_attempt(self):
        log: list = []
        msvcrt = _FakeMsvcrt(log, busy=2)
        with self._platform("nt", "msvcrt", msvcrt, log):
            with metrics._interprocess_lock(self.lock_path):
                log.append(("body",))
        self.assertEqual(log, [
            SEEK_START, ("locking", msvcrt.LK_NBLCK, 1), ("sleep", 0.01),
            SEEK_START, ("locking", msvcrt.LK_NBLCK, 1), ("sleep", 0.01),
            SEEK_START, ("locking", msvcrt.LK_NBLCK, 1), ("body",),
            SEEK_START, ("locking", msvcrt.LK_UNLCK, 1),
        ])

    def test_windows_branch_seek_failure_raises_at_once_without_retry_or_sleep(self):
        log: list = []
        msvcrt = _FakeMsvcrt(log)
        with self._platform("nt", "msvcrt", msvcrt, log, fail_lseek=True):
            with self.assertRaises(OSError):
                with metrics._interprocess_lock(self.lock_path):
                    log.append(("body",))
        self.assertEqual(log, [SEEK_START])

    def test_windows_branch_gives_up_at_the_deadline(self):
        log: list = []
        msvcrt = _FakeMsvcrt(log, busy=5)
        with self._platform("nt", "msvcrt", msvcrt, log):
            with self.assertRaises(OSError):
                with metrics._interprocess_lock(self.lock_path, timeout_s=0):
                    log.append(("body",))
        self.assertEqual(log, [SEEK_START, ("locking", msvcrt.LK_NBLCK, 1)])

    def test_windows_branch_unlocks_when_the_body_raises(self):
        log: list = []
        msvcrt = _FakeMsvcrt(log)
        with self._platform("nt", "msvcrt", msvcrt, log):
            with self.assertRaises(ValueError):
                with metrics._interprocess_lock(self.lock_path):
                    raise ValueError("boom")
        self.assertEqual(log[-1], ("locking", msvcrt.LK_UNLCK, 1))

    def test_posix_branch_uses_flock_with_no_seek(self):
        log: list = []
        fcntl = _FakeFcntl(log)
        with self._platform("posix", "fcntl", fcntl, log):
            with metrics._interprocess_lock(self.lock_path):
                log.append(("body",))
        self.assertEqual(log, [
            ("flock", fcntl.LOCK_EX | fcntl.LOCK_NB), ("body",), ("flock", fcntl.LOCK_UN),
        ])

    def test_posix_branch_retries_a_busy_flock_then_gives_up_at_the_deadline(self):
        log: list = []
        fcntl = _FakeFcntl(log, busy=1)
        with self._platform("posix", "fcntl", fcntl, log):
            with metrics._interprocess_lock(self.lock_path):
                log.append(("body",))
        self.assertEqual(log, [
            ("flock", fcntl.LOCK_EX | fcntl.LOCK_NB), ("sleep", 0.01),
            ("flock", fcntl.LOCK_EX | fcntl.LOCK_NB), ("body",), ("flock", fcntl.LOCK_UN),
        ])

        log = []
        fcntl = _FakeFcntl(log, busy=5)
        with self._platform("posix", "fcntl", fcntl, log):
            with self.assertRaises(OSError):
                with metrics._interprocess_lock(self.lock_path, timeout_s=0):
                    log.append(("body",))
        self.assertEqual(log, [("flock", fcntl.LOCK_EX | fcntl.LOCK_NB)])


class RecordRunSqlFlagTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "metrics"
        self.run_dir = Path(tmp.name) / "runs" / "20261216-120000"

    def _sql_calls(self, *, apply_summary, write_sql):
        with mock.patch.object(metrics, "metrics_dir", return_value=self.root), \
                mock.patch("enrichment.metrics_store.try_write_snapshot") as write:
            metrics.record_run(
                run_dir=self.run_dir, detail_rows=[], apply_summary=apply_summary, write_sql=write_sql,
            )
        return write.call_count

    def test_sql_follows_live_when_not_forced(self):
        self.assertEqual(self._sql_calls(apply_summary=None, write_sql=None), 0)
        self.assertEqual(self._sql_calls(apply_summary={}, write_sql=None), 1)

    def test_explicit_write_sql_overrides_live(self):
        self.assertEqual(self._sql_calls(apply_summary={}, write_sql=False), 0)
        self.assertEqual(self._sql_calls(apply_summary=None, write_sql=True), 1)


if __name__ == "__main__":
    unittest.main()
