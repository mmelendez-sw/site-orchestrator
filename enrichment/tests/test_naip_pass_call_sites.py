"""Each Gemini pass inside enrichment.naip_classify._classify_site_imagery, run offline.

ac._classify_pass is scripted: each test supplies the replies it needs, in call order, and
can see which pass ran (screen=True is the NAIP screen, screen=False a full pass) and what
it decided. Imagery fetches are stubbed, OSM is off, and where a rooftop reaches the Claude
confirm that confirm is a passthrough. Nothing leaves the process, and each test replaces the
environment, so the shell and the repo's .env cannot change the path under test.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image

from classifier import asset_classifier as ac
from classifier import imagery
from enrichment import naip_classify, osm_prefilter

GEO = {"crs": "EPSG:26916", "x_min": 0.0, "x_max": 300.0, "y_min": 0.0, "y_max": 300.0, "chip_m": 300.0}
NAIP_META = {"image_date": "2025-06-01", "naip_year": "2025", "image_age_years": 1.0, "naip_chip_m": 300.0}

# Env every test runs with. Each knob that changes which pass runs is set here.
BASE_ENV = {
    "NEARMAP_API_KEY": "",  # no Nearmap purchases unless a test sets a key
    "GEMINI_ONLY": "1",  # no Claude escalation offline
    "NAIP_ONLY": "0",
    "NEARMAP_TIERED": "0",  # one Nearmap pack bought up front, then one full pass
    "ZOOM_STAGE": "0",  # zoom crops call Gemini directly; not under test here
    "FORCE_ROOF_SCOUT": "0",
    "FOOTPRINT_PIN_CHECK": "0",
    "OSM_PREFILTER": "0",
    "SAVED_NEARMAP_CHIPS": "0",
    "SUPPLEMENTAL_IMAGERY": "none",
}
# The oblique views a test treats as configured. imagery and asset_classifier each bind their own copy.
OBLIQUE_VIEWS = ["North", "East"]


def _reply(site, conf, *, cell=False, cell_conf=0.1, box=None, view=None):
    """A call result shaped like the one _classify_pass returns."""
    out = {
        "site_type": site,
        "site_confidence": conf,
        "site_evidence": f"{site} in view",
        "cell_equipment": cell,
        "cell_equipment_confidence": cell_conf,
        "cell_equipment_evidence": "antenna panels on the roof" if cell else "",
        "cell_gear_kind": "sector_panel" if cell else "unclear",
    }
    if box is not None:
        out["asset_box_2d"] = box
        out["asset_view"] = view
    return out


# A weak "other" call: it keeps the pipeline going and locks nothing.
EMPTY_LOT = _reply("other", 0.6)


class _Passes:
    """Stands in for ac._classify_pass. ``replies`` answer the calls in order; once they run
    out, EMPTY_LOT answers. ``calls`` records each call's screen flag and view labels."""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def __call__(self, provider, clients, views, prompt, input_confidence, *, screen=False):
        self.calls.append({"screen": screen, "views": [label for label, _img in views]})
        reply = self.replies.pop(0) if self.replies else EMPTY_LOT
        return dict(reply)

    @property
    def screens(self):
        return [call["screen"] for call in self.calls]


class _Nearmap:
    """Stands in for imagery.fetch_nearmap_views. ``names`` maps a purpose to the views it
    returns; ``None`` echoes the views asked for; a purpose not listed returns nothing."""

    def __init__(self, names):
        self.names = names
        self.calls: list[dict] = []

    def __call__(self, lat, lon, chip_m=None, views=None, zoom=None, purpose=None):
        self.calls.append({"lat": lat, "lon": lon, "purpose": purpose})
        wanted = self.names.get(purpose, [])
        if wanted is None:
            wanted = views or []
        return {name: Image.new("RGB", (64, 64), "silver") for name in wanted}, "2026-05-01"


class _Chips:
    """Stands in for imagery.fetch_chip. Records each chip size asked for."""

    def __init__(self):
        self.chip_m: list[float] = []

    def __call__(self, lat, lon, chip_m):
        self.chip_m.append(chip_m)
        return Image.new("RGB", (64, 64), "gray"), dict(NAIP_META, naip_chip_m=chip_m), dict(GEO, chip_m=chip_m)


def _passthrough_confirm(res, clients, views, **_kwargs):
    """Stands in for the Claude confirm, which needs the network: the call is kept as it is."""
    return res, None, False


