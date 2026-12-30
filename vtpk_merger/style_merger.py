"""
Merges MapLibre/Mapbox styles, sprite atlases (1x and 2x), and font glyphs
across multiple multi-scale and multi-region Esri VTPKs.

Supports incremental runs: existing layers, sprites, and fonts in the output
directory are preserved and extended with any new assets from newly added VTPKs.
"""

from __future__ import annotations

from io import BytesIO
import json
import os
from typing import Dict, List, Optional, Tuple
import zipfile

from PIL import Image

from .config import ScaleRule

_STYLE_ENTRY = "p12/resources/styles/root.json"
_FONTS_PREFIX = "p12/resources/fonts/"

# Paint/layout properties that safely support MapLibre data-driven `match` expressions
_DATA_DRIVEN_PAINT = {
    "fill-color",
    "fill-outline-color",
    "fill-opacity",
    "line-color",
    "line-width",
    "line-opacity",
    "line-offset",
    "circle-color",
    "circle-radius",
    "circle-stroke-color",
    "circle-stroke-width",
    "icon-color",
    "icon-opacity",
    "text-color",
    "text-halo-color",
    "text-halo-width",
}
_DATA_DRIVEN_LAYOUT = {
    "icon-image",
    "icon-rotate",
}


def _extract_simple_symbol_filter(flt) -> Optional[int]:
    """Return integer/string symbol value if filter is strictly ['==', '_symbol', val]."""
    if isinstance(flt, list) and len(flt) == 3 and flt[0] == "==" and flt[1] == "_symbol":
        if isinstance(flt[2], (int, str)) and not isinstance(flt[2], bool):
            return flt[2]
    return None


def _is_plain_literal(val) -> bool:
    """True if val is a plain JSON scalar (not a legacy {stops:...} function or expression list)."""
    return isinstance(val, (str, int, float, bool))


def _canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _can_merge_layer_group(group: List[Dict], candidate: Dict) -> bool:
    """Check if `candidate` can be losslessly merged into `group` (preserving exact z-order)."""
    base = group[0]
    if (
        base.get("type") != candidate.get("type")
        or base.get("source") != candidate.get("source")
        or base.get("source-layer") != candidate.get("source-layer")
        or base.get("minzoom") != candidate.get("minzoom")
        or base.get("maxzoom") != candidate.get("maxzoom")
    ):
        return False

    sym = _extract_simple_symbol_filter(candidate.get("filter"))
    if sym is None:
        return False

    # Ensure no duplicate _symbol values inside the same merged group
    for existing in group:
        if _extract_simple_symbol_filter(existing.get("filter")) == sym:
            return False

    # All non-data-driven layout & paint keys must match identically
    base_layout = base.get("layout") or {}
    cand_layout = candidate.get("layout") or {}
    if set(base_layout.keys()) != set(cand_layout.keys()):
        return False
    for k in base_layout:
        if base_layout[k] != cand_layout[k]:
            if k not in _DATA_DRIVEN_LAYOUT or not (_is_plain_literal(base_layout[k]) and _is_plain_literal(cand_layout[k])):
                return False

    base_paint = base.get("paint") or {}
    cand_paint = candidate.get("paint") or {}
    if set(base_paint.keys()) != set(cand_paint.keys()):
        return False
    for k in base_paint:
        if base_paint[k] != cand_paint[k]:
            if k not in _DATA_DRIVEN_PAINT or not (_is_plain_literal(base_paint[k]) and _is_plain_literal(cand_paint[k])):
                return False

    return True


