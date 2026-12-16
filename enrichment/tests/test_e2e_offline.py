"""End-to-end run with the real classifier and pipeline; only network edges are faked.

Gemini / Claude / NAIP / Nearmap / OSM / Salesforce / Azure SQL are stubbed
at their transport boundary, so this exercises prompt + schema building,
view trimming, tier gates, dual-model confirm, bucketing, Salesforce apply,
the detail CSV, and the metrics ledger exactly as a live run would.
"""

from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from enrichment.constants import DETAIL_CSV

GEO = {"crs": "EPSG:26916", "x_min": 0.0, "x_max": 300.0, "y_min": 0.0, "y_max": 300.0,
       "chip_m": 300.0}
NAIP_META = {"image_date": "2025-06-01", "naip_year": "2025", "image_age_years": 1.0,
             "naip_chip_m": 300.0}

TOWER_ID = "a0ZE2ETOWER00001"
ROOF_ID = "a0ZE2EROOF000001"
OTHER_ID = "a0ZE2EOTHER00001"  # empty lot the first pass locks
OPEN_LOT_ID = "a0ZE2EOPEN00001"  # empty lot the first pass does not lock
VERT_TOWER_ID = "a0ZE2EVERTTOWER01"  # tower the Vert view alone locks
VERT_REFUSED_ID = "a0ZE2EVERTREFUSE"  # tower whose Vert view shows no gear; the oblique shows it

REPLIES = {
    TOWER_ID: {
        "naip": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.9,
                 "site_evidence": "monopole with long shadow", "cell_equipment": True,
                 "cell_equipment_confidence": 0.9, "cell_equipment_evidence": "sector antennas",
                 "cell_gear_kind": "sector_panel"},
        "nearmap": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.93,
                    "site_evidence": "monopole", "cell_equipment": True,
                    "cell_equipment_confidence": 0.92,
                    "cell_equipment_evidence": "three sector antenna panels on the monopole",
                    "cell_gear_kind": "sector_panel", "asset_box_2d": [430, 440, 560, 560],
                    "asset_view": "Nearmap top-down"},
    },
    ROOF_ID: {
        "naip": {"site_type": "rooftop", "site_confidence": 0.8, "site_evidence": "flat roof",
                 "cell_equipment": True, "cell_equipment_confidence": 0.8,
                 "cell_equipment_evidence": "possible panels", "cell_gear_kind": "unclear"},
        "nearmap": {"site_type": "rooftop", "site_confidence": 0.85,
                    "site_evidence": "commercial roof with parapet",
                    "cell_equipment": True, "cell_equipment_confidence": 0.9,
                    "cell_equipment_evidence": "North oblique shows sector panel antennas on the parapet",
                    "cell_gear_kind": "sector_panel", "asset_box_2d": [420, 430, 520, 540],
                    "asset_view": "Nearmap oblique (North)"},
    },
    OTHER_ID: {
        "naip": {"site_type": "other", "site_confidence": 0.6, "site_evidence": "open lot",
                 "cell_equipment": False, "cell_equipment_confidence": 0.1,
                 "cell_equipment_evidence": "", "cell_gear_kind": "unclear"},
        "nearmap": {"site_type": "other", "site_confidence": 0.93,
                    "site_evidence": "gravel lot, no structure",
                    "cell_equipment": False, "cell_equipment_confidence": 0.1,
                    "cell_equipment_evidence": "", "cell_gear_kind": "unclear"},
    },
    OPEN_LOT_ID: {
        "naip": {"site_type": "other", "site_confidence": 0.6, "site_evidence": "open lot",
                 "cell_equipment": False, "cell_equipment_confidence": 0.1,
                 "cell_equipment_evidence": "", "cell_gear_kind": "unclear"},
        "nearmap": {"site_type": "other", "site_confidence": 0.8,
                    "site_evidence": "gravel lot, unclear",
                    "cell_equipment": False, "cell_equipment_confidence": 0.1,
                    "cell_equipment_evidence": "", "cell_gear_kind": "unclear"},
    },
    VERT_TOWER_ID: {
        "naip": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.9,
                 "site_evidence": "monopole with long shadow", "cell_equipment": True,
                 "cell_equipment_confidence": 0.9, "cell_equipment_evidence": "sector antennas",
                 "cell_gear_kind": "sector_panel"},
        "nearmap": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.93,
                    "site_evidence": "monopole", "cell_equipment": True,
                    "cell_equipment_confidence": 0.92,
                    "cell_equipment_evidence": "three sector antenna panels on the monopole",
                    "cell_gear_kind": "sector_panel", "asset_box_2d": [430, 440, 560, 560],
                    "asset_view": "Nearmap top-down"},
    },
    VERT_REFUSED_ID: {
        "naip": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.9,
                 "site_evidence": "monopole with long shadow", "cell_equipment": True,
                 "cell_equipment_confidence": 0.9, "cell_equipment_evidence": "sector antennas",
                 "cell_gear_kind": "sector_panel"},
        # Seen from above the pole shows no gear; the North oblique shows the antennas.
        "nearmap_vert": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.9,
                         "site_evidence": "pole seen from above, gear not visible", "cell_equipment": False,
                         "cell_equipment_confidence": 0.3, "cell_equipment_evidence": "",
                         "cell_gear_kind": "unclear"},
        "nearmap": {"site_type": "tower", "tower_subtype": "monopole", "site_confidence": 0.93,
                    "site_evidence": "monopole", "cell_equipment": True,
                    "cell_equipment_confidence": 0.92,
                    "cell_equipment_evidence": "three sector antenna panels on the monopole",
                    "cell_gear_kind": "sector_panel", "asset_box_2d": [430, 440, 560, 560],
                    "asset_view": "Nearmap oblique (North)"},
    },
}


