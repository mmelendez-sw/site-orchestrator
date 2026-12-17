"""Characterization tests for the enrichment/pipeline.py helpers that were simplified.

Each test pins the output of one path. The expected values were taken from the
code before the simplification, so a change in behavior fails here first.
"""

import csv
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from enrichment import pipeline
from enrichment.constants import (
    BUCKET_AUDIT_HOLDOUT,
    BUCKET_AUDIT_UNQUALIFY,
    BUCKET_OTHER,
    BUCKET_POTENTIAL_UPDATE,
    BUCKET_ROOFTOP,
)
from enrichment.mssql import ProximityHit

FIELD = "LLM_Last_Attempted_Date__c"
ATTEMPT_DATE_ON = {"LLM_ATTEMPTED_FIELD": FIELD}
ATTEMPT_DATE_OFF = {"LLM_ATTEMPTED_FIELD": "0"}
UPDATE_FIELDS = ("update_lat", "update_lng", "update_coord_source", "update_site_type")
CONFIRM_BLANKED_FIELDS = (*UPDATE_FIELDS, "update_verified_site", "update_verified_site_source")


def _row(sf_id, bucket=BUCKET_OTHER, status="skipped", reason=""):
    return {"Id": sf_id, "bucket": bucket, "sf_update_status": status, "holdout_reason": reason}


def _mixed_rows():
    """One row of each kind the apply selection has to tell apart."""
    return [
        _row("w1", BUCKET_POTENTIAL_UPDATE, status=""),
        _row("a1", BUCKET_AUDIT_UNQUALIFY, status="pending"),
        _row("ah1", BUCKET_AUDIT_HOLDOUT, status="pending"),
        _row("h1", BUCKET_OTHER, reason="other_reason"),
        _row("t1", BUCKET_OTHER, reason="sql_error"),
        _row("n1", BUCKET_OTHER, reason="nearmap_budget"),
        _row("d1", BUCKET_OTHER, status="updated", reason="other_reason"),
        _row("p1", BUCKET_POTENTIAL_UPDATE, status="updated"),
        _row("x1", BUCKET_ROOFTOP, reason="rooftop_no_cell"),
    ]


def _ids(rows):
    return [row["Id"] for row in rows]


