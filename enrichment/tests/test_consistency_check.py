from __future__ import annotations

import unittest
from unittest.mock import patch

from enrichment import pipeline


class ConsistencyCheckTests(unittest.TestCase):
    base = {"classify_lat": 40.0, "classify_lng": -74.0, "bucket": "potential_update",
            "update_site_type": "Rooftop"}
    classified = {"site_type": "rooftop", "cell_equipment": True}
    kwargs = {"site_id": "a0Z1", "lat": 40.0, "lon": -74.0, "chip_dir": "C:/tmp/chips", "verbose": False}

    def _run(self, second_bucket, *, kwargs=None):
        calls = []

        def classify_fn(**kw):
            calls.append(kw)
            return {"site_type": "rooftop"}

        with patch.object(pipeline, "_bucket", return_value=second_bucket):
            out = pipeline._consistency_check(None, classify_fn, kwargs or self.kwargs, dict(self.base),
                                              self.classified, verbose=False)
        return out, calls

    def test_agree_keeps_the_write(self):
        out, calls = self._run({"bucket": "potential_update", "update_site_type": "Rooftop"})
        self.assertEqual(out["consistency_check"], "agree")
        self.assertNotIn("bucket", out)
        self.assertTrue(calls[0]["consistency_pass"])
        self.assertEqual([p.as_posix() for p in calls[0]["reuse_chips_dirs"]], ["C:/tmp/chips"])

    def test_disagree_holds_out(self):
        out, _calls = self._run({"bucket": "other_or_else", "holdout_reason": "other", "update_site_type": ""})
        self.assertEqual((out["consistency_check"], out["holdout_reason"]), ("disagree", "consistency_disagree"))
        self.assertEqual((out["bucket"], out["update_site_type"]), ("potential_rooftop", ""))

    def test_type_change_is_a_disagreement(self):
        out, _calls = self._run({"bucket": "potential_update", "update_site_type": "Monopole"})
        self.assertEqual(out["holdout_reason"], "consistency_disagree")

    def test_same_type_with_gear_agrees_even_if_gated(self):
        def classify_fn(**kw):
            return {"site_type": "rooftop", "cell_equipment": True}
        with patch.object(pipeline, "_bucket", return_value={"bucket": "potential_rooftop",
                                                             "holdout_reason": "rooftop_low_cell_confidence"}):
            out = pipeline._consistency_check(None, classify_fn, self.kwargs, dict(self.base),
                                              self.classified, verbose=False)
        self.assertEqual(out["consistency_check"], "agree")

    def test_rereview_requires_strict_second_write(self):
        import os

        def classify_fn(**kw):
            return {"site_type": "rooftop", "cell_equipment": True}
        with patch.dict(os.environ, {"AUDIT_RETRY_INCONCLUSIVE": "1"}),                 patch.object(pipeline, "_bucket", return_value={"bucket": "potential_rooftop",  # noqa: E501
                                                                 "holdout_reason": "rooftop_low_cell_confidence"}):
            out = pipeline._consistency_check(None, classify_fn, self.kwargs, dict(self.base),
                                              self.classified, verbose=False)
        self.assertEqual(out["holdout_reason"], "consistency_disagree")

    def test_sides_seen_counts_obliques_only(self):
        self.assertEqual(pipeline._oblique_sides_seen({"nearmap_views": "Vert,North"}), 1)
        self.assertEqual(pipeline._oblique_sides_seen({"nearmap_views": "Vert,North,East,South,West"}), 4)
        self.assertEqual(pipeline._oblique_sides_seen({}), 0)

    def _classify_prepared(self, buckets, views, extra=None):
        calls = []

        def classify_fn(**kw):
            calls.append(kw)
            return {"site_type": "tower", "nearmap_views": views[len(calls) - 1], **(extra or {})}

        prep = pipeline.PreparedSite(
            base={"Id": "a0Z1", "classify_lat": 40.0, "classify_lng": -74.0,
                  "pin_address_offset_m": "", "pin_address_mismatch": False},
            site={}, hit=object(), sf_lat=40.0, sf_lng=-74.0,
        )
        with patch.object(pipeline, "_bucket", side_effect=buckets):
            out = pipeline._classify_prepared(
                prep, classify_fn=classify_fn, chip_dir=None, verbose=False,
                cluster_cache=None, reuse_chips_dirs=None,
            )
        return out, calls

    def test_write_gate_holdout_buys_another_side(self):
        # 2026-11-03: a NAIP-only DB-hit tower was held out with no Nearmap.
        out, calls = self._classify_prepared(
            [{"bucket": "other_or_else", "holdout_reason": "tower_naip_only_forbidden"},
             {"bucket": "potential_update", "holdout_reason": "", "update_site_type": "Monopole"}],
            ["", "Vert,North"],
        )
        self.assertEqual([c.get("min_oblique_sides", 0) for c in calls], [0, 1])
        self.assertEqual(out["bucket"], "potential_update")

    def test_other_holdouts_do_not_buy_sides(self):
        out, calls = self._classify_prepared(
            [{"bucket": "potential_rooftop", "holdout_reason": "rooftop_no_cell_equipment"}],
            ["Vert,North"],
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["holdout_reason"], "rooftop_no_cell_equipment")

    def test_no_new_side_stops_the_re_check(self):
        out, calls = self._classify_prepared(
            [{"bucket": "potential_rooftop", "holdout_reason": "rooftop_needs_oblique_asset_box"}],
            ["Vert,North", "Vert,North"],
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(out["holdout_reason"], "rooftop_needs_oblique_asset_box")

    def test_no_chip_dir_skips(self):
        out, calls = self._run({}, kwargs=dict(self.kwargs, chip_dir=None))
        self.assertEqual((out, calls), ({"consistency_check": "skipped_no_chips"}, []))

    def test_a_vert_tower_lock_held_by_a_check_buys_no_side(self):
        # The Vert-only tower lock is final. Its held reason is in _MORE_SIDES_HOLDOUTS,
        # so without the guard the re-check would buy North and classify again.
        out, calls = self._classify_prepared(
            [{"bucket": "other_or_else", "holdout_reason": "tower_needs_dual_model_cell"},
             {"bucket": "potential_update", "holdout_reason": "", "update_site_type": "Monopole"}],
            ["Vert", "Vert,North"],
            extra={"vert_first_lock": "1"},
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["holdout_reason"], "tower_needs_dual_model_cell")

    def test_the_same_hold_without_a_vert_lock_still_buys_a_side(self):
        out, calls = self._classify_prepared(
            [{"bucket": "other_or_else", "holdout_reason": "tower_needs_dual_model_cell"},
             {"bucket": "potential_update", "holdout_reason": "", "update_site_type": "Monopole"}],
            ["Vert", "Vert,North"],
        )
        self.assertEqual([c.get("min_oblique_sides", 0) for c in calls], [0, 1])
        self.assertEqual(out["bucket"], "potential_update")

    def _tower_lock_then_second_pass(self, *, vert_lock, second_gear):
        # A new tower locked at gear confidence 0.82, then the re-check of the same
        # chips. 0.82 is below the 0.85 bypass, so a re-check that sees no gear can
        # hold the lock out. The first result carries vert_first_lock as naip_classify
        # writes it: "1" for a Vert-only lock, "0" otherwise.
        calls = []

        def classify_fn(**kw):
            calls.append(kw)
            first = len(calls) == 1
            return {
                "site_type": "tower",
                "nearmap_views": "Vert",
                "site_confidence": 0.9,
                "cell_equipment": True if first else second_gear,
                "cell_equipment_confidence": 0.82,
                "dual_model_resolution": "gemini_strong_solo",
                "vert_first_lock": "1" if first and vert_lock else "0",
            }

        prep = pipeline.PreparedSite(
            base={"Id": "a0Z1", "classify_lat": 40.0, "classify_lng": -74.0,
                  "pin_address_offset_m": "", "pin_address_mismatch": False},
            site={}, hit=None, sf_lat=40.0, sf_lng=-74.0,
        )
        buckets = [
            {"bucket": "potential_update", "holdout_reason": "", "update_site_type": "Monopole"},
            {"bucket": "other_or_else", "holdout_reason": "tower_no_cell_equipment", "update_site_type": ""},
        ]
        env = {"CONFIRM_CONSISTENCY": "1", "AUDIT_RETRY_INCONCLUSIVE": "0", "CONSISTENCY_BUYS_SIDES": "1"}
        with patch.dict("os.environ", env), patch.object(pipeline, "_bucket", side_effect=buckets):
            out = pipeline._classify_prepared(
                prep, classify_fn=classify_fn, chip_dir="C:/tmp/chips", verbose=False,
                cluster_cache=None, reuse_chips_dirs=None,
            )
        return out, calls

    def test_a_vert_tower_lock_is_re_checked_and_buys_no_side(self):
        # The Vert-only lock is final for buying: the re-check reads the saved chips and
        # buys nothing. Below the 0.85 bypass the re-check is still a second look, so a
        # disagreement holds the lock out, and no further side is bought for it.
        out, calls = self._tower_lock_then_second_pass(vert_lock=True, second_gear=False)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1]["consistency_pass"])
        self.assertEqual(out["holdout_reason"], "consistency_disagree")

    def test_the_same_re_check_without_the_vert_lock_attempts_one_more_side(self):
        # The control: without the Vert flag the same disagreement tries one more side.
        out, calls = self._tower_lock_then_second_pass(vert_lock=False, second_gear=False)
        self.assertEqual([c.get("min_oblique_sides", 0) for c in calls], [0, 0, 1])
        self.assertEqual(out["holdout_reason"], "consistency_disagree")


