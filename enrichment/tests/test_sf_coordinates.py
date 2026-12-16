"""A Salesforce pin at exactly (0, 0) is a blank default, not a location.

Six sites in the 250b run had (0, 0) pins. Their registry lookup matched a tower
about 33 m from (0, 0), and the site was classified there (Null Island, where
Nearmap returned 403). ``parse_sf_lat_lng`` treats that pair as missing, so the
prefetches and ``_prepare_site`` skip the site, and it takes the
``missing_sf_coordinates`` holdout.
"""

import os
import unittest
from unittest.mock import patch

from enrichment import pipeline
from enrichment.sf_ops import parse_sf_lat_lng

ZERO_PIN_ID = "a0ZZEROPIN000000002"
REAL_PIN_ID = "a0ZREALPIN000000001"


def _site(site_id, lat, lng):
    return {
        "Id": site_id,
        "Site_Latitude__c": lat,
        "Site_Longitude__c": lng,
        "Stage__c": "Outreach",
        "Site_Type__c": "Rooftop",
    }


class ParseSfLatLngTests(unittest.TestCase):
    def test_exact_zero_pair_is_missing(self):
        self.assertIsNone(parse_sf_lat_lng(_site("x", 0.0, 0.0)))

    def test_zero_pair_as_text_or_negative_zero_is_missing(self):
        self.assertIsNone(parse_sf_lat_lng(_site("x", "0", "0.0")))
        self.assertIsNone(parse_sf_lat_lng(_site("x", -0.0, 0)))

    def test_real_pin_is_returned(self):
        self.assertEqual(parse_sf_lat_lng(_site("x", 30.264, -97.764)), (30.264, -97.764))

    def test_blank_and_non_numeric_stay_missing(self):
        self.assertIsNone(parse_sf_lat_lng(_site("x", None, -97.764)))
        self.assertIsNone(parse_sf_lat_lng(_site("x", "", -97.764)))
        self.assertIsNone(parse_sf_lat_lng(_site("x", "nan", -97.764)))
        self.assertIsNone(parse_sf_lat_lng(_site("x", "north", -97.764)))


class ZeroPinSiteTests(unittest.TestCase):
    @patch.object(pipeline, "geocode_census")
    @patch.object(pipeline, "find_proximity_hit", return_value=None)
    def test_prepare_site_holds_zero_pin_without_any_lookup(self, proximity, census):
        prep = pipeline._prepare_site(
            _site(ZERO_PIN_ID, 0.0, 0.0),
            cursor=None,
            sql_state=None,
            max_m=100.0,
            skip_classify=False,
            db_only=False,
            verbose=False,
        )
        self.assertTrue(prep.done)
        self.assertEqual(prep.base["holdout_reason"], "missing_sf_coordinates")
        proximity.assert_not_called()
        census.assert_not_called()

    @patch.object(pipeline, "find_proximity_hits_bulk", return_value={})
    def test_bulk_proximity_query_skips_zero_pin(self, bulk):
        sites = [_site(ZERO_PIN_ID, 0.0, 0.0), _site(REAL_PIN_ID, 30.264, -97.764)]
        pipeline._prefetch_proximity(sites, {}, {"cursor": object()}, max_m=100.0, verbose=False)
        queries = bulk.call_args.args[1]
        self.assertEqual([query.key for query in queries], [REAL_PIN_ID])

    @patch.dict(os.environ, {"REGISTRY_DENSITY": "1"})
    @patch.object(pipeline, "registry_density_bulk", return_value={})
    def test_registry_density_skips_zero_pin(self, density):
        sites = [_site(ZERO_PIN_ID, 0.0, 0.0), _site(REAL_PIN_ID, 30.264, -97.764)]
        pipeline._prefetch_density(sites, {"cursor": object()}, verbose=False)
        self.assertEqual(set(density.call_args.args[1]), {REAL_PIN_ID})