class CollectApplyRowsTests(unittest.TestCase):
    WRITES = ["w1", "a1", "ah1"]

    @patch.dict(os.environ, ATTEMPT_DATE_OFF)
    def test_writes_then_dequeued_holdouts(self):
        # Pinned as-is: with holdouts dequeued, audit rows are listed twice (the
        # dequeue pass tests bucket != potential_update, which audit buckets pass).
        # Fixing it changes the Salesforce write count, so it is an owner decision.
        rows = _mixed_rows()
        out = pipeline._collect_apply_rows(rows, dequeue_holdouts=True)
        self.assertEqual(_ids(out), ["w1", "a1", "ah1", "a1", "ah1", "h1", "x1"])
        self.assertFalse(any("attempt_only" in row for row in rows))

    @patch.dict(os.environ, ATTEMPT_DATE_OFF)
    def test_db_only_leave_failures_and_no_dequeue_keep_holdouts_queued(self):
        for kwargs in (
            {"dequeue_holdouts": True, "db_only": True},
            {"dequeue_holdouts": True, "leave_failures": True},
            {"dequeue_holdouts": False},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(_ids(pipeline._collect_apply_rows(_mixed_rows(), **kwargs)), self.WRITES)

    @patch.dict(os.environ, ATTEMPT_DATE_ON)
    def test_attempt_date_stamps_each_remaining_holdout_once(self):
        rows = _mixed_rows()
        out = pipeline._collect_apply_rows(rows, dequeue_holdouts=False)
        self.assertEqual(_ids(out), ["w1", "a1", "ah1", "h1", "x1"])
        self.assertEqual({row["Id"] for row in rows if "attempt_only" in row}, {"h1", "x1"})
        self.assertIs(next(row for row in rows if row["Id"] == "h1")["attempt_only"], True)

    @patch.dict(os.environ, ATTEMPT_DATE_ON)
    def test_dequeued_holdouts_are_not_flagged_attempt_only(self):
        rows = _mixed_rows()
        out = pipeline._collect_apply_rows(rows, dequeue_holdouts=True)
        self.assertEqual(_ids(out), ["w1", "a1", "ah1", "a1", "ah1", "h1", "x1"])  # audit duplicate, see above
        self.assertFalse(any("attempt_only" in row for row in rows))

    @patch.dict(os.environ, ATTEMPT_DATE_ON)
    def test_leave_failures_or_db_only_still_stamp_the_attempt_date(self):
        for kwargs in (
            {"dequeue_holdouts": True, "leave_failures": True},
            {"dequeue_holdouts": True, "db_only": True},
        ):
            with self.subTest(kwargs=kwargs):
                rows = _mixed_rows()
                out = pipeline._collect_apply_rows(rows, **kwargs)
                self.assertEqual(_ids(out), ["w1", "a1", "ah1", "h1", "x1"])
                self.assertEqual({row["Id"] for row in rows if "attempt_only" in row}, {"h1", "x1"})

    @patch.dict(os.environ, ATTEMPT_DATE_ON)
    def test_transient_holdouts_never_join_the_selection(self):
        out = pipeline._collect_apply_rows(_mixed_rows(), dequeue_holdouts=False)
        self.assertNotIn("t1", _ids(out))
        self.assertNotIn("n1", _ids(out))

    @patch.dict(os.environ, ATTEMPT_DATE_ON)
    def test_eligibility_check_flags_the_row_it_approves(self):
        holdout = _row("h9", reason="other_reason")
        self.assertTrue(pipeline._row_eligible_for_apply(holdout, dequeue_holdouts=False))
        self.assertIs(holdout["attempt_only"], True)
        transient = _row("t9", reason="sql_error")
        self.assertFalse(pipeline._row_eligible_for_apply(transient, dequeue_holdouts=False))
        self.assertNotIn("attempt_only", transient)


class RunStateFinishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run"

    def _finish(self, rows):
        state = pipeline._RunState(
            sf_client=None, run_dir=self.run_dir, apply=False, verbose=False, total=len(rows),
            eligible=lambda row: False, write_holdout=True, error_holdout=True, sink=None, compact=False,
        )
        with patch.object(pipeline, "record_nearmap_usage"), \
                patch.object(pipeline, "utc_now_iso", return_value="2026-12-17T00:00:00Z"):
            for row in rows:
                state.finish(row, elapsed_s=0.0)
        state.close()
        return state.detail_rows

    def test_write_buckets_are_pending_and_every_other_bucket_is_skipped(self):
        rows = [
            {"Id": "w", "bucket": BUCKET_POTENTIAL_UPDATE},
            {"Id": "a", "bucket": BUCKET_AUDIT_UNQUALIFY},
            {"Id": "b", "bucket": BUCKET_AUDIT_HOLDOUT},
            {"Id": "r", "bucket": BUCKET_ROOFTOP},
            {"Id": "o", "bucket": BUCKET_OTHER},
            {"Id": "n"},
        ]
        out = self._finish(rows)
        self.assertEqual(
            [(row["Id"], row["sf_update_status"]) for row in out],
            [("w", "pending"), ("a", "pending"), ("b", "pending"),
             ("r", "skipped"), ("o", "skipped"), ("n", "skipped")],
        )
        self.assertTrue(all(row["attempted_at"] == "2026-12-17T00:00:00Z" for row in out))
        with (self.run_dir / "enrichment_detail.csv").open(newline="", encoding="utf-8") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), len(rows))


def _pin_site(sf_id, lat, lng):
    return {"Id": sf_id, "Site_Latitude__c": lat, "Site_Longitude__c": lng}