EMPTY_LOTS = (OTHER_ID, OPEN_LOT_ID)
# Claude's answer for the empty lots: an empty lot again (no gear, so no rooftop is confirmed).
_EMPTY_LOT_CLAUDE = {"site_type": "other", "site_confidence": 0.8,
                     "site_evidence": "gravel lot, no structure", "cell_equipment": False,
                     "cell_equipment_confidence": 0.1, "cell_equipment_evidence": "",
                     "cell_gear_kind": "unclear"}


class _GeminiModels:
    def __init__(self, log):
        self.log = log

    def generate_content(self, *, model, contents, config):
        labels = [c for c in contents if isinstance(c, str) and c.startswith("View: ")]
        images = [c for c in contents if not isinstance(c, str)]
        assert images, "every Gemini call carries images"
        assert config.response_schema is not None
        site = _current_site(contents)
        stage = "nearmap" if any("Nearmap" in label for label in labels) else "naip"
        # A Vert-only call gets the site's top-down reply when it has one.
        if (stage == "nearmap" and "nearmap_vert" in REPLIES[site]
                and not any("oblique" in label.lower() for label in labels)):
            stage = "nearmap_vert"
        self.log.append((site, stage, model))

        class Resp:
            text = json.dumps(REPLIES[site][stage])

        return Resp()


def _current_site(contents) -> str:
    return _SITE_BY_THREAD.get("site", TOWER_ID)


_SITE_BY_THREAD: dict[str, str] = {}


