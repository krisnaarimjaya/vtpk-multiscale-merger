"""Scale-to-zoom mapping configuration and auto-detection for multi-scale VTPKs."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from typing import Dict, List, Optional


@dataclass(frozen=True)
class ScaleRule:
    """Defines which integer tile zoom levels and style zoom bounds a scale owns."""

    scale: str
    min_zoom: int
    max_zoom: int
    style_minzoom: Optional[float]
    style_maxzoom: Optional[float]
    order: int = 0  # Drawing/layer order from coarsest (0) to finest
    preserve_layer_zooms: bool = False  # True for auto-detected generic VTPKs


# Default best-practice non-overlapping integer zoom pyramid for RBI multi-scale VTPKs
DEFAULT_SCALE_RULES: Dict[str, ScaleRule] = {
    "1000K": ScaleRule("1000K", min_zoom=0, max_zoom=8, style_minzoom=None, style_maxzoom=9.0, order=0),
    "500K": ScaleRule("500K", min_zoom=9, max_zoom=9, style_minzoom=9.0, style_maxzoom=10.0, order=1),
    "250K": ScaleRule("250K", min_zoom=10, max_zoom=11, style_minzoom=10.0, style_maxzoom=12.0, order=2),
    "50K": ScaleRule("50K", min_zoom=12, max_zoom=12, style_minzoom=12.0, style_maxzoom=13.0, order=3),
    "25K": ScaleRule("25K", min_zoom=13, max_zoom=14, style_minzoom=13.0, style_maxzoom=15.0, order=4),
    "5K": ScaleRule("5K", min_zoom=15, max_zoom=16, style_minzoom=15.0, style_maxzoom=None, order=5),
}

_SCALE_REGEX = re.compile(r"\b(?:SKALA\s+)?(\d+K)\b", re.IGNORECASE)
_VERSION_SUFFIX_RE = re.compile(r"[\s_\-]+(?:v\d+|rev\d+|update\d*|\(\d+\))$", re.IGNORECASE)


def detect_aoi_from_filename(path: str) -> str:
    """
    Extract a normalized AOI/region key from a VTPK filename.
    Example: 'PETA GENERALISASI SKALA 25K - SULAWESI SELATAN_v2.vtpk' -> 'SULAWESI SELATAN'
    """
    stem = os.path.splitext(os.path.basename(path))[0].strip()
    if " - " in stem:
        aoi = stem.split(" - ", 1)[1].strip()
    else:
        aoi = _SCALE_REGEX.sub("", stem).strip(" -_")
    aoi = _VERSION_SUFFIX_RE.sub("", aoi).strip(" -_")
    return (aoi or stem).upper()


def detect_scale_from_filename(path: str, rules: Optional[Dict[str, ScaleRule]] = None) -> Optional[ScaleRule]:
    """Detect the ScaleRule from a VTPK filename (e.g. '... SKALA 25K - SULAWESI SELATAN.vtpk')."""
    active_rules = rules or DEFAULT_SCALE_RULES
    name = os.path.basename(path)
    match = _SCALE_REGEX.search(name)
    if not match:
        return None
    scale_key = match.group(1).upper()
    return active_rules.get(scale_key)


def build_auto_scale_rule(min_zoom: int, max_zoom: int) -> ScaleRule:
    """
    Create an automatic ScaleRule from a VTPK's actual LOD/zoom range
    (used when the filename does not match a known scale rule, e.g. international/generic VTPKs).
    """
    return ScaleRule(
        scale=f"AUTO_Z{min_zoom}-Z{max_zoom}",
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        style_minzoom=float(min_zoom) if min_zoom > 0 else None,
        style_maxzoom=None,
        order=1000 + min_zoom * 32 + max_zoom,
        preserve_layer_zooms=True,
    )


def load_scale_rules(json_path: Optional[str] = None) -> Dict[str, ScaleRule]:
    """Load scale rules from a JSON file, or return DEFAULT_SCALE_RULES if None."""
    if not json_path:
        return dict(DEFAULT_SCALE_RULES)
    with open(json_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    rules: Dict[str, ScaleRule] = {}
    for idx, (scale_key, cfg) in enumerate(raw.items()):
        key = scale_key.upper()
        rules[key] = ScaleRule(
            scale=key,
            min_zoom=int(cfg["min_zoom"]),
            max_zoom=int(cfg["max_zoom"]),
            style_minzoom=cfg.get("style_minzoom"),
            style_maxzoom=cfg.get("style_maxzoom"),
            order=int(cfg.get("order", idx)),
        )
    return rules


def discover_vtpk_files(inputs: List[str]) -> List[str]:
    """Expand directories and file paths into a sorted list of .vtpk absolute paths."""
    found: List[str] = []
    seen = set()
    for item in inputs:
        abs_item = os.path.abspath(item)
        if os.path.isdir(abs_item):
            for entry in sorted(os.listdir(abs_item)):
                if entry.lower().endswith(".vtpk"):
                    full = os.path.join(abs_item, entry)
                    if full not in seen:
                        seen.add(full)
                        found.append(full)
        elif os.path.isfile(abs_item) and abs_item.lower().endswith(".vtpk"):
            if abs_item not in seen:
                seen.add(abs_item)
                found.append(abs_item)
    return found
