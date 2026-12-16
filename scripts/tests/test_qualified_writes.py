"""The geocode and attempt-date writers never touch a Qualified (Converted) site."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

with mock.patch("dotenv.load_dotenv"):  # importing these scripts must not read the real .env
    import backfill_attempt_dates as bad  # noqa: E402
    import geocode_missing_coords as gmc  # noqa: E402

from enrichment.constants import QUALIFIED_STAGE  # noqa: E402
from enrichment.stage_guard import QUALIFIED_REFUSAL  # noqa: E402

QID = "a0ZUq000004BGxvMAG"  # Qualified (Converted)
WID = "a0ZUq000004AjVJMA0"  # fixture Id, not Qualified (each test sets its stage)


class _Sobject:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def update(self, record_id, payload, headers=None):
        self.calls.append((record_id, dict(payload)))
        return 204


class _SF:
    def __init__(self, qualified_ids=()):
        self.qualified = {i[:15] for i in qualified_ids}
        self.Site__c = _Sobject()
        self.patches: list[dict] = []

    def query_all(self, soql):
        ids = re.findall(r"'([^']*)'", soql.split(") AND Stage__c")[0])
        return {"records": [
            {"Id": i, "Stage__c": QUALIFIED_STAGE} for i in ids if i[:15] in self.qualified
        ]}

    def restful(self, path, method="GET", json=None, headers=None, **_kwargs):
        self.patches.append(json)
        return [{"success": True, "errors": []} for _ in json["records"]]


class GeocodeWriteTests(unittest.TestCase):
    def test_qualified_site_gets_no_coordinates(self):
        sf = _SF(qualified_ids=[QID])
        rows = [{"Id": QID}, {"Id": WID}]
        coords = {QID: (40.1, -73.9), WID: (40.2, -73.8)}
        with tempfile.TemporaryDirectory() as tmp:
            written, failed = gmc._apply(SimpleNamespace(sf=sf), rows, coords, Path(tmp) / "apply.csv")
        self.assertEqual((written, failed), (1, 1))
        self.assertEqual([call[0] for call in sf.Site__c.calls], [WID])


class AttemptDateWriteTests(unittest.TestCase):
    def test_qualified_site_is_not_stamped_and_the_rest_are(self):
        sf = _SF(qualified_ids=[QID])
        stamp = {"LLM_Last_Attempted_Date__c": "2026-12-16T00:00:00Z"}
        errors = bad._send(SimpleNamespace(sf=sf), [(QID, stamp), (WID, stamp)])
        self.assertEqual(errors, [QUALIFIED_REFUSAL, None])
        self.assertEqual([r["id"] for r in sf.patches[0]["records"]], [WID])


if __name__ == "__main__":
    unittest.main()
