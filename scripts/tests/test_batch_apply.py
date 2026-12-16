"""Every batch that runs the enrichment pipeline pins APPLY=1.

``load_dotenv`` never overrides a variable that is already set, so the explicit line in
each script beats an ``APPLY=0`` in the local ``.env``. Without it a batch would still
classify and spend Nearmap budget, but write nothing to Salesforce.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

BATCHES = Path(__file__).resolve().parents[2] / "batches"
RUNNER = "python -m enrichment"
PIN = re.compile(r'^\$env:APPLY\s*=\s*"1"', re.MULTILINE)


class BatchApplyPinTests(unittest.TestCase):
    def test_every_enrichment_batch_pins_apply_to_one(self):
        runners = [
            path
            for path in sorted(BATCHES.glob("*.ps1"))
            if RUNNER in path.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertTrue(runners, "expected batch scripts that run the enrichment pipeline")
        unpinned = [
            path.name
            for path in runners
            if not PIN.search(path.read_text(encoding="utf-8", errors="replace"))
        ]
        self.assertEqual(unpinned, [], "these batches would write nothing if .env says APPLY=0")


if __name__ == "__main__":
    unittest.main()