PIN_SITES = [
    _pin_site("A", 30.1, -97.1),
    _pin_site("B", None, -97.2),       # no pin
    _pin_site("A", 30.3, -97.3),       # same Id again: later pin wins, first position kept
    _pin_site("", 30.4, -97.4),        # no Id
    _pin_site("C", 0.0, 0.0),          # Null Island default
    _pin_site("D", "30.5", "-97.5"),   # text coordinates still parse
]
PIN_POINTS = [("A", (30.3, -97.3)), ("D", (30.5, -97.5))]


class PrefetchPinTests(unittest.TestCase):
    @patch.dict(os.environ, {"REGISTRY_DENSITY": "1"})
    @patch.object(pipeline, "registry_density_bulk", return_value={"A": 2})
    def test_density_gets_one_pin_per_id_in_first_seen_order(self, density):
        out = pipeline._prefetch_density(PIN_SITES, {"cursor": object()}, verbose=False)
        self.assertEqual(list(density.call_args.args[1].items()), PIN_POINTS)
        self.assertEqual(out["A"]["registry_density"], 2)
        self.assertEqual(set(out), {"A"})

    @patch.object(pipeline, "registry_density_bulk", return_value={})
    def test_density_is_skipped_without_a_cursor_or_when_disabled(self, density):
        self.assertEqual(pipeline._prefetch_density(PIN_SITES, {"cursor": None}, verbose=False), {})
        with patch.dict(os.environ, {"REGISTRY_DENSITY": "0"}):
            self.assertEqual(pipeline._prefetch_density(PIN_SITES, {"cursor": object()}, verbose=False), {})
        density.assert_not_called()

    def test_signals_get_the_same_points(self):
        bulk_return = {"A": {"signal_strength": "strong"}}
        with patch("enrichment.signals.signals_enabled", return_value=True), \
                patch("enrichment.signals.collect_signals_bulk", return_value=bulk_return) as bulk:
            out = pipeline._prefetch_signals(PIN_SITES, {"cursor": "CUR"}, verbose=False)
        self.assertEqual(list(bulk.call_args.args[0].items()), PIN_POINTS)
        self.assertEqual(bulk.call_args.kwargs, {"cursor": "CUR"})
        self.assertEqual(out, bulk_return)


class ConsistencyCheckOutcomeTests(unittest.TestCase):
    base = {"classify_lat": 40.0, "classify_lng": -74.0, "bucket": BUCKET_POTENTIAL_UPDATE,
            "update_site_type": "Rooftop"}
    kwargs = {"site_id": "a0Z1", "lat": 40.0, "lon": -74.0, "chip_dir": "C:/tmp/chips", "verbose": False}

    def _check(self, first_type, classify_fn):
        classified = {"site_type": first_type, "cell_equipment": True}
        return pipeline._consistency_check(None, classify_fn, self.kwargs, dict(self.base), classified,
                                           verbose=False)

    def test_failed_second_pass_stays_queued_for_rooftop(self):
        def classify_fn(**_kwargs):
            raise RuntimeError("429 Too Many Requests")

        out = self._check("rooftop", classify_fn)
        self.assertEqual(
            (out["bucket"], out["holdout_reason"], out["consistency_check"], out["cell_equipment"]),
            (BUCKET_ROOFTOP, "classify_error", "error", True),
        )
        self.assertEqual(out["consistency_second"], f"{BUCKET_OTHER}::consistency_failed: 429 Too Many Requests")
        self.assertEqual(out["update_site_type"], "")

    def test_failed_second_pass_stays_queued_for_tower(self):
        def classify_fn(**_kwargs):
            raise RuntimeError("timeout")

        out = self._check("tower", classify_fn)
        self.assertEqual((out["bucket"], out["holdout_reason"], out["consistency_check"]),
                         (BUCKET_OTHER, "classify_error", "error"))

    def test_disagreeing_tower_is_held_in_the_other_bucket(self):
        def classify_fn(**_kwargs):
            return {"site_type": "rooftop", "cell_equipment": True}

        with patch.object(pipeline, "_bucket", return_value={"bucket": BUCKET_OTHER, "holdout_reason": "other_reason",
                                                             "update_site_type": ""}):
            out = self._check("tower", classify_fn)
        self.assertEqual((out["bucket"], out["holdout_reason"], out["consistency_check"]),
                         (BUCKET_OTHER, "consistency_disagree", "disagree"))
        self.assertEqual(out["consistency_second"], f"{BUCKET_OTHER}:rooftop:other_reason")

    def test_disagreeing_rooftop_is_held_in_the_rooftop_bucket(self):
        def classify_fn(**_kwargs):
            return {"site_type": "tower", "cell_equipment": True}

        with patch.object(pipeline, "_bucket", return_value={"bucket": BUCKET_OTHER, "holdout_reason": "other_reason",
                                                             "update_site_type": ""}):
            out = self._check("rooftop", classify_fn)
        self.assertEqual((out["bucket"], out["holdout_reason"], out["consistency_check"]),
                         (BUCKET_ROOFTOP, "consistency_disagree", "disagree"))


class SummaryCsvTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run"

    def test_review_rows_carry_the_chip_folder(self):
        flagged = pipeline._base_row({"Id": "a1"})
        flagged["registry_review"] = "possible stealth host"
        write = pipeline._base_row({"Id": "a2"})
        write["bucket"] = BUCKET_POTENTIAL_UPDATE
        self.assertEqual(pipeline._write_summary_csvs(self.run_dir, [flagged, write]), (1, 1))
        with (self.run_dir / pipeline.REVIEW_CSV).open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(
            [(row["Id"], row["review_reason"], row["chip_dir"]) for row in rows],
            [("a1", "possible stealth host", str(self.run_dir / "chips"))],
        )


class StampMatchTests(unittest.TestCase):
    COLUMNS = (
        "match_source", "match_distance_m", "match_selection_reason", "match_candidate_count",
        "match_runner_up_gap_m", "match_record_id", "match_asr_number", "match_asset_type",
        "match_sources", "classify_lat", "classify_lng", "classify_coord_source",
    )

    def _stamped(self, hit):
        base = pipeline._base_row({"Id": "a1"})
        pipeline._stamp_match(base, hit)
        return {key: base[key] for key in self.COLUMNS}

    def test_registry_hit_columns(self):
        hit = ProximityHit(source="FCC", distance_m=12.3456, latitude=30.2, longitude=-97.7, record_id="R1",
                           asr_number="ASR1", asset_type="Monopole", selection_reason="nearest",
                           candidate_count=2, runner_up_gap_m=7.5)
        self.assertEqual(self._stamped(hit), {
            "match_source": "FCC", "match_distance_m": 12.35, "match_selection_reason": "nearest",
            "match_candidate_count": 2, "match_runner_up_gap_m": 7.5, "match_record_id": "R1",
            "match_asr_number": "ASR1", "match_asset_type": "Monopole", "match_sources": "FCC",
            "classify_lat": 30.2, "classify_lng": -97.7, "classify_coord_source": "db:FCC",
        })

    def test_sources_lists_every_registry_but_match_source_stays_the_hit_source(self):
        fcc = ProximityHit(source="FCC", distance_m=5.0, latitude=30.2, longitude=-97.7)
        tower = ProximityHit(source="TowerSource", distance_m=5.0, latitude=30.2, longitude=-97.7)
        hit = ProximityHit(source="FCC", distance_m=5.0, latitude=30.2, longitude=-97.7, members=(fcc, tower))
        stamped = self._stamped(hit)
        self.assertEqual((stamped["match_source"], stamped["match_sources"], stamped["classify_coord_source"]),
                         ("FCC", "FCC+TowerSource", "db:FCC"))

    def test_hit_without_a_sources_attribute_falls_back_to_its_source(self):
        hit = SimpleNamespace(source="TowerSource", distance_m=4.0, latitude=30.2, longitude=-97.7,
                              record_id=None, asr_number=None, asset_type=None, selection_reason=None,
                              candidate_count=None, runner_up_gap_m=None)
        stamped = self._stamped(hit)
        self.assertEqual((stamped["match_sources"], stamped["match_source"], stamped["classify_coord_source"]),
                         ("TowerSource", "TowerSource", "db:TowerSource"))
        self.assertEqual((stamped["match_candidate_count"], stamped["match_runner_up_gap_m"],
                          stamped["match_record_id"]), ("", "", ""))