class _ClaudeMessages:
    def __init__(self, log):
        self.log = log

    def create(self, *, model, max_tokens, tools, tool_choice, messages):
        content = messages[0]["content"]
        assert any(block.get("type") == "image" for block in content)
        self.log.append((_SITE_BY_THREAD.get("site"), model))

        class Block:
            type = "tool_use"
            name = tool_choice["name"]
            empty_lot = _SITE_BY_THREAD.get("site") in EMPTY_LOTS
            input = _EMPTY_LOT_CLAUDE if empty_lot else {"site_type": "rooftop", "site_confidence": 0.9,
                     "site_evidence": "roof with antennas", "cell_equipment": True,
                     "cell_equipment_confidence": 0.9,
                     "cell_equipment_evidence": "sector panels visible in the crop",
                     "cell_gear_kind": "sector_panel",
                     # Rooftops are confirmed by Claude's own localize box (IoU vs Gemini).
                     "asset_box_2d": [425, 435, 525, 545], "asset_view": "Nearmap oblique (North)"}

        class Resp:
            content = [Block()]

        return Resp()


class _FakeClients(dict):
    def __init__(self, gemini_log, claude_log):
        super().__init__()
        gemini = type("G", (), {})()
        gemini.models = _GeminiModels(gemini_log)
        claude = type("C", (), {})()
        claude.messages = _ClaudeMessages(claude_log)
        self["gemini"] = gemini
        self["claude"] = claude


class _SObject:
    def __init__(self):
        self.calls = []

    def update(self, record_id, payload):
        self.calls.append((record_id, dict(payload)))
        return 204


class _SF:
    def __init__(self):
        self.Site__c = _SObject()

    def query_all(self, soql):  # stage guard lookup: no Qualified (Converted) sites here
        return {"records": []}


class _Client:
    def __init__(self):
        self.sf = _SF()


class _EmptySql:
    class _Cursor:
        description = []

        def execute(self, *_a, **_k):
            self.description = [("ID",)] if "fcctowerdata" in " ".join(_a[0].split()).lower() else [("operator_site_identifier",)]  # noqa: E501

        def fetchall(self):
            return []

    def cursor(self):
        return self._Cursor()

    def close(self):
        pass


def _img(color: str, size=(512, 512)) -> Image.Image:
    return Image.new("RGB", size, color)


def _fake_chip(lat, lon, chip_m):
    return _img("gray"), dict(NAIP_META, naip_chip_m=chip_m), dict(GEO, chip_m=chip_m)


def _fake_nearmap(lat, lon, chip_m=100, views=None, **_kwargs):
    names = views if views is not None else ["Vert", "North", "East"]
    return {name: _img("white" if name == "Vert" else "silver") for name in names}, "2026-05-01"


