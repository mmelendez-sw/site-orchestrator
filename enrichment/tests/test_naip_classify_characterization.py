"""Characterization of write_gate_view's asset geocode in enrichment.naip_classify.

The geocode block is shared by the write gate and _classify_site_imagery. These
tests drive it through write_gate_view only, with the locator patched, so nothing
leaves the process.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from classifier import imagery
from enrichment.naip_classify import write_gate_view

BOX = [100, 200, 400, 500]
CALL = {
    "site_type": "rooftop",
    "asset_box_2d": BOX,
    "asset_view": "Nearmap oblique (North)",
    "cell_equipment": True,
}
KWARGS = {
    "lat": 43.0,
    "lon": -89.0,
    "naip_geo": None,
    "nearmap_aoi_m": 75.0,
    "nearmap_views": {"Vert": None, "North": None},
    "nearmap_tier": "full",
    "classification_stage": "pin",
    "escalation_model": None,
    "dual_model": "claude",
}


class WriteGateViewLocateTest(unittest.TestCase):
    def test_no_box_skips_the_locator_and_leaves_geometry_empty(self):
        call = dict(CALL, asset_box_2d=None)
        with patch.object(imagery, "locate_asset_box_latlon") as locate:
            out = write_gate_view(call, **KWARGS)
        locate.assert_not_called()
        self.assertIsNone(out["asset_box_2d"])
        self.assertIsNone(out["asset_lat"])
        self.assertIsNone(out["asset_lon"])
        self.assertIsNone(out["asset_offset_m"])
        self.assertEqual(out["asset_coord_source"], "")

    def test_located_box_fills_geometry_and_rounds_offset_to_one_decimal(self):
        located = (43.1, -89.2, 12.345, "nearmap_oblique_box")
        with patch.object(imagery, "locate_asset_box_latlon", return_value=located) as locate:
            out = write_gate_view(CALL, **KWARGS)
        locate.assert_called_once_with(
            lat=43.0,
            lon=-89.0,
            box=BOX,
            box_view="Nearmap oblique (North)",
            naip_geo=None,
            nearmap_aoi_m=75.0,
        )
        self.assertEqual(out["asset_lat"], 43.1)
        self.assertEqual(out["asset_lon"], -89.2)
        self.assertEqual(out["asset_offset_m"], 12.3)
        self.assertEqual(out["asset_coord_source"], "nearmap_oblique_box")
        self.assertEqual(out["asset_box_2d"], json.dumps(BOX))

    def test_box_that_does_not_locate_leaves_geometry_empty_but_keeps_the_box(self):
        for result in (None, ()):
            with patch.object(imagery, "locate_asset_box_latlon", return_value=result):
                out = write_gate_view(CALL, **KWARGS)
            label = repr(result)
            self.assertIsNone(out["asset_lat"], msg=label)
            self.assertIsNone(out["asset_lon"], msg=label)
            self.assertIsNone(out["asset_offset_m"], msg=label)
            self.assertEqual(out["asset_coord_source"], "", msg=label)
            self.assertEqual(out["asset_box_2d"], json.dumps(BOX), msg=label)

    def test_stamped_fields_and_escalation_fallback(self):
        with patch.object(imagery, "locate_asset_box_latlon", return_value=None):
            fallback = write_gate_view(CALL, **dict(KWARGS, escalation_model=None, dual_model="claude"))
            none_left = write_gate_view(CALL, **dict(KWARGS, escalation_model="", dual_model=None))
        self.assertEqual(fallback["escalation_model"], "claude")
        self.assertIsNone(none_left["escalation_model"])
        self.assertEqual(fallback["nearmap_views"], "Vert,North")
        self.assertEqual(fallback["nearmap_tier"], "full")
        self.assertEqual(fallback["classification_stage"], "pin")


if __name__ == "__main__":
    unittest.main()
