"""Full imagery classification for enrichment (Nearmap + bifurcated AI).

Honors classifier env flags from `.env` / process env:
  NEARMAP_TIERED, BIFURCATED_AI, GEMINI_ONLY, NAIP_ONLY, ZOOM_STAGE, WIDE_AOI_STAGE

Safe to call from several threads at once: per-site state stays local, model
clients are shared, and Gemini/Claude pacing lives in ``classifier.llm``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from classifier.prompts import STREET_BOX_NOTE
from enrichment.constants import MIN_IMAGERY_ONLY_CELL_CONFIDENCE
from envutil import env_flag, env_float

logger = logging.getLogger(__name__)

# ConnectX / CONFIRM_ROOFTOP: a building roof at the pin is enough.
# Do not require cellular antennas, panels, or dual-model cell agreement.
ROOFTOP_PRESENCE_PROMPT = """\
You are analyzing aerial imagery (NAIP and/or Nearmap vertical and \
obliques) of one location. The only question is whether a building \
rooftop is present at this pin.

This is a building-presence check, not a cellular-equipment check. Ordinary \
roofs, HVAC, vents, solar, parking garages, and empty rooftops all count. \
Do not require antennas, sector panels, RRUs, dishes, or any telecom hardware.

The recorded coordinates can be off by tens of meters. If the center is a \
parking lot, driveway, or landscaping next to a building, that building still \
counts as rooftop.

site_type:
- "rooftop": a building with a roof is visible at or immediately next to the \
pin (commercial, industrial, residential, school, church, warehouse, parking \
garage, etc.). Use rooftop even when no cellular gear is visible.
- "tower": a purpose-built ground tower/mast is the main structure (monopole, \
lattice, guyed, stealth tree). Not a building roof.
- "other": no building roof and no tower (bare field, water, woods with no \
structure, empty lot).
- "unclear": image quality prevents a call.

Do not label a building as "other" merely because no cellular antennas are \
visible. cell_equipment may be true, false, or null from what you see, but it \
must not change site_type. site_confidence is how sure you are a building roof \
is present, not how sure cellular gear is present.

When site_type is "tower", set tower_subtype; otherwise null.
Leave asset_box_2d / asset_view null unless a tower or obvious building host \
is easy to box. site_evidence should name the building or structure, not claim \
cellular gear unless cell_equipment is true.
"""


def classification_prompt_for_run(
    *,
    presence_only: bool,
    input_confidence: str = "medium",
) -> str:
    """Prompt for one classify call. Presence-only ignores cellular rooftop rules."""
    if presence_only:
        return ROOFTOP_PRESENCE_PROMPT
    from classifier import asset_classifier as ac

    return ac.build_classification_prompt(
        {"input_confidence": input_confidence}
    )

_NEARMAP_CHIP_FILES: tuple[tuple[str, str], ...] = (
    ("Vert", "vert"),
    ("North", "north"),
    ("East", "east"),
    ("South", "south"),
    ("West", "west"),
)


def resolve_reuse_chips_dirs(
    specs: list[str] | None, *, runs_root: Path
) -> list[Path]:
    """Turn run-folder names, date prefixes, or chip paths into chips/ directories."""
    from enrichment.outputs import expand_run_specs

    dirs: list[Path] = []
    seen: set[Path] = set()
    leftover: list[str] = []
    for raw in specs or []:
        text = str(raw or "").strip()
        if not text:
            continue
        path = Path(text)
        if not path.is_absolute():
            path = runs_root / text
        if path.is_dir() and path.name.lower() == "chips":
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(resolved)
            continue
        leftover.append(text)
    for run_dir in expand_run_specs(leftover, runs_root=runs_root) if leftover else []:
        chips = run_dir / "chips"
        if not chips.is_dir():
            continue
        resolved = chips.resolve()
        if resolved not in seen:
            seen.add(resolved)
            dirs.append(resolved)
    if specs and not dirs:
        raise FileNotFoundError(
            f"Saved chips directory not found for: {', '.join(str(s) for s in specs)}"
        )
    return dirs


_saved_nearmap_dirs: list[Path] | None = None


def saved_nearmap_chip_dirs() -> list[Path]:
    """Every run's chips/ folder, newest first (SAVED_NEARMAP_CHIPS=1). Cached."""
    global _saved_nearmap_dirs
    if _saved_nearmap_dirs is None:
        from paths import runs_dir

        root = runs_dir()
        found = [p / "chips" for p in root.iterdir() if (p / "chips").is_dir()] if root.is_dir() else []
        _saved_nearmap_dirs = sorted(found, key=lambda p: p.parent.name, reverse=True)
    return _saved_nearmap_dirs


def load_saved_chip_pack(
    chip_dirs: list[Path], site_id: str, *, require_nearmap: bool = False
) -> dict[str, Any]:
    """Load NAIP + Nearmap JPEGs saved under ``{site_id}_nearmap_*.jpg``.

    Searches chip_dirs in order and returns the first pack that has any image
    (with ``require_nearmap``, the first that has a Nearmap view).
    """
    from PIL import Image

    empty: dict[str, Any] = {"naip": None, "nearmap_views": {}, "source_dir": None}
    sid = str(site_id or "").strip()
    if not sid:
        return empty
    for chip_dir in chip_dirs:
        naip = None
        naip_path = chip_dir / f"{sid}_NAIP.jpg"
        if naip_path.is_file():
            with Image.open(naip_path) as im:
                naip = im.convert("RGB")
        nearmap_views: dict[str, Any] = {}
        for name, suffix in _NEARMAP_CHIP_FILES:
            path = chip_dir / f"{sid}_nearmap_{suffix}.jpg"
            if path.is_file():
                with Image.open(path) as im:
                    nearmap_views[name] = im.convert("RGB")
        if nearmap_views or (naip is not None and not require_nearmap):
            return {
                "naip": naip,
                "nearmap_views": nearmap_views,
                "source_dir": chip_dir,
            }
    return empty


def saved_chip_pack_usable(pack: dict[str, Any] | None) -> bool:
    if not pack:
        return False
    return pack.get("naip") is not None or bool(pack.get("nearmap_views"))


def reusable_nearmap_views(views: dict[str, Any], *, purchases_allowed: bool) -> bool:
    """Classify on these already-bought views instead of the normal path?

    Vert-only cannot confirm a rooftop. When purchases are on, the views must
    also cover every configured oblique: an incomplete set (e.g. Vert+North)
    would otherwise block buying the missing side, and the normal path's tile
    cache serves the sides already bought for free.
    """
    from classifier import imagery

    if not any(name != "Vert" for name in views):
        return False
    return not purchases_allowed or all(view in views for view in imagery.OBLIQUE_VIEWS)


def _refresh_classifier_flags(ac: Any) -> None:
    """Re-bind module flags from current env (enrichment may import after .env load)."""
    from classifier import imagery

    ac.NAIP_ONLY = ac._env_flag("NAIP_ONLY", default="0")
    ac.NEARMAP_TIERED = ac._env_flag("NEARMAP_TIERED", default="1")
    ac.BIFURCATED_AI = ac._env_flag("BIFURCATED_AI", default="1")
    ac.GEMINI_ONLY = ac._env_flag("GEMINI_ONLY", default="0")
    ac.TOWER_ONLY = ac._env_flag("TOWER_ONLY", default="0")
    ac.ZOOM_STAGE = ac._env_flag("ZOOM_STAGE", default="1")
    ac.WIDE_AOI_STAGE = ac._env_flag("WIDE_AOI_STAGE", default="1")
    ac.GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or ac.GEMINI_MODEL).strip()
    ac.GEMINI_SCREEN_MODEL = (
        os.environ.get("GEMINI_SCREEN_MODEL") or ac.GEMINI_SCREEN_MODEL
    ).strip()
    ac.GEMINI_SCREEN_THINKING_LEVEL = ac._parse_thinking_level(
        os.environ.get("GEMINI_SCREEN_THINKING_LEVEL"), "MINIMAL"
    )
    ac.GEMINI_THINKING_LEVEL = ac._parse_thinking_level(
        os.environ.get("GEMINI_THINKING_LEVEL"), "MEDIUM"
    )
    ac.NEARMAP_API_KEY = imagery.nearmap_api_key()
    ac.NEARMAP_STAGGER_OBLIQUES = ac._env_flag("NEARMAP_STAGGER_OBLIQUES", default="1")
    ac.CHIP_SIZE_M = env_float("CHIP_SIZE_M", 300)
    ac.GEMINI_SOLO_CELL_CONF = env_float("GEMINI_SOLO_CELL_CONF", 0.85)
    ac.GEMINI_SOFT_KEEP_CELL_CONF = env_float("GEMINI_SOFT_KEEP_CELL_CONF", 0.85)
    ac.GEMINI_TOWER_LOCK_CELL_CONF = env_float("GEMINI_TOWER_LOCK_CELL_CONF", 0.80)
    ac.CLAUDE_ESCALATE_MIN_SITE_CONF = env_float("CLAUDE_ESCALATE_MIN_SITE_CONF", 0.60)
    ac.ROOFTOP_CELL_CONF_MIN = env_float("ROOFTOP_CELL_CONF_MIN", 0.75)
    ac.TIER_CONF_HIGH = env_float("TIER_CONF_HIGH", 0.75)
    ac.TIER_CONF_MEDIUM = env_float("TIER_CONF_MEDIUM", 0.6)
    ac.GEMINI_CLAUDE_BOX_IOU = env_float("GEMINI_CLAUDE_BOX_IOU", 0.20)
    ac.NAIP_WIDE_CHIP_M = env_float("NAIP_WIDE_CHIP_M", 500)
    ac.EMPTY_CHIP_LOCK_CONF = env_float("NEARMAP_EMPTY_LOCK_CONF", 0.90)
    ac.NAIP_MAX_AGE_YEARS = env_float("NAIP_MAX_AGE_YEARS", 2)


