"""Characterization of bucket_classification branches simplified in the slice-3 cleanup.

Expected values come from the code before the cleanup. A failure means a bucket,
a holdout reason, or a rooftop cell floor changed.
"""

from __future__ import annotations

import unittest

from enrichment import bucketing
from enrichment.constants import (
    BUCKET_OTHER,
    BUCKET_POTENTIAL_UPDATE,
    BUCKET_ROOFTOP,
    MATCH_SOURCE_FCC,
    MATCH_SOURCE_NONE,
)
from enrichment.tests.golden_cases import _rooftop, _tower

GEMINI_ONLY = {
    "dual_model_resolution": "gemini_strong_solo",
    "escalation_model": "gemini_strong_solo",
}
NEAR_BOX = {"asset_coord_source": "nearmap_oblique_box"}
BOX = "[220, 310, 360, 420]"


def _decide(match_source: str, classified: dict) -> dict:
    has_match = match_source != MATCH_SOURCE_NONE
    return bucketing.bucket_classification(
        match_source=match_source,
        classified=classified,
        db_lat=43.0001 if has_match else None,
        db_lng=-89.0001 if has_match else None,
        sf_lat=43.0,
        sf_lng=-89.0,
    )


def _far_offset() -> float:
    return bucketing._effective_max_asset_offset_m() + 50.0


def _offset_reason(far: float) -> str:
    limit = bucketing._effective_max_asset_offset_m()
    return f"asset_offset_{far:g}m_exceeds_{limit:g}m"


class ImageryBucketTest(unittest.TestCase):
    def test_only_an_exact_vert_only_tier_maps_to_the_vert_bucket(self):
        cases = [
            ({"nearmap_tier": "vert_only"}, "nearmap_vert"),
            ({"nearmap_tier": " VERT_ONLY "}, "nearmap_vert"),
            ({"classification_stage": "vert_only"}, "nearmap_vert"),
            ({"nearmap_tier": "vert_only_x"}, "naip"),
            ({"nearmap_views": "Vert"}, "nearmap_vert"),
            ({"nearmap_views": "Vert,North"}, "nearmap_oblique"),
            ({"nearmap_tier": "full"}, "nearmap_oblique"),
            ({"nearmap_tier": "naip"}, "naip"),
            ({}, "naip"),
        ]
        for row, expected in cases:
            self.assertEqual(bucketing.imagery_bucket(row), expected, msg=repr(row))


class AssetOffsetTest(unittest.TestCase):
    def test_offset_is_held_only_when_strictly_beyond_the_limit(self):
        limit = bucketing._effective_max_asset_offset_m()
        self.assertEqual(bucketing._asset_offset_too_far({"asset_offset_m": limit + 1}), limit + 1)
        self.assertIsNone(bucketing._asset_offset_too_far({"asset_offset_m": limit}))
        self.assertIsNone(bucketing._asset_offset_too_far({"asset_offset_m": "far"}))
        self.assertIsNone(bucketing._asset_offset_too_far({"asset_offset_m": None}))
        self.assertIsNone(bucketing._asset_offset_too_far({}))


class RooftopFarOffsetTest(unittest.TestCase):
    def test_far_model_box_holds_a_rooftop_out_after_the_rooftop_checks_pass(self):
        far = _far_offset()
        for match in (MATCH_SOURCE_NONE, MATCH_SOURCE_FCC):
            decision = _decide(match, _rooftop(asset_offset_m=far, **NEAR_BOX))
            self.assertEqual(decision["bucket"], BUCKET_ROOFTOP, msg=match)
            self.assertEqual(decision["holdout_reason"], _offset_reason(far), msg=match)

    def test_near_model_box_is_not_held_for_offset(self):
        for match in (MATCH_SOURCE_NONE, MATCH_SOURCE_FCC):
            decision = _decide(match, _rooftop(**NEAR_BOX))
            self.assertEqual(decision["bucket"], BUCKET_POTENTIAL_UPDATE, msg=match)


class TowerFarOffsetTest(unittest.TestCase):
    def test_far_box_holds_an_imagery_only_tower_in_the_other_bucket(self):
        far = _far_offset()
        decision = _decide(MATCH_SOURCE_NONE, _tower(asset_offset_m=far, **NEAR_BOX))
        self.assertEqual(decision["bucket"], BUCKET_OTHER)
        self.assertEqual(decision["holdout_reason"], _offset_reason(far))

    def test_far_box_does_not_hold_a_db_backed_tower_for_offset(self):
        far = _far_offset()
        decision = _decide(MATCH_SOURCE_FCC, _tower(asset_offset_m=far, **NEAR_BOX))
        self.assertNotEqual(decision["holdout_reason"], _offset_reason(far))
        self.assertEqual(decision["bucket"], BUCKET_POTENTIAL_UPDATE)


class RooftopCellFloorTest(unittest.TestCase):
    """Floor is 0.80 for imagery-only without a hard agree, 0.75 otherwise,
    and 0.65 when a hard agree also comes with a box."""

    def test_floor_depends_on_source_agreement_and_box(self):
        imagery_floor = bucketing.MIN_IMAGERY_ONLY_CELL_CONFIDENCE
        rooftop_floor = bucketing.MIN_ROOFTOP_CELL_CONFIDENCE
        box_floor = bucketing.MIN_ROOFTOP_CELL_CONF_AGREE_BOX
        confs = [
            box_floor - 0.01, box_floor,
            rooftop_floor - 0.01, rooftop_floor,
            imagery_floor - 0.01, imagery_floor,
        ]
        for match in (MATCH_SOURCE_NONE, MATCH_SOURCE_FCC):
            imagery_only = match == MATCH_SOURCE_NONE
            for hard_agree in (True, False):
                for has_box in (True, False):
                    floor = imagery_floor if imagery_only and not hard_agree else rooftop_floor
                    if hard_agree and has_box:
                        floor = min(floor, box_floor)
                    for conf in confs:
                        # A box-less rooftop also needs blank coords: _has_asset_box
                        # counts geocoded lat/lon as a box.
                        geometry = (
                            {"asset_box_2d": BOX} if has_box
                            else {"asset_box_2d": "", "asset_lat": "", "asset_lon": ""}
                        )
                        classified = _rooftop(
                            cell_equipment_confidence=conf,
                            **geometry,
                            **NEAR_BOX,
                            **({} if hard_agree else GEMINI_ONLY),
                        )
                        label = f"{match} hard={hard_agree} box={has_box} conf={conf} floor={floor}"
                        self.assertEqual(
                            bucketing._dual_model_hard_agree(classified), hard_agree, msg=label)
                        self.assertEqual(bucketing._has_asset_box(classified), has_box, msg=label)
                        reason = _decide(match, classified)["holdout_reason"]
                        self.assertEqual(
                            reason == "rooftop_low_cell_confidence", conf < floor,
                            msg=f"{label} reason={reason}")


if __name__ == "__main__":
    unittest.main()