def _with_registry_update(**extra):
    base = pipeline._base_row({"Id": "a1"})
    base.update(update_lat=30.0, update_lng=-97.0, update_coord_source="db:FCC", update_site_type="Monopole",
                update_verified_site=True, update_verified_site_source="Competitor X", **extra)
    return base


class RegistryUpdateFieldTests(unittest.TestCase):
    def test_keep_existing_blanks_the_update_and_keeps_the_type(self):
        base = _with_registry_update()
        pipeline._keep_existing_fields(base, {"Id": "a1", "Site_Type__c": "Monopole",
                                              "Verified_Site_Source__c": "Competitor X"})
        self.assertEqual(base["site_type_kept"], "Monopole")
        self.assertEqual([base[key] for key in (*UPDATE_FIELDS, "update_verified_site_source")], ["", "", "", "", ""])
        self.assertIs(base["update_verified_site"], True)

    def test_keep_existing_keeps_the_verified_source_when_the_site_has_none(self):
        base = _with_registry_update()
        pipeline._keep_existing_fields(base, {"Id": "a1", "Site_Type__c": "Monopole"})
        self.assertEqual(base["update_verified_site_source"], "Competitor X")
        self.assertEqual(base["update_site_type"], "")

    def test_keep_existing_does_nothing_for_an_untyped_site(self):
        base = _with_registry_update()
        pipeline._keep_existing_fields(base, {"Id": "a1", "Site_Type__c": ""})
        self.assertFalse(base.get("site_type_kept"))
        self.assertEqual((base["update_lat"], base["update_site_type"]), (30.0, "Monopole"))

    def test_naip_confirm_on_the_registry_point_keeps_the_write_for_a_typed_site(self):
        base = _with_registry_update(registry_review="possible stealth host")
        base.update(bucket=BUCKET_POTENTIAL_UPDATE, asset_offset_m=5.0)
        prep = pipeline.PreparedSite(base=base, site={"Id": "a1", "Site_Type__c": "Monopole",
                                                      "Verified_Site_Source__c": "Competitor X"})
        pipeline._settle_naip_confirm(prep)
        self.assertEqual((base["naip_confirm"], base["holdout_reason"], base["registry_review"]),
                         ("confirmed", "naip_confirmed_registry", ""))
        self.assertEqual((base["bucket"], base["site_type_kept"], base["update_site_type"]),
                         (BUCKET_POTENTIAL_UPDATE, "Monopole", ""))

    def _settle_miss(self, **base_overrides):
        base = _with_registry_update()
        base.update(**base_overrides)
        pipeline._settle_naip_confirm(pipeline.PreparedSite(base=base, site={"Id": "a1"}))
        return base

    def test_naip_miss_off_the_registry_point_blanks_every_update_field(self):
        base = self._settle_miss(bucket=BUCKET_POTENTIAL_UPDATE, asset_offset_m=35.4)
        self.assertEqual(base["naip_confirm"], "not_confirmed:box_35m_off_registry_point")
        self.assertEqual((base["bucket"], base["holdout_reason"]), (BUCKET_OTHER, "db_only_no_unique_hit"))
        self.assertEqual([base[key] for key in CONFIRM_BLANKED_FIELDS], [""] * len(CONFIRM_BLANKED_FIELDS))

    def test_naip_miss_without_an_asset_box_and_non_write_reasons(self):
        self.assertEqual(self._settle_miss(bucket=BUCKET_POTENTIAL_UPDATE, asset_offset_m=None)["naip_confirm"],
                         "not_confirmed:no_asset_box")
        other = self._settle_miss(bucket=BUCKET_OTHER, holdout_reason="some_reason")
        self.assertEqual(other["naip_confirm"], "not_confirmed:some_reason")

    def test_unique_hit_stamp_keeps_the_registry_update_without_keep_existing(self):
        base = pipeline._base_row({"Id": "a1"})
        base["match_source"] = "FCC"
        hit = ProximityHit(source="FCC", distance_m=3.0, latitude=30.2, longitude=-97.7, asset_type="Monopole")
        pipeline._stamp_unique_db_update(base, hit, 30.2, -97.7)
        self.assertEqual((base["bucket"], base["holdout_reason"]), (BUCKET_POTENTIAL_UPDATE, "skip_classify_db_hit"))
        self.assertEqual((base["update_lat"], base["update_lng"], base["update_coord_source"]),
                         (30.2, -97.7, "db:FCC"))
        self.assertEqual(base["update_site_type"], base["db_site_type"])
        self.assertIs(base["update_verified_site"], True)
        self.assertFalse(base.get("site_type_kept"))

    def test_unique_hit_stamp_with_keep_existing_keeps_the_typed_site(self):
        base = pipeline._base_row({"Id": "a1"})
        base["match_source"] = "FCC"
        hit = ProximityHit(source="FCC", distance_m=3.0, latitude=30.2, longitude=-97.7, asset_type="Monopole")
        pipeline._stamp_unique_db_update(base, hit, 30.2, -97.7, keep_existing=True,
                                         existing_site_type="Rooftop", existing_source="Competitor X")
        self.assertEqual((base["site_type_kept"], base["naip_site_type"]), ("Rooftop", "rooftop"))
        self.assertEqual([base[key] for key in (*UPDATE_FIELDS, "update_verified_site_source")], ["", "", "", "", ""])
        self.assertIs(base["update_verified_site"], True)

    def test_keep_existing_without_a_source_keeps_the_verified_source(self):
        base = pipeline._base_row({"Id": "a1"})
        base["match_source"] = "FCC"
        hit = ProximityHit(source="FCC", distance_m=3.0, latitude=30.2, longitude=-97.7, asset_type="Monopole")
        pipeline._stamp_unique_db_update(base, hit, 30.2, -97.7, keep_existing=True,
                                         existing_site_type="Rooftop", existing_source="")
        self.assertEqual(base["site_type_kept"], "Rooftop")
        self.assertTrue(base["update_verified_site_source"])