def _keep_read(provider, clients, res, views, **_kwargs):
    """Stands in for the rooftop box repair, which makes its own model call. These tests check which
    pass's read is kept, so the read comes back unchanged."""
    return res


class NaipPassCallSiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name

    def _classify(self, *, passes, nearmap, chips=None, env=None, presence_only=False,
                  stub_confirm=False, **pins):
        # clear=True: nothing from the shell or the repo's .env reaches the path under test. clients is {},
        # so a model call that skips _classify_pass fails with KeyError before it can reach the network.
        patches = [
            mock.patch.dict(os.environ, {**BASE_ENV, "SITE_ORCHESTRATOR_DATA": self.data, **(env or {})},
                            clear=True),
            mock.patch.object(imagery, "OBLIQUE_VIEWS", OBLIQUE_VIEWS),
            mock.patch.object(ac, "OBLIQUE_VIEWS", OBLIQUE_VIEWS),
            mock.patch.object(imagery, "fetch_chip", new=chips or _Chips()),
            mock.patch.object(imagery, "fetch_nearmap_views", new=nearmap),
            mock.patch.object(ac, "fetch_nearmap_views", new=nearmap),
            mock.patch.object(ac, "_classify_pass", new=passes),
            mock.patch.object(osm_prefilter, "lookup_osm_features", return_value={"ok": False}),
            mock.patch.object(naip_classify, "_build_clients", return_value={}),
            mock.patch.object(naip_classify, "WIDE_SCOUT_MODE", "vert"),
            mock.patch.object(ac, "maybe_repair_rooftop_asset_box", new=_keep_read),
        ]
        if stub_confirm:
            patches.append(mock.patch.object(ac, "confirm_rooftop_cell_with_claude", new=_passthrough_confirm))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return naip_classify._classify_site_imagery(
                site_id="SITE1", lat=43.0, lon=-89.0, chip_dir=None, verbose=False,
                presence_only=presence_only, **pins,
            )

    def test_presence_rooftop_on_naip_is_screened_and_buys_no_nearmap(self):
        # ConnectX rooftop audit: the NAIP screen confirms a roof, so no Nearmap is bought.
        passes, nearmap = _Passes([_reply("rooftop", 0.9)]), _Nearmap({})
        out = self._classify(passes=passes, nearmap=nearmap, presence_only=True,
                             env={"NEARMAP_TIERED": "1"})
        self.assertEqual(passes.screens, [True])
        self.assertEqual(nearmap.calls, [])
        self.assertEqual(out["site_type"], "rooftop")

    def test_presence_unconfirmed_naip_buys_nearmap_and_reads_it_unscreened(self):
        # NAIP does not confirm a roof: the audit buys the Nearmap pack and reads it in a full pass.
        passes = _Passes([EMPTY_LOT, _reply("other", 0.9)])
        nearmap = _Nearmap({None: ["Vert", "North", "East"]})
        out = self._classify(passes=passes, nearmap=nearmap, presence_only=True,
                             env={"NEARMAP_TIERED": "1", "NEARMAP_API_KEY": "key"})
        self.assertEqual(passes.screens, [True, False])
        self.assertEqual([c["purpose"] for c in nearmap.calls], [None])
        self.assertEqual(len(passes.calls[1]["views"]), 4)  # NAIP chip plus Vert, North, East
        self.assertEqual(out["site_type"], "other")

    def test_single_pack_first_pass_is_unscreened(self):
        # NEARMAP_TIERED=0: the Nearmap pack is bought up front and read in one full pass.
        passes = _Passes([_reply("other", 0.95)])
        nearmap = _Nearmap({None: ["Vert", "North", "East"]})
        out = self._classify(passes=passes, nearmap=nearmap, env={"NEARMAP_API_KEY": "key"})
        self.assertEqual(passes.screens[0], False)
        self.assertEqual(len(passes.calls[0]["views"]), 4)  # NAIP chip plus Vert, North, East
        self.assertEqual(out["classification_stage"], "primary")

    def test_census_point_read_is_unscreened_and_an_equal_other_keeps_the_pin_read(self):
        # The SF pin and the Census address disagree, so the address gets its own Nearmap pack.
        # Its read is "other" at the same confidence, which does not replace the pin read.
        passes = _Passes([EMPTY_LOT, EMPTY_LOT])
        nearmap = _Nearmap({None: ["Vert", "North", "East"], "second": ["Vert", "North", "East"]})
        out = self._classify(passes=passes, nearmap=nearmap, env={"NEARMAP_API_KEY": "key"},
                             address_lat=43.01, address_lon=-89.01, pin_address_offset_m=500.0,
                             pin_address_mismatch=True)
        second = [c for c in nearmap.calls if c["purpose"] == "second"]
        self.assertEqual([(c["lat"], c["lon"]) for c in second], [(43.01, -89.01)])
        self.assertEqual(passes.screens[:2], [False, False])
        self.assertEqual(len(passes.calls[1]["views"]), 4)
        self.assertEqual(out["second_nearmap"], "spent")
        self.assertEqual(out["classification_stage"], "primary")

    def test_census_point_rooftop_replaces_the_pin_read(self):
        # Same setup, but the address pack reads a rooftop, which beats the pin's "other".
        passes = _Passes([EMPTY_LOT, _reply("rooftop", 0.9)])
        nearmap = _Nearmap({None: ["Vert", "North", "East"], "second": ["Vert", "North", "East"]})
        out = self._classify(passes=passes, nearmap=nearmap, env={"NEARMAP_API_KEY": "key"},
                             address_lat=43.01, address_lon=-89.01, pin_address_offset_m=500.0,
                             pin_address_mismatch=True)
        self.assertEqual(passes.screens[1], False)
        self.assertEqual(out["site_type"], "rooftop")
        self.assertEqual(out["classification_stage"], "mismatch_second_look")
        self.assertEqual(out["classify_coord_source"], "census_address")

    def test_naip_wide_chip_is_read_unscreened(self):
        # No Nearmap at all. The pin's NAIP read is weak, so NAIP is read again at the 500 m extent.
        chips = _Chips()
        passes = _Passes([EMPTY_LOT, _reply("rooftop", 0.9)])
        out = self._classify(passes=passes, nearmap=_Nearmap({}), chips=chips)
        self.assertIn(500.0, chips.chip_m)
        self.assertEqual(passes.screens, [False, False])
        self.assertEqual(out["classification_stage"], "wide_aoi")
        self.assertEqual(out["nearmap_tier"], "naip_wide")

    def test_pin_recenter_pass_is_read_unscreened(self):
        # The pin pack is empty. The Nearmap wide Vert scout finds a rooftop 20+ m from the pin,
        # and the re-centred Vert pack is read in full before it is adopted.
        box = [50, 50, 150, 150]
        passes = _Passes([
            _reply("rooftop", 0.9),  # pin read: a roof with no gear
            _reply("rooftop", 0.9, box=box, view="Nearmap top-down"),  # wide scout
            _reply("rooftop", 0.9, cell=True, cell_conf=0.9, box=box, view="Nearmap top-down"),  # re-centre
        ])
        nearmap = _Nearmap({None: [], "wide": ["Vert"], "recenter": ["Vert"]})
        out = self._classify(passes=passes, nearmap=nearmap, env={"NEARMAP_API_KEY": "key"},
                             stub_confirm=True)
        self.assertEqual(passes.screens, [False, False, False])
        self.assertEqual([c["purpose"] for c in nearmap.calls], [None, "wide", "recenter"])
        self.assertEqual(out["classification_stage"], "pin_recenter")

    def test_dispute_relook_snapshots_the_gemini_call_it_just_made(self):
        # The pin read has no gear (cell confidence 0.2). The dispute loop buys a side and Gemini
        # looks again; that relook finds gear (cell confidence 0.9). The snapshot must keep the
        # relook's own call, not the pin read's.
        passes = _Passes([
            _reply("other", 0.6, cell=False, cell_conf=0.2),
            _reply("rooftop", 0.9, cell=True, cell_conf=0.9, box=[425, 435, 525, 545],
                   view="Nearmap oblique (North)"),
        ])
        nearmap = _Nearmap({None: ["Vert", "North", "East"], "oblique_extra": None})
        out = self._classify(passes=passes, nearmap=nearmap, env={"NEARMAP_API_KEY": "key"},
                             stub_confirm=True)
        self.assertIn("oblique_extra", [c["purpose"] for c in nearmap.calls])
        self.assertEqual(out["gemini_cell_confidence"], 0.9)


if __name__ == "__main__":
    unittest.main()