class SecondPassAgreesTests(unittest.TestCase):
    """Unit tests for the _second_pass_agrees bypass logic."""

    def _first(self, **overrides):
        base = {
            "site_type": "tower",
            "dual_model_resolution": "gemini_strong_solo",
            "cell_equipment": True,
            "cell_equipment_confidence": 0.90,
        }
        return {**base, **overrides}

    def test_gemini_strong_solo_tower_high_conf_bypasses(self):
        # Canonical case: Gemini-solo stealth/steeple tower at high conf —
        # second-pass veto should be skipped.
        result = pipeline._second_pass_agrees(
            self._first(), {"site_type": "tower", "cell_equipment": False}, {"bucket": "other"}
        )
        self.assertTrue(result)

    def test_claimed_site_keep_gemini_also_bypasses(self):
        result = pipeline._second_pass_agrees(
            self._first(dual_model_resolution="claimed_site_keep_gemini"),
            {"site_type": "tower", "cell_equipment": False},
            {"bucket": "other"},
        )
        self.assertTrue(result)

    def test_bypass_requires_confidence_at_or_above_threshold(self):
        # conf=0.84 is below the 0.85 floor — normal logic applies and
        # second says no gear, so it's a disagree.
        result = pipeline._second_pass_agrees(
            self._first(cell_equipment_confidence=0.84),
            {"site_type": "tower", "cell_equipment": False},
            {"bucket": "other"},
        )
        self.assertFalse(result)

    def test_bypass_requires_cell_equipment_true(self):
        result = pipeline._second_pass_agrees(
            self._first(cell_equipment=False),
            {"site_type": "tower", "cell_equipment": False},
            {"bucket": "other"},
        )
        self.assertFalse(result)

    def test_bypass_does_not_fire_for_rooftop(self):
        # Only towers get the bypass; rooftop gemini_strong_solo still vets.
        result = pipeline._second_pass_agrees(
            self._first(site_type="rooftop"),
            {"site_type": "rooftop", "cell_equipment": False},
            {"bucket": "other"},
        )
        self.assertFalse(result)

    def test_bypass_does_not_fire_for_agree_crop_resolution(self):
        # agree_crop is a dual-model result — not in the bypass set.
        result = pipeline._second_pass_agrees(
            self._first(dual_model_resolution="agree_crop"),
            {"site_type": "tower", "cell_equipment": False},
            {"bucket": "other"},
        )
        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