class DbOnlyTypedSiteTests(unittest.TestCase):
    @patch.object(pipeline, "geocode_census", return_value=None)
    def test_typed_site_with_a_unique_registry_hit_keeps_its_type(self, _census):
        hit = ProximityHit(source="FCC", distance_m=3.0, latitude=30.2, longitude=-97.7,
                           asset_type="Monopole", distance_to_pin_m=3.0)
        site = {"Id": "a1", "Site_Latitude__c": 30.2, "Site_Longitude__c": -97.7,
                "Site_Type__c": "Monopole", "Verified_Site_Source__c": "Competitor X"}
        with patch.object(pipeline, "find_proximity_hit", return_value=hit):
            prep = pipeline._prepare_site(site, cursor=None, sql_state=None, max_m=100.0, skip_classify=False,
                                          db_only=True, verbose=False)
        base = prep.base
        self.assertTrue(prep.done)
        self.assertEqual((base["bucket"], base["holdout_reason"]), (BUCKET_POTENTIAL_UPDATE, "skip_classify_db_hit"))
        self.assertEqual((base["site_type_kept"], base["naip_site_type"]), ("Monopole", "tower"))
        self.assertEqual((base["update_site_type"], base["update_verified_site_source"]), ("", ""))


if __name__ == "__main__":
    unittest.main()
