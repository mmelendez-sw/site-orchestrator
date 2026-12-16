"""Oblique sides stop once the write gate accepts the call (OBLIQUE_STOP_ON_CLASSIFIED).

The escalation asks ``classification_reached`` before buying each side. With the
pipeline's gate that answer is the write gate itself; without one, the older
Claude qualification (``site_qualified``) decides.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from classifier.asset_classifier import escalation_judges
from enrichment import pipeline
from enrichment.bucketing import MATCH_SOURCE_NONE
from enrichment.naip_classify import classification_reached, other_locked, site_qualified, write_gate_view

# A rooftop the write gate writes: Claude agrees on a compact North box, on Nearmap.
RESOLVED_ROOFTOP = {
    "site_type": "rooftop",
    "site_confidence": 0.9,
    "cell_equipment": True,
    "cell_equipment_confidence": 0.9,
    "cell_equipment_evidence": "North oblique shows sector panel antennas on the parapet",
    "cell_gear_kind": "sector_panel",
    "cell_models_agree": True,
    "dual_model_resolution": "agree_crop",
    "escalation_model": "claude",
    "asset_lat": 43.0005,
    "asset_lon": -89.0005,
    "asset_offset_m": 20.0,
    "asset_box_2d": "[220, 310, 360, 420]",
    "asset_view": "Nearmap oblique (North)",
    "nearmap_tier": "full",
    "nearmap_views": "Vert,North,East,South,West",
}


class ClassificationReachedTests(unittest.TestCase):
    def test_the_write_gate_decides_when_it_is_given(self):
        open_call = {"site_type": "rooftop", "cell_equipment_confidence": 0.5}
        # The gate writes a call Claude did not qualify: no more sides.
        self.assertTrue(classification_reached(open_call, False, lambda call: True))
        # The gate holds out a call the Claude qualification would have passed: keep buying.
        self.assertTrue(site_qualified(RESOLVED_ROOFTOP, True))
        self.assertFalse(classification_reached(RESOLVED_ROOFTOP, True, lambda call: False))

    def test_the_gate_is_asked_about_the_call_it_is_given(self):
        seen = []
        classification_reached(RESOLVED_ROOFTOP, True, lambda call: seen.append(call) or True)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], RESOLVED_ROOFTOP)

    def test_without_a_gate_the_claude_qualification_decides(self):
        self.assertEqual(
            classification_reached(RESOLVED_ROOFTOP, True, None),
            site_qualified(RESOLVED_ROOFTOP, True),
        )
        self.assertFalse(classification_reached(RESOLVED_ROOFTOP, False, None))


class WriteGateAcceptsTests(unittest.TestCase):
    def _prep(self):
        return SimpleNamespace(
            rooftop_confirm=False,
            site={"Site_Type__c": ""},
            base={"match_source": MATCH_SOURCE_NONE},
            db_lat=None,
            db_lng=None,
            sf_lat=43.0,
            sf_lng=-89.0,
        )

    def test_accepts_a_call_the_write_gate_writes(self):
        accepts = pipeline._write_gate_accepts_for(self._prep())
        self.assertTrue(accepts(RESOLVED_ROOFTOP))

    def test_refuses_a_call_the_write_gate_holds_out(self):
        accepts = pipeline._write_gate_accepts_for(self._prep())
        open_lot = {"site_type": "other", "site_confidence": 0.9, "cell_equipment": False}
        self.assertFalse(accepts(open_lot))
        vetoed = dict(RESOLVED_ROOFTOP, dual_model_resolution="claude_veto")
        self.assertFalse(accepts(vetoed))

    def test_a_failed_gate_check_answers_no_and_says_so(self):
        accepts = pipeline._write_gate_accepts_for(self._prep())
        with patch.object(pipeline, "_bucket", side_effect=ValueError("bad coordinate")), \
                self.assertLogs("enrichment.pipeline", level="WARNING") as logs:
            self.assertFalse(accepts(RESOLVED_ROOFTOP))
        self.assertIn("write gate check failed", logs.output[0])


class WriteGateViewTests(unittest.TestCase):
    """The fields the write gate reads, filled the way the return fills them."""

    ROOF_CALL = {
        "site_type": "rooftop",
        "asset_box_2d": [220, 310, 360, 420],
        "asset_view": "Nearmap oblique (North)",
    }

    def _view(self, call=None, **overrides):
        kwargs = {
            "lat": 43.0,
            "lon": -89.0,
            "naip_geo": None,
            "nearmap_aoi_m": None,
            "nearmap_views": {"Vert": None, "North": None},
            "nearmap_tier": "full",
            "classification_stage": "primary",
            "escalation_model": None,
            "dual_model": None,
        }
        kwargs.update(overrides)
        return write_gate_view(dict(self.ROOF_CALL) if call is None else call, **kwargs)

    def test_a_box_is_stamped_the_way_the_write_stamps_it(self):
        view = self._view()
        self.assertEqual(view["asset_box_2d"], "[220, 310, 360, 420]")  # JSON, as in the row
        self.assertIsNotNone(view["asset_lat"])
        self.assertIsNotNone(view["asset_lon"])
        self.assertTrue(view["asset_coord_source"])
        self.assertIsInstance(view["asset_offset_m"], float)
        self.assertEqual(view["nearmap_views"], "Vert,North")
        self.assertEqual(view["nearmap_tier"], "full")
        self.assertEqual(view["classification_stage"], "primary")

    def test_the_escalation_model_falls_back_to_the_dual_model_as_the_return_does(self):
        self.assertEqual(self._view(dual_model="claude")["escalation_model"], "claude")
        self.assertIsNone(self._view()["escalation_model"])
        kept = self._view(escalation_model="gemini_strong_solo", dual_model="claude")
        self.assertEqual(kept["escalation_model"], "gemini_strong_solo")

    def test_no_box_leaves_the_asset_fields_empty(self):
        view = self._view(call={"site_type": "other"})
        self.assertIsNone(view["asset_box_2d"])
        self.assertIsNone(view["asset_lat"])
        self.assertIsNone(view["asset_offset_m"])
        self.assertEqual(view["asset_coord_source"], "")

    def test_a_malformed_box_leaves_the_asset_fields_empty_and_does_not_raise(self):
        view = self._view(call={"site_type": "rooftop", "asset_box_2d": "not a box"})
        self.assertIsNone(view["asset_lat"])
        self.assertEqual(view["asset_coord_source"], "")

    def test_an_empty_call_does_not_raise(self):
        view = self._view(call={})
        self.assertIsNone(view["asset_box_2d"])
        self.assertIsNone(view["escalation_model"])


class EscalationJudgesTests(unittest.TestCase):
    """Only these first-pass types get the escalation; the rest keep the old first pass."""

    def test_rooftop_tower_and_other_are_judged(self):
        for site_type in ("rooftop", "tower", "other", " Rooftop ", "TOWER"):
            with self.subTest(site_type=site_type):
                self.assertTrue(escalation_judges({"site_type": site_type}))

    def test_unclear_empty_and_missing_are_not_judged(self):
        for res in ({"site_type": "unclear"}, {"site_type": ""}, {"site_type": None}, {}):
            with self.subTest(res=res):
                self.assertFalse(escalation_judges(res))


class OtherLockTests(unittest.TestCase):
    """The first pass's empty-lot lock, read by the dispute loop (``other`` only)."""

    def test_an_other_the_first_pass_locks_is_locked(self):
        self.assertTrue(other_locked({"site_type": "other", "site_confidence": 0.93, "cell_equipment": False}))
        self.assertTrue(other_locked({"site_type": " Other ", "site_confidence": 0.90, "cell_equipment": False}))

    def test_an_other_below_the_bar_or_with_gear_is_not_locked(self):
        self.assertFalse(other_locked({"site_type": "other", "site_confidence": 0.89, "cell_equipment": False}))
        self.assertFalse(other_locked({"site_type": "other", "site_confidence": 0.95, "cell_equipment": True}))

    def test_rooftop_and_tower_keep_the_write_gate_as_their_stop(self):
        self.assertFalse(other_locked({
            "site_type": "rooftop", "site_confidence": 0.95,
            "cell_equipment": False, "cell_equipment_confidence": 0.95,
        }))
        self.assertFalse(other_locked({"site_type": "tower", "site_confidence": 0.95, "cell_equipment": False}))

    def test_a_blank_or_missing_call_is_not_locked(self):
        self.assertFalse(other_locked({}))
        self.assertFalse(other_locked({"site_type": None, "site_confidence": 0.99, "cell_equipment": False}))


if __name__ == "__main__":
    unittest.main()