_clients: dict[tuple[str, bool], dict[str, object]] = {}
_clients_lock = threading.Lock()


def _build_clients(ac: Any, primary_provider: str, allow_claude: bool) -> dict[str, object]:
    """Gemini/Claude SDK clients, created once per mode and shared by workers."""
    key = (primary_provider, bool(allow_claude))
    with _clients_lock:
        if key not in _clients:
            _clients[key] = _new_clients(primary_provider, allow_claude)
        return _clients[key]


def _new_clients(primary_provider: str, allow_claude: bool) -> dict[str, object]:
    from anthropic import Anthropic
    from google import genai

    clients: dict[str, object] = {}
    if primary_provider == "gemini" or allow_claude:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is required for enrichment classification")
        clients["gemini"] = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
    if primary_provider == "claude" or allow_claude:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                "ANTHROPIC_API_KEY is required when BIFURCATED_AI=1 or Claude-primary"
            )
        clients["claude"] = Anthropic()
    return clients


def _labeled_views(
    ac: Any,
    naip_img,
    naip_chip_m: float,
    nearmap_views: dict,
    *,
    chip_dir: Path | None,
    site_id: str,
) -> list:
    """NAIP view (when present) + Nearmap views; save Nearmap JPEGs for review/reuse."""
    from classifier.views import nearmap_view_label

    views = []
    if naip_img is not None:
        views.append((ac._naip_view_label(naip_chip_m), naip_img))
    for name, vimg in nearmap_views.items():
        if chip_dir is not None:
            vimg.save(chip_dir / f"{site_id}_nearmap_{name.lower()}.jpg", quality=90)
        views.append((nearmap_view_label(name), vimg))
    return views


WIDE_SCOUT_MODE = (os.environ.get("NEARMAP_WIDE_SCOUT") or "vert").strip().lower()


def _scout_found_candidate(ac: Any, res: dict) -> bool:
    """Wide scout located a positive host worth a re-center pack."""
    conf = ac.normalize_confidence(res.get("site_confidence")) or 0.0
    return (
        res.get("site_type") in ac._positive_site_types()
        and conf >= ac.TIER_CONF_MEDIUM
        and bool(res.get("asset_box_2d"))
    )


def classify_site_imagery(**kwargs) -> dict[str, Any]:
    """Classify one site; stamps the Nearmap and supplemental meters onto the result."""
    from classifier import imagery
    from classifier.sources import source_meter

    with imagery.nearmap_meter(site_id=kwargs.get("site_id")) as meter, source_meter() as supplemental:
        result = _classify_site_imagery(**kwargs)
    result.update(meter.as_row())
    result.update(supplemental.as_row())
    return result


def _supplemental_for_site(
    lat: float,
    lon: float,
    *,
    site_id: str,
    chip_dir: Path | None,
    state: str | None,
    verbose: bool,
) -> list:
    """Street-level views for this site (SUPPLEMENTAL_IMAGERY)."""
    from classifier.sources import enabled_sources, fetch_supplemental_views

    sources = enabled_sources()
    if not sources:
        return []
    found = fetch_supplemental_views(
        lat, lon, sources=sources, site_id=site_id, chip_dir=chip_dir, state=state
    )
    if verbose:
        from enrichment import progress

        progress.result(
            f"supplemental imagery: {len(found)} view(s)"
            + (f" ({', '.join(sorted({v.source for v in found}))})" if found else "")
        )
    return [(view.label, view.image) for view in found]


ALL_OBLIQUE_DIRECTIONS = ("North", "East", "South", "West")


def dispute_oblique_stages(have: dict, configured: list[str] | tuple[str, ...]) -> list[list[str]]:
    """Oblique directions to buy when the models disagree, one per stage.

    Missing configured directions first (normally North / East), then the
    remaining South / West. Directions already in ``have`` are skipped. Claude
    re-checks after each side, so a site stops buying once one side agrees.
    """
    first = [v for v in configured if v not in have]
    rest = [v for v in ALL_OBLIQUE_DIRECTIONS if v not in have and v not in first]
    return [[v] for v in first + rest]


def _cell_conf(ac: Any, res: dict[str, Any]) -> float:
    return ac.normalize_confidence(res.get("cell_equipment_confidence")) or 0.0


def site_qualified(res: dict[str, Any], cell_agree: bool) -> bool:
    """Has the site already earned its write, so no more sides are needed?

    A Gemini tower lock (``gemini_strong_solo``) writes on its own when the
    write gate accepts it (not boxed on a street photo); anything else needs
    Claude's agreement at the imagery-only cell-confidence bar, and a rooftop
    also needs the box the write gate takes (compact, on Nearmap). On
    2026-11-03 calls that stopped here but failed those gates ended as
    one-sided holdouts. Gemini being sure on its own never stops the
    side-by-side escalation.
    """
    from enrichment import bucketing as bk

    if not cell_agree:
        return False
    site_type = str(res.get("site_type") or "").lower()
    if (
        str(res.get("dual_model_resolution") or "").lower() == "gemini_strong_solo"
        and site_type == "tower"
    ):
        return bk._tower_gemini_high_conf_ok(res)
    from classifier import asset_classifier as ac

    if _cell_conf(ac, res) < MIN_IMAGERY_ONLY_CELL_CONFIDENCE:
        return False
    if site_type == "rooftop" and not bk._rooftop_cell_certain(res):
        return bk._rooftop_localization_box_ok(res, require_localized=True)
    return True


def other_locked(res: dict[str, Any]) -> bool:
    """Is this call locked as empty ground by ``obliques_settled``? (``other`` only)

    The legacy first pass stopped on that lock; the default first pass does not
    ask it. The dispute loop then buys every side for ``other``, since the write
    gate never accepts it. ``DISPUTE_OTHER_LOCK_STOP`` makes the dispute loop
    honour the lock. Rooftop and tower keep the write gate as their stop.
    """
    from classifier import asset_classifier as ac

    return str(res.get("site_type") or "").strip().lower() == "other" and ac.obliques_settled(res)


def vert_only_tower_locks(res: dict[str, Any]) -> bool:
    """Does the Vert view alone meet the write gate's tower bar? (``tower`` only)

    The gate's Gemini tower rule: gear confirmed, site confidence at the Gemini solo
    bar, gear confidence at the tower-lock bar (both env-tunable), and not boxed on a
    street photo. ``classify_with_tiers`` takes this as its ``vert_tower_lock`` unless
    NEARMAP_VERT_TOWER_FIRST=0. A lock is final: no Nearmap buy follows it.
    """
    from enrichment import bucketing as bk

    return bk._tower_gemini_high_conf_ok(res)


def classification_reached(
    res: dict[str, Any],
    cell_agree: bool,
    write_gate_accepts: Callable[[dict[str, Any]], bool] | None,
) -> bool:
    """Is buying another oblique side unnecessary for this call?

    With the pipeline's write gate, the answer is the gate itself: a call counts
    as classified exactly when the gate would write it. So a side is bought only
    while the gate still holds the site out, and never after it accepts. Without
    a gate (direct callers), the Claude qualification in ``site_qualified`` decides.
    """
    if write_gate_accepts is None:
        return site_qualified(res, cell_agree)
    return bool(write_gate_accepts(res))