def _build_consolidated_layer(group: List[Dict]) -> Dict:
    """Collapse a compatible consecutive group of _symbol layers into 1 MapLibre `match` layer."""
    if len(group) == 1:
        return group[0]

    base = dict(group[0])
    symbols = [_extract_simple_symbol_filter(l.get("filter")) for l in group]

    base["id"] = f"{group[0]['id']} (+{len(group) - 1} merged)"
    base["filter"] = ["in", ["get", "_symbol"], ["literal", symbols]]

    # Consolidate varying layout properties
    base_layout = dict(group[0].get("layout") or {})
    for k in list(base_layout.keys()):
        vals = [(l.get("layout") or {})[k] for l in group]
        if len(set(_canonical_json(v) for v in vals)) > 1:
            expr = ["match", ["get", "_symbol"]]
            for s, v in zip(symbols, vals):
                expr.append(s)
                expr.append(v)
            expr.append(vals[0])
            base_layout[k] = expr
    base["layout"] = base_layout

    # Consolidate varying paint properties
    base_paint = dict(group[0].get("paint") or {})
    for k in list(base_paint.keys()):
        vals = [(l.get("paint") or {})[k] for l in group]
        if len(set(_canonical_json(v) for v in vals)) > 1:
            expr = ["match", ["get", "_symbol"]]
            for s, v in zip(symbols, vals):
                expr.append(s)
                expr.append(v)
            expr.append(vals[0])
            base_paint[k] = expr
    base["paint"] = base_paint

    return base


def consolidate_style_layers(layers: List[Dict]) -> List[Dict]:
    """
    Losslessly collapse consecutive layers that differ only by `_symbol` filter
    and data-driven paint/layout values into single MapLibre `match` layers.
    """
    result: List[Dict] = []
    cur_group: List[Dict] = []

    for lyr in layers:
        sym = _extract_simple_symbol_filter(lyr.get("filter"))
        if sym is None:
            if cur_group:
                result.append(_build_consolidated_layer(cur_group))
                cur_group = []
            result.append(lyr)
            continue

        if not cur_group:
            cur_group = [lyr]
        elif _can_merge_layer_group(cur_group, lyr):
            cur_group.append(lyr)
        else:
            result.append(_build_consolidated_layer(cur_group))
            cur_group = [lyr]

    if cur_group:
        result.append(_build_consolidated_layer(cur_group))

    return result


def _pack_sprite_atlas(
    icons: Dict[str, Tuple[Image.Image, Dict]],
    max_width: int = 2048,
) -> Tuple[Image.Image, Dict]:
    """Shelf-pack RGBA icon images into a single sprite atlas PNG + JSON metadata."""
    if not icons:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0)), {}

    # Sort tallest-first for compact shelf packing
    items = sorted(icons.items(), key=lambda kv: (-kv[1][0].height, -kv[1][0].width, kv[0]))

    placements: List[Tuple[str, Image.Image, Dict, int, int]] = []
    cur_x = 0
    cur_y = 0
    row_h = 0
    atlas_w = 0

    for key, (img, meta) in items:
        w, h = img.size
        if cur_x > 0 and cur_x + w > max_width:
            cur_x = 0
            cur_y += row_h
            row_h = 0
        placements.append((key, img, meta, cur_x, cur_y))
        cur_x += w
        if cur_x > atlas_w:
            atlas_w = cur_x
        if h > row_h:
            row_h = h

    atlas_h = cur_y + row_h
    atlas = Image.new("RGBA", (max(1, atlas_w), max(1, atlas_h)), (0, 0, 0, 0))
    out_meta: Dict = {}

    for key, img, meta, x, y in placements:
        atlas.paste(img, (x, y))
        entry = dict(meta)
        entry["x"] = x
        entry["y"] = y
        entry["width"] = img.width
        entry["height"] = img.height
        out_meta[key] = entry

    return atlas, out_meta


def _load_existing_sprites(sprites_dir: str, suffix: str) -> Dict[str, Tuple[Image.Image, Dict]]:
    """Load existing stitched sprite atlas (if present) for incremental merging."""
    json_path = os.path.join(sprites_dir, f"sprite{suffix}.json")
    png_path = os.path.join(sprites_dir, f"sprite{suffix}.png")
    icons: Dict[str, Tuple[Image.Image, Dict]] = {}
    if not (os.path.isfile(json_path) and os.path.isfile(png_path)):
        return icons
    with open(json_path, "r", encoding="utf-8") as f:
        meta_map = json.load(f)
    with Image.open(png_path) as sheet:
        rgba = sheet.convert("RGBA")
        for key, m in meta_map.items():
            x, y, w, h = int(m["x"]), int(m["y"]), int(m["width"]), int(m["height"])
            icons[key] = (rgba.crop((x, y, x + w, y + h)), dict(m))
    return icons


