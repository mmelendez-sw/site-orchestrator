"""Characterization of Nearmap retries, tile billing, and budget gates.

Pins current behaviour so refactors can be checked against it. Offline: HTTP
sessions and tile fetches are replaced, and the shared ledger lives in a temp
folder.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from PIL import Image

from classifier import imagery


class _Response:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.content = b"x"


class _Session:
    """Answers the given statuses in order; the last one repeats."""

    def __init__(self, statuses: tuple[int, ...]) -> None:
        self._statuses = list(statuses)
        self.calls: list[tuple[str, dict[str, str], int]] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers, timeout))
        status = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        return _Response(status)


class NearmapGetRetryTests(unittest.TestCase):
    def test_retries_transient_statuses_and_sleeps_between_attempts_only(self):
        cases = {
            (200,): (200, 1, []),
            (404,): (404, 1, []),
            (429, 200): (200, 2, [2]),
            (503, 504, 200): (200, 3, [2, 4]),
            (429, 429, 429): (429, 3, [2, 4]),
            (429, 503, 502): (502, 3, [2, 4]),
            (502, 500): (500, 2, [2]),
        }
        with mock.patch.dict(os.environ, {"NEARMAP_API_KEY": "test-key"}):
            for statuses, expected in cases.items():
                with self.subTest(statuses=statuses):
                    session = _Session(statuses)
                    sleeps: list[float] = []
                    with mock.patch.object(imagery, "_session", lambda: session), \
                            mock.patch("time.sleep", sleeps.append):
                        resp = imagery._nearmap_get("https://example.invalid/tile")
                    self.assertEqual((resp.status_code, len(session.calls), sleeps), expected)

    def test_each_attempt_sends_key_header_and_sixty_second_timeout(self):
        session = _Session((429, 200))
        with mock.patch.dict(os.environ, {"NEARMAP_API_KEY": "test-key"}), \
                mock.patch.object(imagery, "_session", lambda: session), \
                mock.patch("time.sleep", lambda seconds: None):
            imagery._nearmap_get("https://example.invalid/tile")
        expected = ("https://example.invalid/tile", {"Authorization": "Apikey test-key"}, 60)
        self.assertEqual(session.calls, [expected, expected])


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (256, 256), color).save(buf, format="JPEG")
    return buf.getvalue()


class _SpyBudget:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str, str | None, int | None]] = []

    def add(self, nbytes, *, purpose="pack", site_id=None, tiles=None) -> None:
        self.calls.append((nbytes, purpose, site_id, tiles))


class StitchViewBillingTests(unittest.TestCase):
    NEW_A = _jpeg((200, 10, 10))
    CACHED_B = _jpeg((10, 200, 10))
    NEW_C = _jpeg((10, 10, 200))

    def _stitch(self, tiles: dict, *, use_meter: bool = True, site_id: str | None = None):
        budget = _SpyBudget()

        def fetch(view, z, x, y, capture_date, cache_only=False):
            return tiles[(x, y)]

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(imagery, "_tile_range", return_value=(10, 11, 20, 21)))
            stack.enter_context(mock.patch.object(imagery, "_fetch_tile", fetch))
            stack.enter_context(mock.patch.object(imagery, "BUDGET", budget))
            meter = stack.enter_context(imagery.nearmap_meter(site_id)) if use_meter else None
            canvas = imagery._stitch_view(43.0, -89.0, 100.0, "Vert", "2026-05-01", purpose="pack")
        return canvas, meter, budget.calls

    def test_billing_counts_new_tiles_and_reports_cache_hits_apart(self):
        tiles = {
            (10, 20): (self.NEW_A, False),
            (11, 20): (self.CACHED_B, True),
            (10, 21): (None, False),
            (11, 21): (self.NEW_C, False),
        }
        canvas, meter, calls = self._stitch(tiles, site_id="site-1")
        billed = len(self.NEW_A) + len(self.NEW_C)
        self.assertIsNotNone(canvas)
        self.assertEqual(calls, [(billed, "pack", "site-1", 2)])
        self.assertEqual((meter.bytes, meter.tiles, meter.cache_hits), (billed, 2, 1))
        self.assertEqual(meter.by_purpose, {"pack": billed})

    def test_without_a_meter_the_budget_still_receives_the_billed_bytes(self):
        tiles = {
            (10, 20): (self.NEW_A, False),
            (11, 20): (None, False),
            (10, 21): (None, False),
            (11, 21): (None, False),
        }
        canvas, meter, calls = self._stitch(tiles, use_meter=False)
        self.assertIsNotNone(canvas)
        self.assertIsNone(meter)
        self.assertEqual(calls, [(len(self.NEW_A), "pack", None, 1)])

    def test_no_coverage_returns_none_and_still_books_a_zero_charge(self):
        tiles = dict.fromkeys([(10, 20), (11, 20), (10, 21), (11, 21)], (None, False))
        canvas, meter, calls = self._stitch(tiles, site_id="site-2")
        self.assertIsNone(canvas)
        self.assertEqual(calls, [(0, "pack", "site-2", 0)])
        self.assertEqual((meter.bytes, meter.tiles, meter.cache_hits), (0, 0, 0))


class NearmapBudgetGateTests(unittest.TestCase):
    MB = 1024 * 1024

    def test_soft_limit_stops_optional_purposes_before_the_hard_limit(self):
        budget = imagery.NearmapBudget(1, 50)
        self.assertTrue(budget.allows("wide"))
        budget.add(self.MB // 2)
        self.assertFalse(budget.allows("wide"))
        self.assertFalse(budget.allows("oblique_extra"))
        self.assertTrue(budget.allows("pack"))
        budget.add(self.MB // 2)
        self.assertFalse(budget.allows("pack"))

    def test_zero_limit_means_no_cap(self):
        budget = imagery.NearmapBudget(0, 90)
        budget.add(10**12)
        self.assertTrue(budget.allows("pack"))
        self.assertIn("off", budget.describe())

    def test_shared_ledger_counts_negative_rows_as_zero_and_sees_its_own_purchases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nearmap_usage.jsonl").write_text(
                json.dumps({"at": "2026-12-01T00:00:00Z", "bytes": -7}) + "\n", encoding="utf-8")
            (root / "nearmap_purchases.jsonl").write_text(
                json.dumps({"at": "2026-12-01T00:00:00Z", "bytes": -400}) + "\n", encoding="utf-8")
            budget = imagery.NearmapBudget(
                1, 90, shared=True, root=root, refresh_s=0,
                now=lambda: datetime(2026, 12, 16, tzinfo=UTC),
            )
            self.assertEqual(budget.spent, 0)
            budget.add(100, purpose="pack")
            self.assertEqual(budget.spent, 100)


if __name__ == "__main__":
    unittest.main()