def write_gate_view(
    call: dict[str, Any],
    *,
    lat: float,
    lon: float,
    naip_geo: dict | None,
    nearmap_aoi_m: float | None,
    nearmap_views: dict[str, Any],
    nearmap_tier: str,
    classification_stage: str,
    escalation_model: str | None,
    dual_model: str | None,
) -> dict[str, Any]:
    """``call`` with the fields the return of ``_classify_site_imagery`` adds.

    The write gate reads fields that the return fills in after the escalation:
    the asset geocode and its box as JSON, the Nearmap views, tier and stage as
    they stand now, and ``escalation_model`` (the return takes it from
    ``dual_model`` when it is unset). This mirrors them on a copy, so the stop
    test judges what the write will judge. Pure geometry: no network, no SQL.
    """
    from classifier import imagery

    box = call.get("asset_box_2d")
    asset_lat = asset_lon = asset_offset_m = None
    asset_coord_source = None
    if box:
        located = imagery.locate_asset_box_latlon(
            lat=lat,
            lon=lon,
            box=box,
            box_view=call.get("asset_view"),
            naip_geo=naip_geo,
            nearmap_aoi_m=nearmap_aoi_m,
        )
        if located:
            asset_lat, asset_lon, asset_offset_m, asset_coord_source = located
    return dict(
        call,
        nearmap_views=",".join(nearmap_views),
        nearmap_tier=nearmap_tier,
        classification_stage=classification_stage,
        escalation_model=escalation_model or dual_model or None,
        asset_box_2d=json.dumps(box) if box else None,
        asset_lat=asset_lat,
        asset_lon=asset_lon,
        asset_coord_source=asset_coord_source or "",
        asset_offset_m=round(asset_offset_m, 1) if asset_offset_m is not None else None,
    )