def merge_sprites(vtpk_paths: List[str], output_dir: str) -> Dict[str, int]:
    """Merge 1x and 2x sprites from all VTPKs into <output_dir>/sprites/."""
    sprites_dir = os.path.join(output_dir, "sprites")
    os.makedirs(sprites_dir, exist_ok=True)
    counts: Dict[str, int] = {}

    for suffix in ("", "@2x"):
        icons = _load_existing_sprites(sprites_dir, suffix)
        json_entry = f"p12/resources/sprites/sprite{suffix}.json"
        png_entry = f"p12/resources/sprites/sprite{suffix}.png"
        added = 0

        for path in vtpk_paths:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                if json_entry not in names or png_entry not in names:
                    continue
                meta_map = json.loads(zf.read(json_entry))
                missing_keys = [k for k in meta_map.keys() if k not in icons]
                if not missing_keys:
                    continue
                with Image.open(BytesIO(zf.read(png_entry))) as sheet:
                    rgba = sheet.convert("RGBA")
                    for key in missing_keys:
                        m = meta_map[key]
                        x, y, w, h = int(m["x"]), int(m["y"]), int(m["width"]), int(m["height"])
                        if w <= 0 or h <= 0:
                            continue
                        icons[key] = (rgba.crop((x, y, x + w, y + h)), dict(m))
                        added += 1

        if added > 0 or not os.path.isfile(os.path.join(sprites_dir, f"sprite{suffix}.png")):
            atlas, out_meta = _pack_sprite_atlas(icons)
            atlas.save(os.path.join(sprites_dir, f"sprite{suffix}.png"), format="PNG", optimize=True)
            with open(os.path.join(sprites_dir, f"sprite{suffix}.json"), "w", encoding="utf-8") as f:
                json.dump(out_meta, f, ensure_ascii=False, separators=(",", ":"))
        counts[f"sprite{suffix}"] = len(icons)

    return counts


def merge_fonts(vtpk_paths: List[str], output_dir: str) -> int:
    """Extract font glyph .pbf files from all VTPKs into <output_dir>/fonts/ (skipping existing)."""
    fonts_dir = os.path.join(output_dir, "fonts")
    os.makedirs(fonts_dir, exist_ok=True)
    copied = 0
    seen_rel = set()

    for path in vtpk_paths:
        with zipfile.ZipFile(path, "r") as zf:
            for name in zf.namelist():
                if not name.startswith(_FONTS_PREFIX) or name.endswith("/"):
                    continue
                rel = name[len(_FONTS_PREFIX) :]
                if rel in seen_rel:
                    continue
                seen_rel.add(rel)
                dst = os.path.join(fonts_dir, *rel.split("/"))
                if os.path.isfile(dst):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as out_f:
                    out_f.write(zf.read(name))
                copied += 1

    return copied


