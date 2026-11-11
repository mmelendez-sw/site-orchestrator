"""RF-DETR detector routing: score saved chips and bin sites into confidence bands.

Env vars:
  DETECTOR_MODEL_PATH   path to a trained RF-DETR checkpoint (.pth); routing is
                        a no-op when unset or missing.
  DETECTOR_HIGH_SCORE   float, default 0.60; max_score >= this → positive band
                        (classify from saved chips, no new Nearmap spend).
  DETECTOR_LOW_SCORE    float, default 0.20; max_score < this → negative band
                        (synthesized 'other', skip all imagery spend).
  DETECTOR_INFER_THOLD  float, default 0.25; RF-DETR box detection threshold
                        (lower = more boxes for scoring).
  DETECTOR_MODEL_SIZE   str, default "medium"; Apache 2.0 sizes only: nano,
                        small, medium, large. XL/2XL are blocked (PML license).
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_model_lock = threading.Lock()
_model: Any = None
_model_path: str | None = None

_ALLOWED_SIZES = {
    "nano": "RFDETRNano",
    "small": "RFDETRSmall",
    "medium": "RFDETRMedium",
    "large": "RFDETRLarge",
}

_OBLIQUE_SUFFIXES = ("north", "east", "south", "west")
_ALL_NEARMAP_SUFFIXES = ("vert", "north", "east", "south", "west")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def detector_checkpoint() -> Path | None:
    """Return the checkpoint path from env, None when not configured or missing."""
    raw = os.environ.get("DETECTOR_MODEL_PATH", "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.exists():
        logger.warning("DETECTOR_MODEL_PATH=%s does not exist — routing disabled", raw)
        return None
    return p


def _load_model(checkpoint: Path, size: str) -> Any:
    global _model, _model_path
    ckpt_str = str(checkpoint)
    with _model_lock:
        if _model is None or _model_path != ckpt_str:
            if size not in _ALLOWED_SIZES:
                raise ValueError(
                    f"DETECTOR_MODEL_SIZE='{size}' is not an Apache 2.0 size. "
                    f"Use one of: {sorted(_ALLOWED_SIZES)} (XL/2XL use PML license)."
                )
            import rfdetr

            Model = getattr(rfdetr, _ALLOWED_SIZES[size])
            logger.info("Loading detector checkpoint: %s", checkpoint)
            _model = Model(pretrain_weights=ckpt_str)
            _model_path = ckpt_str
        return _model


def _score_chip(model: Any, path: Path, threshold: float) -> float:
    from PIL import Image

    with Image.open(path) as im:
        det = model.predict(im.convert("RGB"), threshold=threshold)
    scores = [float(s) for s in (det.confidence or [])]
    return max(scores, default=0.0)


def find_chip_dir(site_id: str, chip_dirs: list[Path]) -> Path | None:
    """First chip_dir with at least one Nearmap oblique for site_id.

    Requires obliques (not just Vert) because Vert alone cannot confirm rooftop
    gear and the detector is trained on oblique evidence.
    """
    sid = str(site_id or "").strip()
    if not sid:
        return None
    for d in chip_dirs:
        if any((d / f"{sid}_nearmap_{sfx}.jpg").is_file() for sfx in _OBLIQUE_SUFFIXES):
            return d
    return None


def score_site(site_id: str, chip_dir: Path, model: Any, threshold: float) -> float:
    """Max detector score across all Nearmap views for one site."""
    sid = str(site_id or "").strip()
    max_score = 0.0
    for sfx in _ALL_NEARMAP_SUFFIXES:
        path = chip_dir / f"{sid}_nearmap_{sfx}.jpg"
        if path.is_file():
            try:
                s = _score_chip(model, path, threshold)
                if s > max_score:
                    max_score = s
            except Exception as exc:
                logger.warning("detector: error scoring %s for %s: %s", sfx, sid, exc)
    return max_score


def route(
    site_id: str,
    chip_dirs: list[Path],
    *,
    high_score: float | None = None,
    low_score: float | None = None,
    infer_threshold: float | None = None,
    model_size: str | None = None,
    checkpoint: Path | None = None,
) -> tuple[str, float, Path | None]:
    """Score saved chips and return (band, max_score, chip_dir).

    band values:
      "positive"  — high score; classify from saved chips (no new Nearmap spend)
      "negative"  — low score; skip all imagery spend
      "uncertain" — mid-band; use full classify_site_imagery pipeline
      "no_chips"  — no saved oblique chips; pass through to full pipeline

    chip_dir is the directory containing the winning chips (None when no_chips).
    """
    _high = high_score if high_score is not None else _env_float("DETECTOR_HIGH_SCORE", 0.60)
    _low = low_score if low_score is not None else _env_float("DETECTOR_LOW_SCORE", 0.20)
    _thold = infer_threshold if infer_threshold is not None else _env_float("DETECTOR_INFER_THOLD", 0.25)
    _size = model_size or os.environ.get("DETECTOR_MODEL_SIZE", "medium").strip()
    _ckpt = checkpoint or detector_checkpoint()

    if _ckpt is None:
        return "no_chips", 0.0, None

    chip_dir = find_chip_dir(site_id, chip_dirs)
    if chip_dir is None:
        return "no_chips", 0.0, None

    try:
        model = _load_model(_ckpt, _size)
        max_score = score_site(site_id, chip_dir, model, _thold)
    except Exception as exc:
        logger.warning("detector route error for %s: %s — passing through", site_id, exc)
        return "no_chips", 0.0, chip_dir

    if max_score >= _high:
        return "positive", max_score, chip_dir
    if max_score < _low:
        return "negative", max_score, chip_dir
    return "uncertain", max_score, chip_dir