def _classify_site_imagery(  # noqa: C901
    *,
    site_id: str,
    lat: float,
    lon: float,
    chip_dir: Path | None = None,
    input_confidence: str = "medium",
    verbose: bool = True,
    pin_lat: float | None = None,
    pin_lon: float | None = None,
    address_lat: float | None = None,
    address_lon: float | None = None,
    pin_address_offset_m: float | None = None,
    pin_address_mismatch: bool = False,
    db_backed: bool = False,
    reuse_chips_dirs: list[Path] | None = None,
    presence_only: bool = False,
    consistency_pass: bool = False,
    site_state: str | None = None,
    min_oblique_sides: int = 0,
    write_gate_accepts: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Classify one coordinate with the full Nearmap + bifurcated AI stack.

    Same strategy as `classifier.asset_classifier` main loop for a single pin:
    NAIP → Nearmap vert/obliques → wide AOI / zoom → Claude escalate.

    ``reuse_chips_dirs``: classify already-saved JPEGs (no Nearmap fetch).
    Sites with no matching chips return ``error=no_saved_chips``.

    ``write_gate_accepts``: the pipeline's write gate as a yes/no on one call.
    With it, Nearmap sides are bought one at a time (North first) and buying
    stops once the gate accepts the call, so a side is bought only while the
    gate still holds the site out.

    FCC/TowerSource is the tower path (unique hit ≤25 m skips this). No DB
    hit is the rooftop path: pick the host building (parking-lot pin vs
    Census, from ``ROOFTOP_HOST_OFFSET_M``), then buy obliques there.

    ``presence_only``: Confirm a building roof at the pin (ConnectX rooftop
    audit). Gemini does not need cellular gear. Skip Claude, zoom, and
    cell-equipment gates. NAIP first; Nearmap only if that pass does not
    confirm a rooftop (unless NAIP_ONLY=1).

    ``db_backed``: FCC/TowerSource already matched. NAIP towers that already
    decided cell at medium+ confidence skip Vert/obliques. OSM communication
    towers skip obliques too, but are not a database hit (MatchSource stays
    none). Imagery-only tower+cell still fetches obliques. Empty NAIP plus
    OSM with no building/tower skips Nearmap.

    One Nearmap pack at the winner. A second pack at the unused pin/Census
    point if the first pack is empty, an unlocked rooftop, or the pin and
    Census disagree (first pack may be the wrong building).
    """
    from classifier import asset_classifier as ac
    from classifier import imagery
    from classifier.views import has_obliques, nearmap_tier_for
    from enrichment import progress

    _refresh_classifier_flags(ac)
    ac.QUIET = True
    if chip_dir is not None:
        chip_dir = Path(chip_dir)
        chip_dir.mkdir(parents=True, exist_ok=True)
        ac.CHIP_DIR = chip_dir

    primary_provider, allow_claude_escalation = ac.resolve_ai_mode()
    if presence_only:
        allow_claude_escalation = False
    clients = _build_clients(ac, primary_provider, allow_claude_escalation)

    if verbose:
        mode = (
            f"Nearmap={'off' if ac.NAIP_ONLY else ('tiered' if ac.NEARMAP_TIERED else 'on')}"
            f" | AI={primary_provider}"
            f"{'+Claude' if allow_claude_escalation else ''}"
            + (" | rooftop presence (no cell-gear bar)" if presence_only else "")
        )
        progress.step(mode)

    pin_lat = float(pin_lat) if pin_lat is not None else float(lat)
    pin_lon = float(pin_lon) if pin_lon is not None else float(lon)
    classify_coord_source = "sf_pin"
    unused_point: tuple[float, float] | None = None
    osm_tower = False

    # FOOTPRINT_PIN_CHECK=1: fix an off-building pin before any imagery.
    footprint = None
    if not db_backed:
        from enrichment import footprints

        if footprints.enabled():
            footprint = footprints.pin_check(pin_lat, pin_lon, address_lat, address_lon)
            if footprint.status == footprints.STATUS_SNAPPED:
                lat, lon = footprint.anchor_lat, footprint.anchor_lon
                classify_coord_source = f"footprint_{footprint.source}"
                unused_point = (pin_lat, pin_lon)
            elif footprint.status == footprints.STATUS_OFF_BUILDING and footprint.building_lat is not None:
                # Building 30-60 m away: keep the pin (a tower there stays in
                # frame) and let the second-pack rule look at the building.
                unused_point = (footprint.building_lat, footprint.building_lon)
            if verbose:
                progress.result(
                    f"footprint: {footprint.status}"
                    + (f" ({footprint.source}, {footprint.distance_m:.0f} m)"
                       if footprint.distance_m is not None else "")
                )
    footprint_anchored = footprint is not None and footprint.status in {"inside", "snapped", "off_building"}

    prompt = classification_prompt_for_run(
        presence_only=presence_only,
        input_confidence=input_confidence,
    )
    input_conf = ac.normalize_input_confidence(input_confidence)

    skip_paid_imagery = bool(ac.NAIP_ONLY)
    reuse_dirs = [Path(p) for p in (reuse_chips_dirs or []) if p]
    reuse_saved = bool(reuse_dirs)
    saved_pack: dict[str, Any] | None = None
    # SAVED_NEARMAP_CHIPS=1: classify on Nearmap chips an earlier run already
    # bought for this site (no new spend); sites without any keep the normal path.
    library_reuse = False
    if not reuse_saved and not presence_only and env_flag("SAVED_NEARMAP_CHIPS", True):
        pack = load_saved_chip_pack(saved_nearmap_chip_dirs(), site_id, require_nearmap=True)
        saved_views = pack.get("nearmap_views") or {}
        purchases_allowed = not ac.NAIP_ONLY and bool(imagery.nearmap_api_key())
        if not reusable_nearmap_views(saved_views, purchases_allowed=purchases_allowed):
            pack = {"naip": None, "nearmap_views": {}, "source_dir": None}
        source = pack["source_dir"].parent.name if pack.get("nearmap_views") else ""
        if not pack.get("nearmap_views") and env_flag("NEARMAP_CACHE_ONLY", True):
            # Tiles bought for neighbouring sites, stitched from disk (never billed).
            cached, _date = imagery.cached_nearmap_views(lat, lon)
            if reusable_nearmap_views(cached, purchases_allowed=purchases_allowed):
                pack = {"naip": None, "nearmap_views": cached, "source_dir": None}
                source = "tile cache"
        if pack.get("nearmap_views"):
            saved_pack, reuse_saved, library_reuse = pack, True, True
            if verbose:
                progress.step(f"saved Nearmap ({len(pack['nearmap_views'])} views) from {source}")
        elif env_flag("SAVED_CHIPS_ONLY"):
            if verbose:
                progress.warn("no saved chips — skip (SAVED_CHIPS_ONLY=1)")
            return {
                "site_type": "no_imagery",
                "error": "no_saved_chips",
                "lat": lat,
                "lon": lon,
            }
    skip_nearmap_fetch = skip_paid_imagery or reuse_saved
    purchase_ok = (
        bool(ac.NEARMAP_API_KEY)
        and not ac.NAIP_ONLY
        and (not skip_nearmap_fetch or library_reuse)
    )
    # With the write gate, the first pass stops at Vert + North for a call the
    # escalation judges (see ac.escalation_judges). Claude's confirm and the
    # escalation below buy each further side one at a time, and only while the gate
    # holds the site out. Other calls and presence-only calls keep the first pass's
    # own oblique rule.
    post_confirm = (
        write_gate_accepts is not None
        and not presence_only
        and purchase_ok
        and env_flag("DISPUTE_EXTRA_OBLIQUES", True)
    )
    if reuse_saved and not library_reuse:
        saved_pack = load_saved_chip_pack(reuse_dirs, site_id)
        if not saved_chip_pack_usable(saved_pack):
            if verbose:
                progress.warn("no saved chips — skip (no Nearmap fetch)")
            return {
                "site_type": "no_imagery",
                "error": "no_saved_chips",
                "lat": lat,
                "lon": lon,
            }
        if verbose:
            n_nm = len(saved_pack.get("nearmap_views") or {})
            progress.step(
                f"reuse saved chips ({n_nm} Nearmap"
                f"{' + NAIP' if saved_pack.get('naip') is not None else ''})"
            )

    img = None
    naip_meta = None
    naip_geo = None

    def _osm_at(la: float, lo: float) -> dict:
        try:
            from enrichment.osm_prefilter import lookup_osm_features

            return lookup_osm_features(la, lo)
        except Exception:  # noqa: BLE001
            return {"ok": False}

    if not skip_nearmap_fetch:
        from enrichment.geo import (
            mismatch_osm_is_decisive,
            pick_classify_anchor,
            should_compare_rooftop_hosts,
        )

        pin_osm = _osm_at(pin_lat, pin_lon)
        osm_tower = bool(pin_osm.get("communication_tower"))
        if osm_tower and verbose:
            progress.result("OSM communication tower nearby")
        if (
            not footprint_anchored
            and should_compare_rooftop_hosts(
                pin_address_offset_m, db_backed=db_backed
            )
            and address_lat is not None
            and address_lon is not None
        ):
            addr_lat_f = float(address_lat)
            addr_lon_f = float(address_lon)
            addr_osm = _osm_at(addr_lat_f, addr_lon_f)
            if addr_osm.get("communication_tower"):
                osm_tower = True
                if verbose:
                    progress.result("OSM communication tower at Census address")
            if mismatch_osm_is_decisive(pin_osm, addr_osm):
                pick, reason = pick_classify_anchor(
                    pin_osm=pin_osm, address_osm=addr_osm
                )
                if pick == "address":
                    lat, lon = addr_lat_f, addr_lon_f
                    classify_coord_source = "census_address"
                    unused_point = (pin_lat, pin_lon)
                else:
                    unused_point = (addr_lat_f, addr_lon_f)
                if verbose:
                    progress.result(f"rooftop host OSM → {pick} ({reason})")
            else:
                # OSM tie: keep the SF pin. Dual NAIP cannot see rooftop gear
                # and only repeats two Gemini screens before Nearmap.
                unused_point = (addr_lat_f, addr_lon_f)
                classify_coord_source = "sf_pin"
                if verbose:
                    progress.result(
                        "rooftop host OSM tie — keep SF pin (skip dual NAIP)"
                    )
        elif verbose and pin_osm.get("ok") and not (
            pin_osm.get("has_building") or pin_osm.get("has_tower_or_mast")
        ):
            progress.result(
                "OSM: no building/tower at pin (Nearmap only if NAIP finds a site)"
            )

    if reuse_saved and saved_pack is not None and not (
        library_reuse and saved_pack.get("naip") is None
    ):
        img = saved_pack.get("naip")
        naip_chip_m = ac.CHIP_SIZE_M
        img_date = None
        if verbose:
            progress.result("skip NAIP fetch (saved chips)")
    else:
        if verbose:
            progress.step("NAIP fetch")
        if img is None:
            img, naip_meta, naip_geo = ac.fetch_chip(lat, lon)
        img_date = (naip_meta or {}).get("image_date")
        naip_chip_m = (naip_meta or {}).get("naip_chip_m") or ac.CHIP_SIZE_M

    # Supplemental street-level views for the chosen anchor.
    # Without SUPPLEMENTAL_CAN_CONFIRM they only join calls that already carry
    # Nearmap views, so the buy-Nearmap decision is unchanged (evidence only).
    supplemental_views: list = []
    if not presence_only and (library_reuse or consistency_pass or not reuse_saved):
        supplemental_views = _supplemental_for_site(
            lat, lon, site_id=site_id, chip_dir=chip_dir, state=site_state, verbose=verbose
        )
    from classifier.views import supplemental_can_confirm as _can_confirm

    supplemental_can_confirm = _can_confirm()
    if supplemental_can_confirm and supplemental_views:
        prompt += STREET_BOX_NOTE

    nearmap_views: dict = {}
    nearmap_date = None
    # The Vert view alone locked a tower (see vert_only_tower_locks); set at the classify call.
    vert_first_pending = False
    if reuse_saved and saved_pack is not None:
        nearmap_views = dict(saved_pack.get("nearmap_views") or {})
    elif not skip_nearmap_fetch and not ac.NEARMAP_TIERED:
        try:
            nearmap_views, nearmap_date = imagery.fetch_nearmap_views(lat, lon)
        except Exception as exc:  # noqa: BLE001
            if verbose:
                progress.warn(f"Nearmap fetch failed: {exc}")

    if img is None and not nearmap_views and not (
        not skip_nearmap_fetch and ac.NEARMAP_TIERED and ac.NEARMAP_API_KEY
    ):
        if verbose:
            progress.warn("No imagery")
        return {
            "site_type": "no_imagery",
            "error": "no_imagery",
            "lat": lat,
            "lon": lon,
        }

    def build_views(nm_views, naip_img=None, chip_m=None, *, street=True):
        views_out = _labeled_views(
            ac,
            img if naip_img is None else naip_img,
            naip_chip_m if chip_m is None else chip_m,
            nm_views,
            chip_dir=chip_dir,
            site_id=site_id,
        )
        if street and supplemental_views and (nm_views or supplemental_can_confirm):
            views_out = views_out + supplemental_views
        return views_out

    chip_path = None
    if img is not None and chip_dir is not None:
        chip_path = chip_dir / f"{site_id}_NAIP.jpg"
        img.save(chip_path, quality=90)

    primary_model = primary_provider
    escalation_model = None
    escalation_reason_str = None
    classification_stage = "primary"
    zoom_count = 0
    nearmap_tier = "naip_only"
    views: list = []

    if reuse_saved:
        views = build_views(nearmap_views)
        if verbose:
            progress.step("classify saved chips (no Nearmap fetch)")
        res, primary_model, escalation_model, escalation_reason_str = (
            ac.classify_with_routing(
                primary_provider,
                clients,
                views,
                prompt,
                input_conf,
                escalate=False,
                screen=False,
            )
        )
        nearmap_tier = nearmap_tier_for(nearmap_views)
        classification_stage = "chip_reuse"
    elif skip_paid_imagery:
        if img is None:
            return {
                "site_type": "no_imagery",
                "error": "no_naip_imagery",
                "lat": lat,
                "lon": lon,
            }
        views = build_views({})
        if verbose:
            progress.step("Gemini classify (NAIP)")
        res, primary_model, escalation_model, escalation_reason_str = (
            ac.classify_with_routing(
                primary_provider,
                clients,
                views,
                prompt,
                input_conf,
                escalate=False,
                screen=True,
            )
        )
        nearmap_tier = "naip_only"
    elif presence_only:
        from enrichment.bucketing import rooftop_presence_confirmed

        if img is None and (skip_nearmap_fetch or not ac.NEARMAP_API_KEY):
            return {
                "site_type": "no_imagery",
                "error": "no_naip_imagery",
                "lat": lat,
                "lon": lon,
            }
        views = build_views({})
        if img is not None:
            if verbose:
                progress.step("Gemini classify (NAIP rooftop presence)")
            res, primary_model, escalation_model, escalation_reason_str = (
                ac.classify_with_routing(
                    primary_provider,
                    clients,
                    views,
                    prompt,
                    input_conf,
                    escalate=False,
                    screen=True,
                )
            )
            nearmap_tier = "naip_only"
        else:
            res = {"site_type": "no_imagery", "site_confidence": 0}
            nearmap_tier = "naip_only"
        if rooftop_presence_confirmed(res):
            if verbose:
                progress.result("NAIP rooftop confirmed — skip Nearmap")
        elif skip_nearmap_fetch or not ac.NEARMAP_API_KEY:
            if verbose:
                progress.result("NAIP unconfirmed — no Nearmap")
        else:
            if verbose:
                progress.step("NAIP unconfirmed — buy Nearmap Vert+obliques")
            try:
                nearmap_views, nearmap_date = imagery.fetch_nearmap_views(lat, lon)
            except Exception as exc:  # noqa: BLE001
                nearmap_views, nearmap_date = {}, None
                if verbose:
                    progress.warn(f"Nearmap fetch failed: {exc}")
            if nearmap_views:
                views = build_views(nearmap_views)
                res, primary_model, escalation_model, escalation_reason_str = (
                    ac.classify_with_routing(
                        primary_provider,
                        clients,
                        views,
                        prompt,
                        input_conf,
                        escalate=False,
                    )
                )
                nearmap_tier = nearmap_tier_for(nearmap_views)
            else:
                nearmap_tier = "no_coverage"
    elif ac.NEARMAP_TIERED:
        if verbose:
            progress.step("Tiered Nearmap classify")
        res, nearmap_views, nearmap_date, nearmap_tier, views = ac.classify_with_tiers(
            lat,
            lon,
            img,
            primary_provider,
            clients,
            prompt,
            input_conf,
            build_views,
            naip_age_years=(naip_meta or {}).get("image_age_years"),
            db_backed=db_backed,
            osm_tower=osm_tower,
            nearmap_required=min_oblique_sides > 0,
            obliques_after_confirm=post_confirm,
            # Tower-first runs on the first pass of a gate-driven call only. A retry
            # (min_oblique_sides) buys its side as before.
            vert_tower_lock=(
                vert_only_tower_locks
                if post_confirm and not min_oblique_sides and env_flag("NEARMAP_VERT_TOWER_FIRST", True)
                else None
            ),
        )
        vert_first_pending = bool(res.get("vert_first_lock"))
        primary_model = primary_provider
    else:
        if verbose:
            progress.step("classify")
        views = build_views(nearmap_views)
        res, primary_model, escalation_model, escalation_reason_str = (
            ac.classify_with_routing(
                primary_provider,
                clients,
                views,
                prompt,
                input_conf,
                escalate=False,
            )
        )
        nearmap_tier = "full" if nearmap_views else "naip_only"

    if verbose:
        progress.result(
            f"{res.get('site_type')} conf={res.get('site_confidence')} tier={nearmap_tier}"
        )

    # Rooftop path: first Nearmap pack empty or HVAC-without-lock → one pack
    # at the other pin/Census point. Never both up front. Skip when the first
    # full+oblique pack is already empty with no cell (False or null).
    from enrichment.cost_policy import should_spend_second_nearmap

    site_now = str(res.get("site_type") or "").strip().lower()
    rooftop_unlocked = (
        site_now == "rooftop"
        and res.get("cell_equipment") is not True
        and not ac.has_locked_oblique_asset_box(res)
    )
    first_tier = str(nearmap_tier or "").strip().lower()
    second_nearmap = ""
    from enrichment.bucketing import rooftop_presence_confirmed

    # A Vert-only tower lock buys no further pack, not even one at another point.
    if not (
        presence_only and rooftop_presence_confirmed(res)
    ) and not vert_first_pending and should_spend_second_nearmap(
        unused_point=unused_point,
        skip_paid_imagery=skip_nearmap_fetch,
        has_nearmap_key=bool(ac.NEARMAP_API_KEY),
        site_type=res.get("site_type"),
        site_confidence=res.get("site_confidence"),
        nearmap_tier=nearmap_tier,
        rooftop_unlocked=rooftop_unlocked,
        cell_equipment=res.get("cell_equipment"),
        pin_address_mismatch=pin_address_mismatch,
    ):
        second_nearmap = "spent"
        assert unused_point is not None
        o_lat, o_lon = unused_point
        if verbose:
            progress.step("Nearmap at other rooftop-host point")
        try:
            other_nm, other_date = imagery.fetch_nearmap_views(
                o_lat, o_lon, purpose="second"
            )
        except Exception as exc:  # noqa: BLE001
            other_nm, other_date = {}, None
            if verbose:
                progress.warn(f"other-point Nearmap failed: {exc}")
        if other_nm:
            other_img, other_meta, other_geo = ac.fetch_chip(o_lat, o_lon)
            other_chip_m = (other_meta or {}).get("naip_chip_m") or ac.CHIP_SIZE_M
            if other_img is not None and chip_dir is not None:
                other_img.save(chip_dir / f"{site_id}_NAIP_mismatch.jpg", quality=90)
            other_views = _labeled_views(
                ac,
                other_img,
                other_chip_m,
                other_nm,
                chip_dir=chip_dir,
                site_id=site_id,
            )
            other_res, _, _, _ = ac.classify_with_routing(
                primary_provider,
                clients,
                other_views,
                prompt,
                input_conf,
                escalate=False,
            )
            if ac.scout_result_wins(res, other_res):
                screen_keep = {
                    "naip_screen_site_type": res.get("naip_screen_site_type"),
                    "naip_screen_site_confidence": res.get(
                        "naip_screen_site_confidence"
                    ),
                    "naip_screen_cell_equipment": res.get(
                        "naip_screen_cell_equipment"
                    ),
                }
                res = other_res
                for key, value in screen_keep.items():
                    if value not in (None, ""):
                        res[key] = value
                lat, lon = o_lat, o_lon
                img = other_img if other_img is not None else img
                naip_geo = other_geo or naip_geo
                naip_chip_m = other_chip_m
                if other_meta:
                    naip_meta = {**(naip_meta or {}), **other_meta}
                    img_date = other_meta.get("image_date") or img_date
                nearmap_views = other_nm
                nearmap_date = other_date or nearmap_date
                views = other_views
                nearmap_tier = nearmap_tier_for(nearmap_views)
                classification_stage = "mismatch_second_look"
                pin_eps = 1e-5
                if (
                    abs(o_lat - pin_lat) < pin_eps
                    and abs(o_lon - pin_lon) < pin_eps
                ):
                    classify_coord_source = "sf_pin"
                else:
                    classify_coord_source = "census_address"
                if verbose:
                    progress.result(
                        f"other point → {res.get('site_type')} "
                        f"conf={res.get('site_confidence')}"
                    )
            elif verbose:
                progress.result("other point did not beat first Nearmap pack")
    elif unused_point is not None:
        from enrichment.cost_policy import nearmap_empty_is_locked

        if nearmap_empty_is_locked(
            res.get("site_type"), res.get("site_confidence"), first_tier
        ):
            second_nearmap = "skipped_empty_lock"
            if verbose:
                progress.result(
                    "first Nearmap locked empty @0.90 — skip second pack"
                )

    nearmap_aoi_m = imagery.NEARMAP_CHIP_M if nearmap_views else None
    stage_provider = primary_provider

    obliques = has_obliques(nearmap_views)
    nearmap_settled_other = (
        nearmap_tier == "full"
        and obliques
        and res.get("site_type") in ("other", "unclear")
    )
    nearmap_blocks_rescue = ac.nearmap_full_blocks_rescue(
        res, nearmap_tier=nearmap_tier, has_obliques=obliques
    )
    nearmap_tier_now = str(nearmap_tier or "").strip().lower()
    nearmap_looked = nearmap_tier_now in {
        "full",
        "vert_only",
        "wide_aoi",
    }
    no_nearmap_coverage = nearmap_tier_now == "no_coverage"
    pin_offset_scout = (
        not presence_only
        and not reuse_saved
        and not nearmap_blocks_rescue
        and not no_nearmap_coverage
        and ac.needs_pin_offset_scout(res)
    )
    # Arenas and other large roofs: the pin chip can miss parapet gear.
    # FORCE_ROOF_SCOUT=1 still buys the wide Vert scout and a re-center
    # pack when that scout finds a host, even if the pin pack said "other"
    # or locked an HVAC-only box. It never overrides NAIP_ONLY. Where a skip
    # flag holds (saved chips, the consistency re-check), the scout and the
    # re-center read cached tiles only, so they never buy.
    force_roof_scout = (
        env_flag("FORCE_ROOF_SCOUT")
        and not skip_paid_imagery
        and not presence_only
        and not no_nearmap_coverage
        and str(res.get("site_type") or "").strip().lower()
        in {"rooftop", "tower", "other", "unclear"}
    )
    if force_roof_scout:
        pin_offset_scout = True
        nearmap_blocks_rescue = False
    naip_rescue = (
        not presence_only
        and not reuse_saved
        and not nearmap_blocks_rescue
        and not pin_offset_scout
        and not nearmap_looked
        and not no_nearmap_coverage
        and ac.needs_naip_rescue(res)
    )
    site_now = str(res.get("site_type") or "").strip().lower()
    # Snapshot before wide/zoom so a rejected re-center can restore a weak rooftop.
    pre_scout_res = dict(res)
    if no_nearmap_coverage and verbose:
        progress.result(
            "No Nearmap coverage — rooftop cannot be confirmed "
            "(skip NAIP 500 m / zoom fishing)"
        )
    elif nearmap_looked and site_now in ("other", "unclear") and verbose:
        progress.result("Nearmap already searched this point — skip NAIP wide/zoom")
    elif ac.confident_no_asset(res) and verbose:
        progress.result("Confident NAIP other — skip wide/zoom rescue")
    elif nearmap_blocks_rescue and verbose:
        progress.result(
            "Nearmap full+obliques: locked HVAC rooftop — skip wide/zoom rescue"
        )
    elif pin_offset_scout and verbose:
        progress.result(
            "Rooftop cell unconfirmed — Nearmap wide AOI (no 500 m NAIP) "
            f"(cell={res.get('cell_equipment')!r})"
        )
    elif naip_rescue and verbose:
        progress.result(
            "Weak NAIP other/unclear — NAIP wide/zoom only "
            f"(conf={res.get('site_confidence')})"
        )

    # Wide Nearmap AOI — rooftops only (not empty-field hunting).
    # NEARMAP_WIDE_SCOUT=vert (default): a zoom-19 Vert-only scout (~1/10 the
    # bytes of a full 250 m pack). A candidate is confirmed by the re-center
    # pack below; otherwise the pin-centered pack stands. =full restores the
    # 250 m Vert + obliques pack.
    vert_scout = WIDE_SCOUT_MODE != "full"
    pin_pack = (nearmap_views, nearmap_date, nearmap_aoi_m, views, nearmap_tier)
    if (
        pin_offset_scout
        and (not skip_nearmap_fetch or force_roof_scout)
        and ac.NEARMAP_API_KEY
        and not no_nearmap_coverage
        and not vert_first_pending
    ):
        try:
            if verbose:
                progress.step(
                    f"Nearmap wide {'Vert scout z' + str(imagery.NEARMAP_SCOUT_ZOOM) if vert_scout else 'AOI'}"
                    f" ({imagery.NEARMAP_FALLBACK_CHIP_M}m)"
                )
            if skip_nearmap_fetch:
                # Saved chips: the scout may read only tiles already on disk, never buy.
                wide_views, wide_date = imagery.cached_nearmap_views(
                    lat,
                    lon,
                    chip_m=imagery.NEARMAP_FALLBACK_CHIP_M,
                    views=["Vert"] if vert_scout else None,
                    zoom=imagery.NEARMAP_SCOUT_ZOOM if vert_scout else None,
                )
            else:
                wide_views, wide_date = imagery.fetch_nearmap_views(
                    lat,
                    lon,
                    imagery.NEARMAP_FALLBACK_CHIP_M,
                    views=["Vert"] if vert_scout else None,
                    zoom=imagery.NEARMAP_SCOUT_ZOOM if vert_scout else None,
                    purpose="wide",
                )
        except Exception as exc:  # noqa: BLE001
            wide_views, wide_date = {}, None
            if verbose:
                progress.warn(f"wide Nearmap failed: {exc}")
        if wide_views:
            wide_res, _, _, _ = ac.classify_with_routing(
                stage_provider,
                clients,
                build_views(wide_views),
                prompt,
                input_conf,
                escalate=False,
            )
            adopt = not vert_scout or _scout_found_candidate(ac, wide_res)
            if adopt:
                res = wide_res
                nearmap_views = wide_views
                nearmap_date = wide_date or nearmap_date
                nearmap_aoi_m = imagery.NEARMAP_FALLBACK_CHIP_M
                views = build_views(wide_views)
                classification_stage = "wide_aoi"
                nearmap_tier = "wide_aoi"
            if verbose:
                progress.result(
                    f"wide → {wide_res.get('site_type')} conf={wide_res.get('site_confidence')}"
                    + ("" if adopt else " (no candidate — keep pin pack)")
                )

    # NAIP wide — only when Nearmap never ran (coverage miss). Rooftop pin-offset
    # already bought a wide Nearmap AOI; do not also fish 500 m NAIP.
    wide_was_other = False
    if (
        naip_rescue
        and not ac.confident_no_asset(res)
        and ac.WIDE_AOI_STAGE
        and img is not None
        and ac.NAIP_WIDE_CHIP_M > ac.CHIP_SIZE_M
        and res.get("site_type") in ("other", "unclear")
        and res.get("cell_equipment") is not True
    ):
        if verbose:
            progress.step(f"NAIP wide ({int(ac.NAIP_WIDE_CHIP_M)}m)")
        wide_img, wide_meta, wide_geo = ac.fetch_chip(
            lat, lon, chip_m=ac.NAIP_WIDE_CHIP_M
        )
        if wide_img is not None:
            views = build_views(
                nearmap_views, naip_img=wide_img, chip_m=ac.NAIP_WIDE_CHIP_M
            )
            wide_res, _, _, _ = ac.classify_with_routing(
                stage_provider,
                clients,
                views,
                prompt,
                input_conf,
                escalate=False,
            )
            if ac.scout_result_wins(res, wide_res):
                res = wide_res
                img = wide_img
                naip_geo = wide_geo
                naip_chip_m = ac.NAIP_WIDE_CHIP_M
                if wide_meta:
                    naip_meta = {**(naip_meta or {}), **wide_meta}
                    img_date = wide_meta.get("image_date") or img_date
                if chip_dir is not None:
                    chip_path = chip_dir / f"{site_id}_NAIP_wide.jpg"
                    wide_img.save(chip_path, quality=90)
                classification_stage = "wide_aoi"
                nearmap_tier = "naip_wide"
                if verbose:
                    progress.result(
                        f"naip-wide → {res.get('site_type')} conf={res.get('site_confidence')}"
                    )
            if str(wide_res.get("site_type") or "").strip().lower() == "other":
                wide_was_other = True

    # Zoom stage — skip when wide AOI also returned other.
    # NAIP other/unclear always zooms when ZOOM_STAGE is on. Pin-offset still
    # zooms rooftops (facade/parapet may sit just outside the pin chip).
    zoom_types = (
        ("other", "unclear", "rooftop") if pin_offset_scout else ("other", "unclear")
    )
    if (
        not presence_only
        and not ac.confident_no_asset(res)
        and not wide_was_other
        and ac.ZOOM_STAGE
        and res.get("site_type") in zoom_types
        and res.get("cell_equipment") is not True
    ):
        source_label, source_img = None, None
        if nearmap_views.get("Vert"):
            source_label, source_img = "Nearmap top-down", nearmap_views["Vert"]
        elif img is not None:
            source_label, source_img = "NAIP top-down", img
        if source_img is not None:
            if verbose:
                progress.step("zoom scout")
            zoom_res, zoom_count = ac.run_zoom_stage(
                stage_provider,
                clients,
                site_id,
                views,
                source_label,
                source_img,
                max_crops=ac.ZOOM_MAX_CANDIDATES,
            )
            if ac.scout_result_wins(res, zoom_res):
                res = zoom_res
                classification_stage = "zoom"
                nearmap_tier = "zoom"
                if verbose:
                    progress.result(
                        f"zoom → {res.get('site_type')} conf={res.get('site_confidence')}"
                    )

    # Pin-offset rescue: if pin-centered Nearmap was weak/other but wide/zoom
    # found a positive, re-center Nearmap on the asset box and require confirmation.
    pin_centered_weak = nearmap_settled_other or force_roof_scout or (
        str(pre_scout_res.get("site_type") or "").lower() == "rooftop"
        and pre_scout_res.get("cell_equipment") is not True
        and not nearmap_blocks_rescue
    )
    from_scout = classification_stage in {"wide_aoi", "zoom"} or nearmap_tier in {
        "wide_aoi",
        "naip_wide",
        "zoom",
    }
    # A Vert-only scout cannot see facade gear, so a located candidate is
    # enough to buy the re-center pack; that pack must still confirm cell.
    scout_found_cell = from_scout and (
        _scout_found_candidate(ac, res)
        if vert_scout and nearmap_tier == "wide_aoi"
        else (
            res.get("site_type") in ac._positive_site_types()
            and res.get("cell_equipment") is True
        )
    )
    if (
        pin_centered_weak
        and scout_found_cell
        and (not skip_paid_imagery or force_roof_scout)
        and ac.NEARMAP_API_KEY
    ):
        box = res.get("asset_box_2d")
        if isinstance(box, str):
            try:
                box = json.loads(box)
            except json.JSONDecodeError:
                box = None
        located = None
        box_view = res.get("asset_view")
        if box and imagery._is_naip_view(box_view) and naip_geo:
            located = imagery.box_to_latlon(naip_geo, box)
        elif box and box_view and "top-down" in str(box_view).lower():
            chip_m = float(nearmap_aoi_m or imagery.NEARMAP_CHIP_M)
            located = imagery.box_to_latlon_centered(lat, lon, chip_m, box)
        if located:
            cand_lat, cand_lon, cand_offset = located
            if cand_offset >= 20:
                if verbose:
                    progress.step(
                        f"re-center Nearmap ({cand_offset:.0f}m from pin)"
                    )
                try:
                    if skip_nearmap_fetch:
                        # Saved chips: cached tiles only, as for the scout.
                        recenter_views, recenter_date = imagery.cached_nearmap_views(cand_lat, cand_lon)
                    else:
                        recenter_views, recenter_date = imagery.fetch_nearmap_views(
                            cand_lat, cand_lon, purpose="recenter"
                        )
                except Exception as exc:  # noqa: BLE001
                    recenter_views, recenter_date = {}, None
                    if verbose:
                        progress.warn(f"re-center Nearmap failed: {exc}")
                if recenter_views:
                    views = build_views(recenter_views)
                    check, _, _, _ = ac.classify_with_routing(
                        stage_provider,
                        clients,
                        views,
                        prompt,
                        input_conf,
                        escalate=False,
                    )
                    ok = (
                        check.get("site_type") in ac._positive_site_types()
                        and check.get("cell_equipment") is True
                    )
                    if ok:
                        res = check
                        lat, lon = cand_lat, cand_lon
                        nearmap_views = recenter_views
                        nearmap_date = recenter_date or nearmap_date
                        nearmap_aoi_m = imagery.NEARMAP_CHIP_M
                        classification_stage = "pin_recenter"
                        nearmap_tier = nearmap_tier_for(nearmap_views)
                        if verbose:
                            progress.result(
                                f"re-center confirmed → {res.get('site_type')} "
                                f"cell={res.get('cell_equipment')}"
                            )
                    else:
                        # Restore pin-centered result (weak rooftop) rather than
                        # forcing other when re-center rejects a wide scout hit.
                        res = dict(pre_scout_res)
                        classification_stage = "pin_recenter_rejected"
                        if vert_scout and nearmap_tier == "wide_aoi":
                            (nearmap_views, nearmap_date, nearmap_aoi_m, views,
                             nearmap_tier) = pin_pack
                        if verbose:
                            progress.result(
                                "re-center rejected — keep pin-centered result"
                            )

    # Stamp imagery context before escalation / dual-model.
    res["nearmap_tier"] = nearmap_tier
    res["nearmap_views"] = ",".join(nearmap_views) if nearmap_views else None
    res["classification_stage"] = classification_stage
    res["gemini_pre_escalation_cell"] = res.get("cell_equipment")
    res["gemini_pre_escalation_cell_conf"] = res.get("cell_equipment_confidence")
    res["gemini_pre_escalation_evidence"] = res.get("cell_equipment_evidence")
    res["gemini_pre_escalation_gear"] = res.get("cell_gear_kind")
    from_wide_rescue = classification_stage in {
        "wide_aoi",
        "zoom",
        "pin_recenter_rejected",
    } or nearmap_tier in {"naip_wide", "wide_aoi"}
    # Validated pin-recenter is NOT treated as a risky wide rescue.
    if classification_stage == "pin_recenter":
        from_wide_rescue = False

    # Claude escalation after imagery stages.
    if (
        not presence_only
        and allow_claude_escalation
        and ac.should_attempt_claude_escalation(res)
    ):
        if verbose:
            progress.step("Claude escalate?")
        pre_escalation = dict(res)
        res, escalation_model, escalation_reason_str = ac.maybe_escalate_to_claude(
            res, clients, views, prompt, input_conf, allow=True
        )
        # A fresh Claude result drops the Nearmap context the confirm step and
        # write gates read; carry it over.
        for key in ("nearmap_tier", "nearmap_views", "classification_stage"):
            if res.get(key) in (None, "") and pre_escalation.get(key) not in (None, ""):
                res[key] = pre_escalation[key]
        if verbose and escalation_model:
            progress.result(
                f"escalated ({escalation_reason_str}) → {res.get('site_type')}"
            )

    # Dispute-loop telemetry, recorded on every path (blank on presence-only,
    # which never runs the dispute loop).
    pre_dispute_site_type = ""
    pre_dispute_other_locked = ""
    bought = relooks = 0
    if presence_only:
        res["cell_models_agree"] = False
    else:
        # Final HVAC false-positive guard for rooftop cell=true.
        res = ac.gate_weak_rooftop_cell_claim(res)
        # Dual-model Haiku/Sonnet covers HVAC FPs; skip a second full-scene recheck.
        res = ac.gate_weak_stealth_tower_claim(res)
        # Repair missing/invalid boxes before crop + dual-model.
        box_provider = primary_provider if not escalation_model else "claude"
        res = ac.maybe_repair_rooftop_asset_box(box_provider, clients, res, views)
        res = ac.gate_weak_rooftop_cell_claim(res)
        res = ac.gate_weak_stealth_tower_claim(res)
        # Dual-model Haiku crop confirm covers the old Gemini crop recheck.
        # No usable box ⇒ cannot keep rooftop cell=true (proof chain incomplete).
        res = ac.enforce_rooftop_cell_requires_box(res, views)
        # Claude confirms on Nearmap only when street photos cannot confirm: a
        # box it draws on one is never written (2026-11-03: two rooftops Claude
        # agreed on at 0.88 / 0.92 stayed held out after all four sides).
        def confirm_base() -> list:
            if nearmap_views and not supplemental_can_confirm:
                return build_views(nearmap_views, street=False)
            return views

        confirm_views, used_crop = ac.build_cell_confirm_views(res, confirm_base())
        if (
            str(res.get("site_type") or "").lower() == "rooftop"
            and res.get("cell_equipment") is True
            and not used_crop
        ):
            # Last resort: do not dual-confirm full-scene when box/crop failed.
            res = ac.enforce_rooftop_cell_requires_box(res, views)
            confirm_views, used_crop = ac.build_cell_confirm_views(res, confirm_base())
        if used_crop and verbose:
            progress.step("dual-model on cell crop")
        res, dual_model, cell_agree = ac.confirm_rooftop_cell_with_claude(
            res,
            clients,
            confirm_views,
            # Imagery-only sites need agree_crop / agree_localize, so a plain
            # escalation "agree" only short-circuits for DB-backed sites.
            already_escalated=bool(escalation_model) and db_backed,
            allow_soft_keep=False,
            from_wide_rescue=from_wide_rescue,
            used_crop=used_crop,
            allow_gemini_solo=False,
            all_views=confirm_base(),
        )
        # Escalate on qualification, not on Gemini's confidence: until Claude
        # confirms the gear at the imagery-only bar, buy the next side this site
        # has not been seen from (North, East, South, West), one at a time, and
        # check again. A Gemini gear claim is re-checked by Claude on the new
        # side; with no claim yet, Gemini first looks at every view again. Gear
        # on one face only is common (8 of 13 gear sites in the 2026-10-08
        # direction test). DISPUTE_EXTRA_OBLIQUES=0 turns this off.
        def gate_view(call: dict[str, Any], dual: str | None) -> dict[str, Any]:
            # Without a gate the call is used as is (the old Claude qualification).
            if write_gate_accepts is None:
                return call
            return write_gate_view(
                call,
                lat=lat,
                lon=lon,
                naip_geo=naip_geo,
                nearmap_aoi_m=nearmap_aoi_m,
                nearmap_views=nearmap_views,
                nearmap_tier=nearmap_tier,
                classification_stage=classification_stage,
                escalation_model=escalation_model,
                dual_model=dual,
            )

        def needs_another_side() -> bool:
            # ``min_oblique_sides``: the pipeline re-checks a call that failed the
            # strict second pass with one more side than it had.
            seen = sum(1 for v in ALL_OBLIQUE_DIRECTIONS if v in nearmap_views)
            reached = classification_reached(gate_view(res, dual_model), cell_agree, write_gate_accepts)
            if env_flag("DISPUTE_OTHER_LOCK_STOP", False) and other_locked(res):
                reached = True  # the empty-lot lock (other_locked): buy no further side
            return not reached or seen < min_oblique_sides

        pre_dispute_site_type = str(res.get("site_type") or "")
        pre_dispute_other_locked = "1" if other_locked(res) else "0"
        # A Vert-only tower lock has no obliques, so it never reaches this block.
        if (
            needs_another_side()
            and ac.escalation_judges(res)
            and purchase_ok
            and env_flag("DISPUTE_EXTRA_OBLIQUES", True)
            and any(v in nearmap_views for v in ALL_OBLIQUE_DIRECTIONS)
        ):
            for stage in dispute_oblique_stages(nearmap_views, imagery.OBLIQUE_VIEWS):
                if not needs_another_side():
                    break
                if verbose:
                    progress.step(f"not qualified yet -> buy {', '.join(stage)} oblique")
                try:
                    extra, _extra_date = imagery.fetch_nearmap_views(
                        lat, lon, views=stage, purpose="oblique_extra"
                    )
                except Exception as exc:  # noqa: BLE001
                    extra = {}
                    if verbose:
                        progress.warn(f"extra oblique fetch failed: {exc}")
                if not extra:
                    continue
                nearmap_views.update(extra)
                bought += 1
                nearmap_tier = nearmap_tier_for(nearmap_views)
                if res.get("gemini_pre_escalation_cell") is not True:
                    # No gear claim yet: Gemini looks again with the new side.
                    views = build_views(nearmap_views)
                    relooks += 1
                    again = ac._classify_pass(primary_provider, clients, views, prompt, input_conf)
                    again = ac.gate_weak_stealth_tower_claim(ac.gate_weak_rooftop_cell_claim(again))
                    again["nearmap_tier"] = nearmap_tier
                    again["nearmap_views"] = ",".join(nearmap_views)
                    again["classification_stage"] = classification_stage
                    if (
                        again.get("cell_equipment") is not True
                        or str(again.get("site_type") or "").lower() not in {"rooftop", "tower"}
                    ):
                        continue
                    again["gemini_pre_escalation_cell"] = True
                    again["gemini_pre_escalation_cell_conf"] = again.get("cell_equipment_confidence")
                    again["gemini_pre_escalation_evidence"] = again.get("cell_equipment_evidence")
                    again["gemini_pre_escalation_gear"] = again.get("cell_gear_kind")
                    again = ac.enforce_rooftop_cell_requires_box(again, views)
                    again_views, again_crop = ac.build_cell_confirm_views(again, confirm_base())
                    res, dual_again, cell_agree = ac.confirm_rooftop_cell_with_claude(
                        again, clients, again_views, already_escalated=False,
                        allow_soft_keep=False, from_wide_rescue=from_wide_rescue,
                        used_crop=again_crop, allow_gemini_solo=False, all_views=confirm_base(),
                    )
                    dual_model = dual_again or dual_model
                    continue
                # Only the new directions (plus Vert): the model view cap would
                # otherwise drop them in favour of the obliques already judged.
                # No street photos unless they can confirm: a box drawn on one
                # cannot be written.
                focus = {k: v for k, v in nearmap_views.items() if k == "Vert" or k in extra}
                retry_views = build_views(focus, street=supplemental_can_confirm)
                retry = dict(res)
                retry.update({
                    "cell_equipment": True,
                    "cell_equipment_confidence": res.get("gemini_pre_escalation_cell_conf"),
                    "cell_equipment_evidence": res.get("gemini_pre_escalation_evidence"),
                    "cell_gear_kind": res.get("gemini_pre_escalation_gear") or "unclear",
                    "asset_box_2d": None,
                    "asset_view": None,
                    "nearmap_tier": nearmap_tier,
                })
                retry, dual_retry, agree_retry = ac.confirm_rooftop_cell_with_claude(
                    retry, clients, retry_views, already_escalated=False, allow_soft_keep=False,
                    from_wide_rescue=from_wide_rescue, used_crop=False,
                    allow_gemini_solo=False, all_views=retry_views,
                )
                # Keep the stronger of the two Claude answers, or the one the
                # write gate takes (e.g. a compact box on the new side).
                if agree_retry and (
                    not cell_agree
                    or _cell_conf(ac, retry) > _cell_conf(ac, res)
                    or (
                        # Judged with the model it would leave behind (see the adoption below).
                        classification_reached(
                            gate_view(retry, dual_retry or dual_model), True, write_gate_accepts
                        )
                        and not classification_reached(
                            gate_view(res, dual_model), cell_agree, write_gate_accepts
                        )
                    )
                ):
                    res, dual_model, cell_agree = retry, dual_retry or dual_model, True
            if verbose and bought and write_gate_accepts is not None and not needs_another_side():
                progress.step(f"classification reached after {bought} more side(s) — stop")
            views = build_views(nearmap_views)
        if dual_model and not escalation_model:
            escalation_model = dual_model
            escalation_reason_str = escalation_reason_str or (
                "gemini_high_conf_tower"
                if dual_model == "gemini_strong_solo"
                else "rooftop_dual_model_cell"
            )
        res["cell_models_agree"] = cell_agree
        # Soft-keep / agree must still have a box for candidacy confidence.
        if res.get("cell_equipment") is True:
            res = ac.enforce_rooftop_cell_requires_box(res, views)
            if res.get("cell_equipment") is not True:
                cell_agree = False
                res["cell_models_agree"] = False
        res = ac.align_site_evidence_with_cell(res)

    asset_lat = asset_lon = asset_offset_m = None
    asset_coord_source = None
    box, box_view = res.get("asset_box_2d"), res.get("asset_view")
    if box:
        located = imagery.locate_asset_box_latlon(
            lat=lat,
            lon=lon,
            box=box,
            box_view=box_view,
            naip_geo=naip_geo,
            nearmap_aoi_m=nearmap_aoi_m,
        )
        if located:
            asset_lat, asset_lon, asset_offset_m, asset_coord_source = located

    return {
        **(footprint.as_row() if footprint is not None else {}),
        "lat": lat,
        "lon": lon,
        "classify_coord_source": classify_coord_source,
        "pre_dispute_site_type": pre_dispute_site_type,
        "pre_dispute_other_locked": pre_dispute_other_locked,
        "dispute_sides_bought": str(bought),
        "dispute_gemini_relooks": str(relooks),
        "vert_first_lock": "1" if vert_first_pending else "0",
        "site_type": res.get("site_type"),
        "tower_subtype": res.get("tower_subtype"),
        "site_confidence": res.get("site_confidence"),
        "site_evidence": res.get("site_evidence"),
        "cell_equipment": res.get("cell_equipment"),
        "cell_equipment_confidence": res.get("cell_equipment_confidence"),
        "gemini_cell_confidence": res.get("gemini_pre_escalation_cell_conf"),
        "cell_equipment_evidence": res.get("cell_equipment_evidence"),
        "cell_gear_kind": res.get("cell_gear_kind"),
        "gemini_cell_equipment": res.get("gemini_cell_equipment"),
        "claude_cell_equipment": res.get("claude_cell_equipment"),
        "cell_models_agree": res.get("cell_models_agree"),
        "dual_model_resolution": res.get("dual_model_resolution") or "",
        "asset_lat": asset_lat,
        "asset_lon": asset_lon,
        "asset_offset_m": (
            round(asset_offset_m, 1) if asset_offset_m is not None else None
        ),
        "asset_coord_source": asset_coord_source or "",
        "asset_box_2d": json.dumps(box) if box else None,
        "asset_view": box_view,
        "classification_stage": classification_stage,
        "nearmap_tier": nearmap_tier,
        "nearmap_date": nearmap_date,
        "nearmap_views": ",".join(nearmap_views) if nearmap_views else None,
        "nearmap_aoi_m": nearmap_aoi_m,
        "zoom_crops": zoom_count or None,
        "primary_model": primary_model,
        "escalation_model": escalation_model,
        "escalation_reason": escalation_reason_str,
        "naip_screen_site_type": res.get("naip_screen_site_type"),
        "naip_screen_site_confidence": res.get("naip_screen_site_confidence"),
        "naip_screen_cell_equipment": res.get("naip_screen_cell_equipment"),
        "second_nearmap": second_nearmap,
        "naip_chip_m": naip_chip_m,
        "image_date": img_date,
        "naip_year": (naip_meta or {}).get("naip_year"),
        "chip_path": str(chip_path) if chip_path else None,
        "supplemental_views": " | ".join(label for label, _img in supplemental_views),
        "error": None,
    }