def merge_styles(
    vtpk_entries: List[Tuple[str, ScaleRule]],
    output_dir: str,
    pmtiles_filename: str,
    overview_pmtiles_filename: Optional[str] = None,
    overview_max_zoom: int = 11,
    pinned_base_zoom: int = 6,
    source_name: str = "esri",
    bounds: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[str, List[Dict]]:
    """
    Merge styles from (vtpk_path, ScaleRule) pairs into <output_dir>/style.json.
    Adjusts each layer's minzoom/maxzoom to clean integer boundaries per ScaleRule.
    Returns (style_json_path, vector_layers_metadata).
    """
    os.makedirs(output_dir, exist_ok=True)
    style_path = os.path.join(output_dir, "style.json")
    esri_style_path = os.path.join(output_dir, "style_esri.json")

    # Sort coarsest -> finest so layer stacking is deterministic
    ordered = sorted(vtpk_entries, key=lambda item: (item[1].order, item[0]))

    merged_layers: List[Dict] = []
    seen_layer_ids = set()
    seen_raw_ids = set()
    vector_layer_zooms: Dict[str, Tuple[int, int]] = {}

    # Load existing unconsolidated layers from style_esri.json first (preferred for incremental runs),
    # falling back to style.json if style_esri.json is not yet present.
    seed_path = esri_style_path if os.path.isfile(esri_style_path) else style_path
    if os.path.isfile(seed_path):
        try:
            with open(seed_path, "r", encoding="utf-8") as f:
                existing_style = json.load(f)
            for rid in (existing_style.get("metadata") or {}).get("raw_layer_ids", []):
                seen_raw_ids.add(rid)
            for lyr in existing_style.get("layers", []):
                lid = lyr.get("id")
                if not lid or lid.startswith(f"base-z{pinned_base_zoom}/"):
                    continue
                if lid not in seen_layer_ids:
                    seen_layer_ids.add(lid)
                    base_lid = lid.split(" (+", 1)[0]
                    seen_raw_ids.add(lid)
                    seen_raw_ids.add(base_lid)
                    merged_layers.append(lyr)
        except Exception:
            pass

    for vtpk_path, rule in ordered:
        with zipfile.ZipFile(vtpk_path, "r") as zf:
            if _STYLE_ENTRY not in zf.namelist():
                continue
            raw_style = json.loads(zf.read(_STYLE_ENTRY))

        for lyr in raw_style.get("layers", []):
            lid = lyr.get("id")
            if not lid or lid in seen_layer_ids or lid in seen_raw_ids:
                continue
            seen_layer_ids.add(lid)
            seen_raw_ids.add(lid)

            new_lyr = dict(lyr)
            if new_lyr.get("source"):
                new_lyr["source"] = source_name

            # Apply clean integer zoom boundaries for scale-pyramid rules;
            # preserve original layer minzoom/maxzoom for auto-detected generic VTPKs.
            if not rule.preserve_layer_zooms:
                if rule.style_minzoom is not None:
                    new_lyr["minzoom"] = rule.style_minzoom
                else:
                    new_lyr.pop("minzoom", None)

                if rule.style_maxzoom is not None:
                    new_lyr["maxzoom"] = rule.style_maxzoom
                else:
                    new_lyr.pop("maxzoom", None)

            merged_layers.append(new_lyr)

            sl = new_lyr.get("source-layer")
            if sl:
                if sl in vector_layer_zooms:
                    cur_min, cur_max = vector_layer_zooms[sl]
                    vector_layer_zooms[sl] = (min(cur_min, rule.min_zoom), max(cur_max, rule.max_zoom))
                else:
                    vector_layer_zooms[sl] = (rule.min_zoom, rule.max_zoom)

    # Write unconsolidated Esri/QGIS-native style (single source 'esri', exact ["==", "_symbol", N] filters)
    # for 100% compatibility with QGIS QgsMapBoxGlStyleConverter and ArcGIS Portal / Pro .vtpk export.
    esri_style_obj: Dict = {
        "version": 8,
        "name": "Merged Multi-Scale VTPK Basemap (Esri / QGIS Native)",
        "metadata": {
            "raw_layer_ids": sorted(seen_raw_ids),
        },
        "sprite": "./sprites/sprite",
        "glyphs": "./fonts/{fontstack}/{range}.pbf",
        "sources": {
            source_name: {
                "type": "vector",
                "bounds": [round(b, 6) for b in bounds] if bounds else [-180, -85.0511, 180, 85.0511],
                "minzoom": 0,
                "maxzoom": 19,
                "scheme": "xyz",
                "url": "../../",
            }
        },
        "layers": merged_layers,
    }
    with open(esri_style_path, "w", encoding="utf-8") as f:
        json.dump(esri_style_obj, f, ensure_ascii=False, indent=2)

    consolidated_layers = consolidate_style_layers(merged_layers)

    sources: Dict[str, Dict] = {
        source_name: {
            "type": "vector",
            "url": f"pmtiles://./{pmtiles_filename}",
        }
    }

    final_layers: List[Dict] = []
    if overview_pmtiles_filename:
        overview_src = f"{source_name}-overview"
        base_src = f"{source_name}-base"
        sources[overview_src] = {
            "type": "vector",
            "url": f"pmtiles://./{overview_pmtiles_filename}",
        }
        sources[base_src] = {
            "type": "vector",
            "url": f"pmtiles://./{overview_pmtiles_filename}",
            "maxzoom": pinned_base_zoom,
        }

        pinned_base_layers: List[Dict] = []
        routed_layers: List[Dict] = []
        for lyr in consolidated_layers:
            out_lyr = dict(lyr)
            lyr_max = out_lyr.get("maxzoom")
            # Route coarse/overview scales (maxzoom <= overview_max_zoom + 1) to lightweight overview PMTiles
            if lyr_max is not None and lyr_max <= overview_max_zoom + 1:
                out_lyr["source"] = overview_src
                # Pin coarsest land fill layers (no minzoom) on `esri-base` (maxzoom=6) for zero-blank zoom-out.
                # Exclude marine/sea/bathymetry fills so coarse Z6 ocean tiles never protrude outside coastal edges at Z10+.
                if out_lyr.get("minzoom") is None and out_lyr.get("type") == "fill":
                    sl_low = (out_lyr.get("source-layer") or "").lower()
                    id_low = (out_lyr.get("id") or "").lower()
                    is_marine = any(
                        kw in sl_low or kw in id_low
                        for kw in ("tubuh air laut", "area kedalaman", "kedalaman", "ocean", "sea", "bathymetry")
                    )
                    if not is_marine:
                        base_lyr = dict(out_lyr)
                        base_lyr["id"] = f"base-z{pinned_base_zoom}/" + out_lyr["id"]
                        base_lyr["source"] = base_src
                        base_lyr.pop("minzoom", None)
                        base_lyr.pop("maxzoom", None)
                        pinned_base_layers.append(base_lyr)
                # Keep finest overview scale (e.g. 250K) fill/line layers open as zoom-in underlay
                if (
                    out_lyr.get("minzoom") is not None
                    and lyr_max == overview_max_zoom + 1
                    and out_lyr.get("type") in ("fill", "line")
                ):
                    meta_obj = dict(out_lyr.get("metadata") or {})
                    meta_obj["vtpk_orig_maxzoom"] = lyr_max
                    out_lyr["metadata"] = meta_obj
                    out_lyr.pop("maxzoom", None)
            routed_layers.append(out_lyr)
        final_layers = pinned_base_layers + routed_layers
    else:
        final_layers = consolidated_layers

    # Final safety deduplication by layer id (guarantees MapLibre never sees duplicate IDs)
    deduped_final: List[Dict] = []
    final_ids = set()
    for lyr in final_layers:
        lid = lyr.get("id")
        if lid and lid not in final_ids:
            final_ids.add(lid)
            deduped_final.append(lyr)

    style_obj: Dict = {
        "version": 8,
        "name": "Merged Multi-Scale VTPK Basemap",
        "metadata": {
            "raw_layer_ids": sorted(seen_raw_ids),
        },
        "sprite": "./sprites/sprite",
        "glyphs": "./fonts/{fontstack}/{range}.pbf",
        "sources": sources,
        "layers": deduped_final,
    }
    if bounds:
        style_obj["center"] = [(bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0]
        style_obj["zoom"] = 7

    with open(style_path, "w", encoding="utf-8") as f:
        json.dump(style_obj, f, ensure_ascii=False, indent=2)

    vector_layers_meta = [
        {"id": sl, "minzoom": mz[0], "maxzoom": mz[1]}
        for sl, mz in sorted(vector_layer_zooms.items())
    ]
    return style_path, vector_layers_meta