class OfflineEndToEndTests(unittest.TestCase):
    def test_tower_and_rooftop_sites_classify_bucket_and_apply(self):
        import enrichment.metrics as metrics_mod
        from classifier import llm
        from enrichment import naip_classify
        from enrichment.pipeline import run_enrichment

        gemini_log: list = []
        claude_log: list = []
        clients = _FakeClients(gemini_log, claude_log)
        sf = _Client()

        def classify(**kwargs):
            _SITE_BY_THREAD["site"] = kwargs["site_id"]
            return naip_classify.classify_site_imagery(**kwargs)

        sites = [
            {"Id": TOWER_ID, "Site_Latitude__c": 43.0, "Site_Longitude__c": -89.0,
             "Stage__c": "Outreach - Verified"},
            {"Id": ROOF_ID, "Site_Latitude__c": 44.0, "Site_Longitude__c": -88.0,
             "Stage__c": "Outreach - Verified"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "NEARMAP_API_KEY": "x",
                "METRICS_SQL": "0",
                "SITE_ORCHESTRATOR_DATA": tmp,
                "NEARMAP_TIERED": "1",
                "BIFURCATED_AI": "1",
                "GEMINI_ONLY": "0",
                "NAIP_ONLY": "0",
                "OSM_PREFILTER": "0",
            }
            old_dir = metrics_mod.metrics_dir
            metrics_mod.metrics_dir = lambda: root
            try:
                with patch.dict(os.environ, env), \
                        patch("classifier.imagery.fetch_chip", side_effect=_fake_chip), \
                        patch("classifier.imagery.fetch_nearmap_views", side_effect=_fake_nearmap), \
                        patch("classifier.asset_classifier.fetch_nearmap_views", side_effect=_fake_nearmap), \
                        patch("enrichment.osm_prefilter.lookup_osm_features",
                              return_value={"ok": False}), \
                        patch.object(naip_classify, "_build_clients", return_value=clients), \
                        patch.object(llm, "GEMINI_LIMITER", llm.RateLimiter(0)), \
                        patch.object(llm, "CLAUDE_LIMITER", llm.RateLimiter(0)):
                    summary = run_enrichment(
                        sf_client=sf,
                        sql_connection=_EmptySql(),
                        run_dir=root / "run",
                        sites=sites,
                        classify_fn=classify,
                        apply=True,
                        dequeue_holdouts=True,
                        verbose=False,
                        workers=1,
                    )
            finally:
                metrics_mod.metrics_dir = old_dir
            with (root / "run" / DETAIL_CSV).open(newline="", encoding="utf-8") as handle:
                detail = {row["Id"]: row for row in csv.DictReader(handle)}
            chips = sorted(p.name for p in (root / "run" / "chips").iterdir())

        tower, roof = detail[TOWER_ID], detail[ROOF_ID]
        # Tower: NAIP screen + Flash confirm, then Nearmap Vert alone locks it (no Claude,
        # and no oblique bought: NEARMAP_VERT_TOWER_FIRST is on by default).
        self.assertEqual(tower["bucket"], "potential_update")
        self.assertEqual(tower["update_site_type"], "Monopole")
        self.assertEqual(tower["nearmap_tier"], "vert_only")
        self.assertEqual(tower["dual_model_resolution"], "gemini_strong_solo")
        self.assertEqual(tower["sf_update_status"], "updated")
        # Rooftop: Nearmap obliques + a confident, named, unhedged Claude crop yes.
        self.assertEqual(roof["bucket"], "potential_update", roof["holdout_reason"])
        self.assertEqual(roof["update_site_type"], "Rooftop")
        self.assertEqual(roof["dual_model_resolution"], "agree_crop")
        self.assertEqual(roof["update_verified_site_source"], "NearMap")
        self.assertEqual(roof["sf_update_status"], "updated")
        self.assertTrue(any(site == ROOF_ID for site, _model in claude_log))
        self.assertFalse(any(site == TOWER_ID for site, _model in claude_log))
        stages = {(site, stage) for site, stage, _m in gemini_log}
        self.assertIn((TOWER_ID, "naip"), stages)
        self.assertIn((ROOF_ID, "nearmap"), stages)
        self.assertIn(f"{ROOF_ID}_nearmap_north.jpg", chips)
        written = {call[0]: call[1] for call in sf.sf.Site__c.calls}
        self.assertEqual(written[ROOF_ID]["Site_Type__c"], "Rooftop")
        self.assertTrue(written[TOWER_ID]["LLM_Classified__c"])
        self.assertEqual(summary["kpis"]["unique_sites"], 2)
        self.assertEqual(summary["kpis"]["written_sites"], 2)


ROOF_SITE = {"Id": ROOF_ID, "Site_Latitude__c": 44.0, "Site_Longitude__c": -88.0,
             "Stage__c": "Outreach - Verified"}


class ObliqueStopEndToEndTests(unittest.TestCase):
    """Obliques are bought one at a time, and buying stops once the write gate accepts."""

    def _run(self, sites, *, env_extra=None, veto=None, vert_lock=None):
        """``veto``: None (Claude agrees), "until_east" (refuses any confirm with no
        East view) or "always" (refuses every confirm)."""
        import enrichment.metrics as metrics_mod
        from classifier import asset_classifier as ac
        from classifier import llm
        from enrichment import naip_classify
        from enrichment.pipeline import run_enrichment

        gemini_log: list = []
        claude_log: list = []
        clients = _FakeClients(gemini_log, claude_log)
        sf = _Client()
        fetched: list = []

        def record_nearmap(lat, lon, chip_m=100, views=None, **kwargs):
            fetched.append(None if views is None else list(views))
            return _fake_nearmap(lat, lon, chip_m=chip_m, views=views, **kwargs)

        real_confirm = ac.confirm_rooftop_cell_with_claude

        def confirm(res, clients_, views, **kwargs):
            out, dual, agree = real_confirm(res, clients_, views, **kwargs)
            east_in_view = any("East" in str(label) for label, _img in views)
            if veto == "always" or (veto == "until_east" and not east_in_view):
                return (dict(out, dual_model_resolution="claude_veto", cell_models_agree=False),
                        "claude_veto", False)
            return out, dual, agree

        def classify(**kwargs):
            _SITE_BY_THREAD["site"] = kwargs["site_id"]
            return naip_classify.classify_site_imagery(**kwargs)

        env = {
            "NEARMAP_API_KEY": "x",
            "METRICS_SQL": "0",
            "NEARMAP_TIERED": "1",
            "BIFURCATED_AI": "1",
            "GEMINI_ONLY": "0",
            "NAIP_ONLY": "0",
            "OSM_PREFILTER": "0",
            **(env_extra or {}),
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env["SITE_ORCHESTRATOR_DATA"] = tmp
            old_dir = metrics_mod.metrics_dir
            metrics_mod.metrics_dir = lambda: root
            try:
                with patch.dict(os.environ, env), \
                        patch("classifier.imagery.fetch_chip", side_effect=_fake_chip), \
                        patch("classifier.imagery.fetch_nearmap_views", side_effect=record_nearmap), \
                        patch("classifier.asset_classifier.fetch_nearmap_views", side_effect=record_nearmap), \
                        patch("enrichment.osm_prefilter.lookup_osm_features",
                              return_value={"ok": False}), \
                        patch.object(naip_classify, "_build_clients", return_value=clients), \
                        patch.object(llm, "GEMINI_LIMITER", llm.RateLimiter(0)), \
                        patch.object(llm, "CLAUDE_LIMITER", llm.RateLimiter(0)), \
                        patch.object(ac, "confirm_rooftop_cell_with_claude", new=confirm), \
                        patch.object(naip_classify, "vert_only_tower_locks",
                                     new=vert_lock or naip_classify.vert_only_tower_locks):
                    summary = run_enrichment(
                        sf_client=sf,
                        sql_connection=_EmptySql(),
                        run_dir=root / "run",
                        sites=sites,
                        classify_fn=classify,
                        apply=True,
                        dequeue_holdouts=True,
                        verbose=False,
                        workers=1,
                    )
            finally:
                metrics_mod.metrics_dir = old_dir
            with (root / "run" / DETAIL_CSV).open(newline="", encoding="utf-8") as handle:
                detail = {row["Id"]: row for row in csv.DictReader(handle)}
        # Every Nearmap request, in order. A request with no named views (None)
        # stays in the list, so an unexpected full-scene buy fails the exact checks.
        return summary, detail, fetched, sf

    def test_a_north_that_classifies_buys_no_further_side(self):
        _summary, detail, sides, _sf = self._run([ROOF_SITE])
        self.assertEqual(detail[ROOF_ID]["bucket"], "potential_update", detail[ROOF_ID]["holdout_reason"])
        self.assertEqual(sides, [["Vert"], ["North"]])

    def test_a_north_the_gate_refuses_buys_one_side_and_stops_at_the_one_that_classifies(self):
        _summary, detail, sides, sf = self._run([ROOF_SITE], veto="until_east")
        self.assertEqual(detail[ROOF_ID]["bucket"], "potential_update", detail[ROOF_ID]["holdout_reason"])
        self.assertEqual(sides, [["Vert"], ["North"], ["East"]])  # no South, no West
        self.assertIn(ROOF_ID, {call[0] for call in sf.sf.Site__c.calls})

    def test_a_site_that_never_classifies_keeps_buying_every_side_in_order(self):
        _summary, detail, sides, _sf = self._run([ROOF_SITE], veto="always")
        self.assertNotEqual(detail[ROOF_ID]["bucket"], "potential_update")
        self.assertEqual(sides, [["Vert"], ["North"], ["East"], ["South"], ["West"]])

    def test_the_flag_off_keeps_the_old_rules_and_still_writes_a_classified_rooftop(self):
        _summary, detail, _sides, _sf = self._run(
            [ROOF_SITE], env_extra={"OBLIQUE_STOP_ON_CLASSIFIED": "0"})
        self.assertEqual(detail[ROOF_ID]["bucket"], "potential_update", detail[ROOF_ID]["holdout_reason"])


    @staticmethod
    def _lot(site_id):
        return {"Id": site_id, "Site_Latitude__c": 44.0, "Site_Longitude__c": -88.0,
                "Stage__c": "Outreach - Verified"}

    @staticmethod
    def _later_sides(sides):
        """Requests for the sides the first pass does not buy: East, South, West."""
        return [views for views in sides if views and any(v in ("East", "South", "West") for v in views)]

    def test_an_empty_lot_the_first_pass_locks_buys_no_later_side_when_the_stop_is_on(self):
        _summary, detail, sides, _sf = self._run(
            [self._lot(OTHER_ID)], env_extra={"DISPUTE_OTHER_LOCK_STOP": "1"})
        self.assertEqual(self._later_sides(sides), [])
        self.assertEqual(detail[OTHER_ID]["pre_dispute_other_locked"], "1")
        self.assertEqual(detail[OTHER_ID]["dispute_sides_bought"], "0")
        self.assertNotEqual(detail[OTHER_ID]["bucket"], "potential_update")

    def test_with_the_stop_off_a_locked_empty_lot_still_buys_every_later_side(self):
        _summary, detail, sides, _sf = self._run([self._lot(OTHER_ID)])
        self.assertEqual(self._later_sides(sides), [["East"], ["South"], ["West"]])
        self.assertEqual(detail[OTHER_ID]["pre_dispute_other_locked"], "1")  # recorded either way
        self.assertEqual(detail[OTHER_ID]["dispute_sides_bought"], "3")

    def test_an_empty_lot_the_first_pass_does_not_lock_keeps_buying_with_the_stop_on(self):
        _summary, detail, sides, _sf = self._run(
            [self._lot(OPEN_LOT_ID)], env_extra={"DISPUTE_OTHER_LOCK_STOP": "1"})
        self.assertEqual(self._later_sides(sides), [["East"], ["South"], ["West"]])
        self.assertEqual(detail[OPEN_LOT_ID]["pre_dispute_other_locked"], "0")
        self.assertEqual(detail[OPEN_LOT_ID]["dispute_sides_bought"], "3")

    def test_vert_tower_first_writes_a_tower_the_vert_view_locks_without_an_oblique(self):
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_TOWER_ID)])
        self.assertEqual(fetched, [["Vert"]])
        self.assertEqual(detail[VERT_TOWER_ID]["vert_first_lock"], "1")
        self.assertEqual(detail[VERT_TOWER_ID]["nearmap_tier"], "vert_only")
        self.assertEqual(detail[VERT_TOWER_ID]["bucket"], "potential_update",
                         detail[VERT_TOWER_ID]["holdout_reason"])

    def test_the_kill_switch_restores_the_north_first_pass(self):
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_TOWER_ID)], env_extra={"NEARMAP_VERT_TOWER_FIRST": "0"})
        self.assertEqual(fetched, [["Vert"], ["North"]])
        self.assertEqual(detail[VERT_TOWER_ID]["vert_first_lock"], "0")
        self.assertEqual(detail[VERT_TOWER_ID]["bucket"], "potential_update",
                         detail[VERT_TOWER_ID]["holdout_reason"])

    def test_vert_tower_first_buys_north_when_the_vert_view_does_not_lock(self):
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_REFUSED_ID)])
        self.assertEqual(fetched, [["Vert"], ["North"]])
        self.assertEqual(detail[VERT_REFUSED_ID]["vert_first_lock"], "0")
        self.assertEqual(detail[VERT_REFUSED_ID]["bucket"], "potential_update",
                         detail[VERT_REFUSED_ID]["holdout_reason"])

    def test_a_vert_lock_the_gate_refuses_is_held_without_north(self):
        # Force the Vert-only call through the lock. The gate still judges it: no gear
        # on the top-down view, so it refuses. A lock is final, so no North is bought.
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_REFUSED_ID)], vert_lock=lambda res: True)
        self.assertEqual(fetched, [["Vert"]])
        self.assertEqual(detail[VERT_REFUSED_ID]["vert_first_lock"], "1")
        self.assertNotEqual(detail[VERT_REFUSED_ID]["bucket"], "potential_update")
        self.assertTrue(detail[VERT_REFUSED_ID]["holdout_reason"])

    def test_vert_tower_first_leaves_a_rooftop_on_the_north_pass(self):
        _summary, detail, fetched, _sf = self._run(
            [ROOF_SITE], env_extra={"NEARMAP_VERT_TOWER_FIRST": "1"})
        self.assertEqual(fetched, [["Vert"], ["North"]])
        self.assertEqual(detail[ROOF_ID]["vert_first_lock"], "0")

    def test_a_vert_tower_lock_buys_no_wide_scout_even_when_forced(self):
        # FORCE_ROOF_SCOUT buys a wide Vert scout for any site type. After a Vert-only
        # tower lock it must not.
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_TOWER_ID)], env_extra={"FORCE_ROOF_SCOUT": "1"})
        self.assertEqual(fetched, [["Vert"]])
        self.assertEqual(detail[VERT_TOWER_ID]["vert_first_lock"], "1")

    def test_the_forced_scout_still_runs_after_a_north_first_pass(self):
        # Control for the test above: with the kill switch off, the same site buys
        # North first, so the forced scout runs after it.
        _summary, _detail, fetched, _sf = self._run(
            [self._lot(VERT_TOWER_ID)],
            env_extra={"FORCE_ROOF_SCOUT": "1", "NEARMAP_VERT_TOWER_FIRST": "0"})
        self.assertGreater(len(fetched), 2)

    def test_force_roof_scout_never_overrides_naip_only(self):
        # NAIP_ONLY means no Nearmap at all, so FORCE_ROOF_SCOUT must not buy under it.
        _summary, detail, fetched, _sf = self._run(
            [ROOF_SITE], env_extra={"NAIP_ONLY": "1", "FORCE_ROOF_SCOUT": "1"})
        self.assertEqual(fetched, [])
        self.assertNotEqual(detail[ROOF_ID]["bucket"], "potential_update")

    def test_the_consistency_recheck_buys_no_scout_after_a_vert_tower_lock_even_when_forced(self):
        # The re-check classifies saved chips. Forced, it used to buy the wide Vert scout
        # again after a Vert-only lock. Now the scout reads cached tiles only, and this run
        # has none, so the re-check agrees on the saved Vert view and buys nothing.
        _summary, detail, fetched, _sf = self._run(
            [self._lot(VERT_TOWER_ID)],
            env_extra={"FORCE_ROOF_SCOUT": "1", "CONFIRM_CONSISTENCY": "1"})
        self.assertEqual(fetched, [["Vert"]])
        self.assertEqual(detail[VERT_TOWER_ID]["vert_first_lock"], "1")
        self.assertEqual(detail[VERT_TOWER_ID]["consistency_check"], "agree")
        self.assertEqual(detail[VERT_TOWER_ID]["bucket"], "potential_update",
                         detail[VERT_TOWER_ID]["holdout_reason"])


if __name__ == "__main__":
    unittest.main()
