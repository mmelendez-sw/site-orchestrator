"""Wraps classify_site_imagery with detector-based pre-screening.

Band routing:
  positive  — detector confident (score >= DETECTOR_HIGH_SCORE); classify from
              saved chips only, no new Nearmap spend.
  negative  — detector confident negative (score < DETECTOR_LOW_SCORE); return
              a synthesized 'other' result, skip all imagery spend.
  uncertain — mid-band; fall through to full classify_site_imagery pipeline.
  no_chips  — no saved oblique chips for this site; fall through.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _auto_negative(
    *,
    lat: float,
    lon: float,
    score: float,
    pin_lat: float | None = None,
    pin_lon: float | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Synthesized 'other' classification — zero Nearmap spend."""
    return {
        "lat": float(lat),
        "lon": float(lon),
        "classify_coord_source": "sf_pin",
        "site_type": "other",
        "tower_subtype": None,
        "site_confidence": round(1.0 - score, 3),
        "site_evidence": "detector_auto_negative",
        "cell_equipment": False,
        "cell_equipment_confidence": None,
        "gemini_cell_confidence": None,
        "cell_equipment_evidence": None,
        "cell_gear_kind": None,
        "gemini_cell_equipment": None,
        "claude_cell_equipment": None,
        "cell_models_agree": False,
        "dual_model_resolution": "",
        "asset_lat": None,
        "asset_lon": None,
        "asset_offset_m": None,
        "asset_coord_source": "",
        "asset_box_2d": None,
        "asset_view": None,
        "classification_stage": "detector_auto_negative",
        "nearmap_tier": "naip_only",
        "nearmap_date": None,
        "nearmap_views": None,
        "nearmap_aoi_m": None,
        "zoom_crops": None,
        "primary_model": "detector",
        "escalation_model": None,
        "escalation_reason": None,
        "naip_screen_site_type": None,
        "naip_screen_site_confidence": None,
        "naip_screen_cell_equipment": None,
        "second_nearmap": "",
        "naip_chip_m": 300.0,
        "image_date": None,
        "naip_year": None,
        "chip_path": None,
        "supplemental_views": "",
        "error": None,
        "detector_score": round(score, 4),
        "detector_band": "negative",
    }


def make_routed_classify_fn(
    classify_fn: Callable[..., dict[str, Any]],
    chip_dirs: list[Path],
    *,
    high_score: float | None = None,
    low_score: float | None = None,
) -> Callable[..., dict[str, Any]]:
    """Return a classify_fn wrapper that pre-screens sites with the RF-DETR detector.

    ``chip_dirs``: ordered list of run chips/ directories to search for saved
    Nearmap obliques. Typically the output of
    ``enrichment.naip_classify.saved_nearmap_chip_dirs()``.
    """
    from enrichment.detector_route import route as _detector_route

    def _classify(**kwargs: Any) -> dict[str, Any]:
        site_id = str(kwargs.get("site_id") or "")
        lat = float(kwargs.get("lat") or 0)
        lon = float(kwargs.get("lon") or 0)
        verbose = bool(kwargs.get("verbose", False))

        band, score, chip_dir = _detector_route(
            site_id,
            chip_dirs,
            high_score=high_score,
            low_score=low_score,
        )

        if verbose and band != "no_chips":
            from enrichment import progress

            progress.result(f"detector: {band} (score={score:.3f})")

        if band == "negative":
            return _auto_negative(lat=lat, lon=lon, score=score,
                                  pin_lat=kwargs.get("pin_lat"),
                                  pin_lon=kwargs.get("pin_lon"))

        if band == "positive" and chip_dir is not None:
            # Classify from saved chips — no new Nearmap spend.
            existing = list(kwargs.get("reuse_chips_dirs") or [])
            if chip_dir not in existing:
                existing = [chip_dir] + existing
            kw = dict(kwargs)
            kw["reuse_chips_dirs"] = existing
            result = classify_fn(**kw)
            result["detector_score"] = round(score, 4)
            result["detector_band"] = "positive"
            return result

        # uncertain or no_chips → full pipeline unchanged
        result = classify_fn(**kwargs)
        if band != "no_chips":
            result["detector_score"] = round(score, 4)
            result["detector_band"] = band
        return result

    return _classify
