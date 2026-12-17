"""The geocode plan CSV keeps its exact bytes for every outcome and for an empty run."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

with mock.patch("dotenv.load_dotenv"):  # importing the script must not read the real .env
    import geocode_missing_coords as gmc  # noqa: E402

PLAN_ROWS = [
    {"Id": "a0ZAAAAAAAAAAAAAAA", "Site_Type__c": "Rooftop", "Standardized_Site_Street__c": "100 Main St",
     "Standardized_Site_City__c": "Madison", "Standardized_Site_State__c": "WI",
     "Standardized_Site_Zip_Code__c": "53703"},
    {"Id": "a0ZBBBBBBBBBBBBBBB", "Site_Type__c": "Monopole", "Site_Street__c": "200 Oak Ave",
     "Site_City__c": "Denver", "Site_State__c": "CO", "Site_Zip_Code__c": "80201"},
    {"Id": "a0ZCCCCCCCCCCCCCCC", "Site_Type__c": "Rooftop", "Site_City__c": "Boise", "Site_State__c": "ID"},
    {"Id": "a0ZDDDDDDDDDDDDDDD", "Site_Type__c": "Tower", "Site_Street__c": "   ",
     "Site_City__c": "Boise", "Site_State__c": "ID"},
    {"Id": "a0ZEEEEEEEEEEEEEEE", "Site_Type__c": "Tower", "Site_Street__c": "9 Elm St",
     "Site_City__c": "Austin", "Site_State__c": "TX"},
]
COORDS = {
    "a0ZAAAAAAAAAAAAAAA": (43.07, -89.4),
    "a0ZDDDDDDDDDDDDDDD": (1.0, 2.0),  # blank street: address_missing wins over a pin
    "a0ZEEEEEEEEEEEEEEE": None,        # geocoder returned no match
}

# Golden text from the pre-refactor _write_plan: one header, CRLF endings, one row per input.
PLAN_GOLDEN = (
    "sf_id,site_type,street,city,state,zip,outcome,lat,lng\r\n"
    "a0ZAAAAAAAAAAAAAAA,Rooftop,100 Main St,Madison,WI,53703,match,43.07,-89.4\r\n"
    "a0ZBBBBBBBBBBBBBBB,Monopole,200 Oak Ave,Denver,CO,80201,no_match,,\r\n"
    "a0ZCCCCCCCCCCCCCCC,Rooftop,,Boise,ID,,address_missing,,\r\n"
    "a0ZDDDDDDDDDDDDDDD,Tower,,Boise,ID,,address_missing,,\r\n"
    "a0ZEEEEEEEEEEEEEEE,Tower,9 Elm St,Austin,TX,,no_match,,\r\n"
)
HEADER_ONLY = "sf_id,site_type,street,city,state,zip,outcome,lat,lng\r\n"


class WritePlanTests(unittest.TestCase):
    def test_every_outcome_keeps_its_bytes_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "geocode_plan.csv"
            counts = gmc._write_plan(path, PLAN_ROWS, COORDS)
            self.assertEqual(counts, (1, 2, 2))
            self.assertEqual(path.read_bytes().decode("utf-8"), PLAN_GOLDEN)

    def test_an_empty_run_writes_only_the_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "geocode_plan.csv"
            self.assertEqual(gmc._write_plan(path, [], {}), (0, 0, 0))
            self.assertEqual(path.read_bytes().decode("utf-8"), HEADER_ONLY)


if __name__ == "__main__":
    unittest.main()
