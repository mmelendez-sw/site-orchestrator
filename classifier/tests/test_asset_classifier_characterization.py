"""Characterization of asset_classifier paths simplified in the slice-3 cleanup.

Expected values come from the code before the cleanup. Model calls are patched
so nothing leaves the process.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from PIL import Image

from classifier import asset_classifier as ac
from enrichment.tests.golden_cases import _rooftop

IMG = Image.new("RGB", (64, 64))
VIEWS = [("Nearmap oblique (North)", IMG)]


class ClassifySiteTrimTest(unittest.TestCase):
    def test_views_are_trimmed_with_the_image_cap_before_any_model_call(self):
        class _StopError(Exception):
            pass

        seen = {}

        def record(views, *, max_px=None, **_kwargs):
            seen["views"] = views
            seen["max_px"] = max_px
            raise _StopError

        with patch.object(ac, "trim_views_for_model", side_effect=record):
            with self.assertRaises(_StopError):
                ac.classify_site("gemini", {}, VIEWS, image_max_px=640)
        self.assertIs(seen["views"], VIEWS)
        self.assertEqual(seen["max_px"], 640)


class PassInputConfidenceTest(unittest.TestCase):
    def test_pass_result_is_the_model_dict_stamped_with_normalized_input_confidence(self):
        cases = [("HIGH", "high"), ("  Low ", "low"), ("bogus", "medium"), (None, "medium")]
        for raw, expected in cases:
            model_out = {"site_type": "other", "site_confidence": 0.2, "cell_equipment": False}
            with patch.object(ac, "classify_site", return_value=model_out):
                res = ac._classify_pass("claude", {}, VIEWS, "prompt", raw)
            self.assertEqual(res["input_confidence"], expected, msg=repr(raw))
            self.assertIs(res, model_out, msg=repr(raw))


def _original_needs_flash_confirm(res: dict) -> bool:
    """Pre-cleanup body of needs_flash_confirm, kept verbatim as the oracle."""
    site = str(res.get("site_type") or "").strip().lower()
    if site in ac._positive_site_types():
        return True
    if site == "unclear":
        conf = ac.normalize_confidence(res.get("site_confidence"))
        return conf is not None and conf >= ac.TIER_CONF_MEDIUM
    if site == "other":
        return not ac.confident_no_asset(res)
    return False


def _original_needs_naip_rescue(res: dict) -> bool:
    """Pre-cleanup body of needs_naip_rescue, kept verbatim as the oracle."""
    site = str(res.get("site_type") or "").strip().lower()
    conf = ac.normalize_confidence(res.get("site_confidence"))
    if site == "unclear":
        return conf is not None and conf >= ac.TIER_CONF_MEDIUM
    if site == "other":
        return not ac.confident_no_asset(res)
    return False


class FlashConfirmTruthTableTest(unittest.TestCase):
    def test_flash_confirm_matches_the_pre_cleanup_rule_over_a_grid(self):
        sites = ["rooftop", "tower", "other", "unclear", "no_imagery", "", " OTHER ", "Unclear"]
        confs = [None, "abc", 0.0, 0.1, ac.TIER_CONF_MEDIUM - 0.01, ac.TIER_CONF_MEDIUM, 0.75, 0.9]
        for site in sites:
            for conf in confs:
                for input_conf in (None, "low", "high"):
                    for cell in (None, False, True):
                        res = {
                            "site_type": site,
                            "site_confidence": conf,
                            "input_confidence": input_conf,
                            "cell_equipment": cell,
                        }
                        msg = repr(res)
                        self.assertEqual(ac.needs_flash_confirm(res),
                                         _original_needs_flash_confirm(res), msg=msg)
                        self.assertEqual(ac.needs_naip_rescue(res),
                                         _original_needs_naip_rescue(res), msg=msg)


class RepairRooftopBoxTest(unittest.TestCase):
    def _boxless_rooftop(self) -> dict:
        return _rooftop(asset_box_2d=None, asset_view=None, cell_equipment=False, site_confidence=0.9)

    def test_usable_repair_box_is_stored_in_coerced_form_and_marks_the_cell(self):
        res = self._boxless_rooftop()
        repair = {
            "asset_box_2d": "[100, 200, 400, 500]",
            "asset_view": "Nearmap oblique (North)",
            "cell_equipment": True,
            "site_type": "rooftop",
            "site_confidence": 0.9,
        }
        with patch.object(ac, "classify_site", return_value=dict(repair)) as classify:
            out = ac.maybe_repair_rooftop_asset_box("gemini", {}, res, VIEWS)
        classify.assert_called_once()
        self.assertEqual(out["asset_box_2d"], [100, 200, 400, 500])
        self.assertEqual(out["asset_view"], "Nearmap oblique (North)")
        self.assertIs(out["cell_equipment"], True)

    def test_unusable_repair_box_leaves_the_rooftop_unchanged(self):
        res = self._boxless_rooftop()
        repair = {
            "asset_box_2d": "[500, 500, 500, 500]",
            "asset_view": "Nearmap oblique (North)",
            "cell_equipment": True,
            "site_type": "rooftop",
            "site_confidence": 0.9,
        }
        with patch.object(ac, "classify_site", return_value=dict(repair)):
            out = ac.maybe_repair_rooftop_asset_box("gemini", {}, res, VIEWS)
        self.assertIsNone(out["asset_box_2d"])
        self.assertIs(out["cell_equipment"], False)


def _soft_keep_candidate(pre_conf, current_conf):
    return _rooftop(
        cell_equipment=False,
        cell_equipment_confidence=current_conf,
        gemini_pre_escalation_cell=True,
        gemini_pre_escalation_cell_conf=pre_conf,
        gemini_pre_escalation_evidence="North oblique shows sector panel antennas",
        gemini_pre_escalation_gear="sector_panel",
    )


class SoftKeepTest(unittest.TestCase):
    """Reaches the soft-keep branch without a model call: Claude has already
    run, Gemini's own cell call was true, and the candidate passes the gate."""

    def test_missing_gemini_confidence_keeps_the_current_cell_confidence(self):
        res = _soft_keep_candidate(pre_conf=None, current_conf=0.9)
        out, model, agree = ac.confirm_rooftop_cell_with_claude(
            res, {}, VIEWS, already_escalated=True, allow_soft_keep=True)
        self.assertIs(out, res)
        self.assertEqual((model, agree), ("claude", True))
        self.assertIs(res["cell_equipment"], True)
        self.assertEqual(res["cell_equipment_confidence"], 0.9)
        self.assertEqual(res["cell_gear_kind"], "sector_panel")
        self.assertEqual(res["dual_model_resolution"], "soft_keep_gemini")
        self.assertEqual(
            res["cell_equipment_evidence"],
            "North oblique shows sector panel antennas | Claude veto soft-kept (Nearmap+Gemini)",
        )

    def test_recorded_gemini_confidence_replaces_the_current_one(self):
        res = _soft_keep_candidate(pre_conf=0.95, current_conf=0.5)
        out, model, agree = ac.confirm_rooftop_cell_with_claude(
            res, {}, VIEWS, already_escalated=True, allow_soft_keep=True)
        self.assertEqual((model, agree), ("claude", True))
        self.assertEqual(res["cell_equipment_confidence"], 0.95)

    def test_soft_keep_is_refused_when_disallowed(self):
        res = _soft_keep_candidate(pre_conf=0.95, current_conf=0.5)
        out, model, agree = ac.confirm_rooftop_cell_with_claude(
            res, {}, VIEWS, already_escalated=True, allow_soft_keep=False)
        self.assertEqual((model, agree), ("claude", False))
        self.assertIs(res["cell_equipment"], False)
        self.assertNotEqual(res.get("dual_model_resolution"), "soft_keep_gemini")


if __name__ == "__main__":
    unittest.main()
