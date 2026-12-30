"""
Pure-Python Esri Vector Tile Package (.vtpk, Compact Cache V2) writer.

Converts a Master MBTiles store + merged MapLibre/Esri style, sprites, and fonts
into a single ArcGIS-Portal / ArcGIS-Pro compatible `.vtpk` archive:
  - esriinfo/item.pkinfo & esriinfo/iteminfo.xml
  - p12/root.json (Web Mercator Auxiliary Sphere, 512px vector LODs 0..19)
  - p12/metadata.json (vector_layers summary)
  - p12/tilemap/root.json (recursive Esri quadtree presence index)
  - p12/tile/L<zz>/R<rrrr>C<cccc>.bundle (Compact Cache V2, 128x128 tiles/bundle)
  - p12/resources/styles/root.json (single-source 'esri' style)
  - p12/resources/sprites/ (1x and @2x atlases)
  - p12/resources/fonts/ (glyph .pbf stacks)
  - p12/resources/info/root.json (resource index)
"""

from __future__ import annotations

import gzip
import json
import math
import os
import sqlite3
import struct
import uuid
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple
from xml.sax.saxutils import escape as xml_escape
import zipfile

_BUNDLE_HEADER_SIZE = 64
_BUNDLE_DIM = 128
_BUNDLE_TILE_COUNT = _BUNDLE_DIM * _BUNDLE_DIM  # 16,384
_BUNDLE_INDEX_SIZE = _BUNDLE_TILE_COUNT * 8  # 131,072
_BUNDLE_USER_HEADER_SIZE = _BUNDLE_INDEX_SIZE + 20  # 131,092
_MAX_MERCATOR = 20037508.342789244

# Standard Esri Web Mercator Auxiliary Sphere 512px vector tile LODs (L0..L19)
_BASE_RES_512 = 78271.516964
_BASE_SCALE_512 = 295828763.7957775


def _lonlat_to_mercator(lon: float, lat: float) -> Tuple[float, float]:
    lon = max(-180.0, min(180.0, lon))
    lat = max(-85.05112878, min(85.05112878, lat))
    x = (lon / 180.0) * _MAX_MERCATOR
    y = math.log(math.tan((90.0 + lat) * math.pi / 360.0)) / math.pi * _MAX_MERCATOR
    return x, y


def _build_lods(max_lod: int = 19) -> List[Dict]:
    top = max(max_lod, 19)
    lods: List[Dict] = []
    for level in range(top + 1):
        div = float(1 << level)
        lods.append(
            {
                "level": level,
                "resolution": _BASE_RES_512 / div,
                "scale": _BASE_SCALE_512 / div,
            }
        )
    return lods


def _ensure_gzip(tile_bytes: bytes) -> bytes:
    if len(tile_bytes) >= 2 and tile_bytes[0] == 0x1F and tile_bytes[1] == 0x8B:
        return tile_bytes
    return gzip.compress(tile_bytes, compresslevel=6)


def _pack_compact_v2_bundle(tiles: List[Tuple[int, int, bytes]]) -> bytes:
    """
    Pack a list of (local_row, local_col, gzipped_tile_bytes) into an Esri
    Compact Cache V2 `.bundle` binary buffer (64-byte header + 128 KB index + payloads).
    """
    index_entries = [0] * _BUNDLE_TILE_COUNT
    payload_parts: List[bytes] = []
    cursor = _BUNDLE_HEADER_SIZE + _BUNDLE_INDEX_SIZE
    max_tile_size = 0

    for local_row, local_col, raw_data in tiles:
        data = _ensure_gzip(raw_data)
        size = len(data)
        if size == 0 or size > 0xFFFFFF:
            continue
        if size > max_tile_size:
            max_tile_size = size
        # 4-byte little-endian tile length precedes tile payload; index offset points to payload start
        payload_parts.append(struct.pack("<I", size))
        payload_parts.append(data)
        offset = cursor + 4
        idx = (local_row << 7) | local_col
        index_entries[idx] = ((size & 0xFFFFFF) << 40) | (offset & 0xFFFFFFFFFF)
        cursor = offset + size

    total_size = cursor
    header = struct.pack(
        "<IIIIQQQIIIIII",
        3,  # version
        0,  # recordCount (ArcGIS Pro 3.x convention)
        max(_BUNDLE_USER_HEADER_SIZE, max_tile_size),  # maxRecordSize
        5,  # offsetByteCount (40-bit)
        0,  # slackSpace (uint64)
        total_size,  # fileSize (uint64)
        40,  # userHeaderOffset (uint64)
        _BUNDLE_USER_HEADER_SIZE,  # userHeaderSize (uint32)
        3,  # legacyVersion (uint32)
        0,  # legacyRecordCount (uint32)
        _BUNDLE_TILE_COUNT,  # tileCount = 16384 (uint32)
        5,  # legacyOffsetByteCount (uint32)
        _BUNDLE_INDEX_SIZE,  # indexSize = 131072 (uint32)
    )
    index_bytes = struct.pack(f"<{_BUNDLE_TILE_COUNT}Q", *index_entries)
    return b"".join([header, index_bytes, *payload_parts])


def _build_tilemap_index(tiles_by_zoom: Dict[int, Set[Tuple[int, int]]], max_zoom: int) -> Dict:
    """
    Build Esri `p12/tilemap/root.json` quadtree presence index (`{"index": ...}`).
    Capped at depth 10 so root.json stays compact (< 50 KB) even for Z16 datasets.
    """
    if not tiles_by_zoom:
        return {"index": [0, 0, 0, 0]}

    cap_z = min(max_zoom, 10)
    has_desc: Dict[int, Set[Tuple[int, int]]] = {z: set() for z in range(cap_z + 1)}

    for z in range(cap_z, 0, -1):
        cur = tiles_by_zoom.get(z, set()) | has_desc[z]
        parent_set = has_desc[z - 1]
        for x, y in cur:
            parent_set.add((x >> 1, y >> 1))

    def _node(z: int, x: int, y: int):
        exists_here = (x, y) in tiles_by_zoom.get(z, ())
        has_children = (x, y) in has_desc.get(z, ())
        if not exists_here and not has_children:
            return 0
        if z >= cap_z or not has_children:
            return 1
        cx, cy = x << 1, y << 1
        children = [
            _node(z + 1, cx, cy),
            _node(z + 1, cx + 1, cy),
            _node(z + 1, cx, cy + 1),
            _node(z + 1, cx + 1, cy + 1),
        ]
        if children == [0, 0, 0, 0]:
            return 1 if exists_here else 0
        return children

    root_val = _node(0, 0, 0)
    if not isinstance(root_val, list):
        root_val = [root_val, 0, 0, 0] if root_val else [0, 0, 0, 0]
    return {"index": root_val}


def _build_esri_style(
    style_path: Optional[str],
    bounds: Tuple[float, float, float, float],
    min_zoom: int,
    max_zoom: int,
) -> Tuple[Dict, List[Dict]]:
    """
    Convert a merged web `style.json` into a clean Esri single-source VTPK style
    (`p12/resources/styles/root.json`) and extract `vector_layers` metadata.
    """
    raw_layers: List[Dict] = []
    if style_path and os.path.isfile(style_path):
        with open(style_path, "r", encoding="utf-8") as f:
            web_style = json.load(f)
        raw_layers = web_style.get("layers", [])

    esri_layers: List[Dict] = []
    seen_ids: Set[str] = set()
    vl_zooms: Dict[str, Tuple[float, float]] = {}

    for lyr in raw_layers:
        lid = lyr.get("id")
        if not lid or lid in seen_ids:
            continue
        # Skip MapLibre-specific pinned Z6 anti-blank duplicate layers
        if lid.startswith("base-z"):
            continue
        seen_ids.add(lid)

        out = dict(lyr)
        if out.get("source"):
            out["source"] = "esri"

        # Restore original maxzoom if it was stripped for MapLibre overview underlay
        meta_obj = dict(out.get("metadata") or {})
        if "vtpk_orig_maxzoom" in meta_obj:
            out["maxzoom"] = meta_obj.pop("vtpk_orig_maxzoom")
            if meta_obj:
                out["metadata"] = meta_obj
            else:
                out.pop("metadata", None)

        esri_layers.append(out)

        sl = out.get("source-layer")
        if sl:
            lmin = float(out.get("minzoom", min_zoom))
            lmax = float(out.get("maxzoom", max_zoom))
            if sl in vl_zooms:
                vl_zooms[sl] = (min(vl_zooms[sl][0], lmin), max(vl_zooms[sl][1], lmax))
            else:
                vl_zooms[sl] = (lmin, lmax)

    esri_style = {
        "version": 8,
        "sprite": "../sprites/sprite",
        "glyphs": "../fonts/{fontstack}/{range}.pbf",
        "sources": {
            "esri": {
                "type": "vector",
                "bounds": [
                    round(bounds[0], 6),
                    round(bounds[1], 6),
                    round(bounds[2], 6),
                    round(bounds[3], 6),
                ],
                "minzoom": min_zoom,
                "maxzoom": max(max_zoom, 19),
                "scheme": "xyz",
                "url": "../../",
            }
        },
        "layers": esri_layers,
    }

    vector_layers = [
        {"id": sl, "minzoom": mz[0], "maxzoom": mz[1], "fields": {}}
        for sl, mz in sorted(vl_zooms.items())
    ]
    return esri_style, vector_layers


def _build_item_pkinfo(item_guid: str, title: str) -> str:
    safe_title = xml_escape(title)
    return (
        '<?xml version="1.0" encoding="utf-8" ?>\r\n'
        '<?xml-stylesheet type="text/xsl" href="http://www.arcgisonline.com/home/pkinfostylesheet.xsl"?>\r\n'
        "<pkinfo Culture='en-US'>\r\n"
        f"<ID>{item_guid}</ID>\r\n"
        f"<name>{safe_title}</name>\r\n"
        "<version>11.2</version>\r\n"
        "<size>-1</size>\r\n"
        "<created></created>\r\n"
        "<type>Vector Tile Package</type>\r\n"
        "<servable>false</servable>\r\n"
        "<packagelocation></packagelocation>\r\n"
        "<pkinfolocation></pkinfolocation>\r\n"
        "<documenttypes>\r\n"
        "<documenttype>Lyr</documenttype>\r\n"
        "</documenttypes>\r\n"
        "</pkinfo>\r\n"
    )


def _build_iteminfo_xml(
    item_guid: str,
    title: str,
    bounds: Tuple[float, float, float, float],
    min_scale: float,
    max_scale: float,
) -> str:
    safe_title = xml_escape(title)
    return (
        '<?xml version="1.0" encoding="utf-8" ?>\r\n'
        "<ESRI_ItemInformation Culture='en-US'>\r\n"
        f"<name>{safe_title}</name>\r\n"
        f"<guid>{item_guid}</guid>\r\n"
        "<version>1.0</version>\r\n"
        "<created></created>\r\n"
        "<modified></modified>\r\n"
        "<catalogpath></catalogpath>\r\n"
        f"<snippet>{safe_title}</snippet>\r\n"
        "<description>Merged multi-scale/multi-region Vector Tile Package generated by VTPK Multi-Scale Merger.</description>\r\n"
        f"<summary>{safe_title}</summary>\r\n"
        f"<title>{safe_title}</title>\r\n"
        f"<tags>{safe_title},vector tiles,vtpk</tags>\r\n"
        "<type>Vector Tile Package</type>\r\n"
        "<typekeywords>\r\n"
        "<typekeyword>Data</typekeyword>\r\n"
        "<typekeyword>Vector Tile Package</typekeyword>\r\n"
        "<typekeyword>vtpk</typekeyword>\r\n"
        "</typekeywords>\r\n"
        "<documentation></documentation>\r\n"
        "<url></url>\r\n"
        "<extent>\r\n"
        f"<xmin>{bounds[0]}</xmin>\r\n"
        f"<ymin>{bounds[1]}</ymin>\r\n"
        f"<xmax>{bounds[2]}</xmax>\r\n"
        f"<ymax>{bounds[3]}</ymax>\r\n"
        "</extent>\r\n"
        "<spatialreference>WGS_1984_Web_Mercator_Auxiliary_Sphere</spatialreference>\r\n"
        f"<minScale>{min_scale}</minScale>\r\n"
        f"<maxScale>{max_scale}</maxScale>\r\n"
        "<datalastModifiedTime></datalastModifiedTime>\r\n"
        "<accessinformation></accessinformation>\r\n"
        "<licenseinfo></licenseinfo>\r\n"
        "</ESRI_ItemInformation>\r\n"
    )


def export_mbtiles_to_vtpk(
    mbtiles_path: str,
    vtpk_path: str,
    style_path: Optional[str] = None,
    sprites_dir: Optional[str] = None,
    fonts_dir: Optional[str] = None,
    title: Optional[str] = None,
    max_zoom_limit: Optional[int] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    progress_pct_cb: Optional[Callable[[float], None]] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
) -> Dict:
    """
    Export Master MBTiles + merged style/sprites/fonts to an Esri `.vtpk`
    (Compact Cache V2) archive compatible with ArcGIS Portal & ArcGIS Pro.
    """
    if not os.path.isfile(mbtiles_path):
        raise FileNotFoundError(f"Master MBTiles tidak ditemukan: {mbtiles_path}")

    out_dir = os.path.dirname(os.path.abspath(vtpk_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    # Auto-locate style/sprites/fonts alongside style_path or vtpk_path.
    # Prefer unconsolidated `style_esri.json` (100% native Esri filters) over consolidated `style.json`.
    assets_base = os.path.dirname(os.path.abspath(style_path)) if style_path else out_dir
    esri_cand = os.path.join(assets_base, "style_esri.json")
    if os.path.isfile(esri_cand):
        style_path = esri_cand
    elif style_path is None:
        cand = os.path.join(assets_base, "style.json")
        if os.path.isfile(cand):
            style_path = cand
    if sprites_dir is None:
        cand = os.path.join(assets_base, "sprites")
        if os.path.isdir(cand):
            sprites_dir = cand
    if fonts_dir is None:
        cand = os.path.join(assets_base, "fonts")
        if os.path.isdir(cand):
            fonts_dir = cand

    pkg_title = title or os.path.splitext(os.path.basename(vtpk_path))[0]
    item_guid = str(uuid.uuid4()).upper()

    conn = sqlite3.connect(mbtiles_path)
    try:
        meta = dict(conn.execute("SELECT name, value FROM metadata").fetchall())
        bounds = (-180.0, -85.05112878, 180.0, 85.05112878)
        if "bounds" in meta:
            try:
                parts = [float(p) for p in meta["bounds"].split(",")]
                if len(parts) == 4:
                    bounds = (parts[0], parts[1], parts[2], parts[3])
            except ValueError:
                pass

        if max_zoom_limit is not None:
            zoom_rows = conn.execute(
                "SELECT DISTINCT zoom_level FROM tiles WHERE zoom_level <= ? ORDER BY zoom_level",
                (max_zoom_limit,),
            ).fetchall()
            expected_tiles = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tiles WHERE zoom_level <= ?",
                    (max_zoom_limit,),
                ).fetchone()[0]
            )
        else:
            zoom_rows = conn.execute(
                "SELECT DISTINCT zoom_level FROM tiles ORDER BY zoom_level"
            ).fetchall()
            expected_tiles = int(conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0])

        zooms = [int(r[0]) for r in zoom_rows]
        if not zooms:
            raise ValueError("Master MBTiles kosong, tidak ada tile untuk diekspor ke VTPK.")

        min_zoom = min(zooms)
        max_zoom = max(zooms)

        tmp_path = vtpk_path + ".tmp"
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

        total_tiles = 0
        total_bundles = 0
        # Only track tile coordinates up to Z10 for compact tilemap/root.json (saves RAM at Z11-Z16)
        tiles_by_zoom: Dict[int, Set[Tuple[int, int]]] = {}
        resource_info_list: List[str] = []

        # Esri VTPK uses ZIP_STORED (uncompressed container; MVT tiles inside bundles are already gzipped)
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            # 1. Stream 1 bundle at a time (SQL-ordered by bundle grid) so RAM stays < 30 MB even at Z16
            for z in zooms:
                if cancel_cb and cancel_cb():
                    break
                max_row_idx = (1 << z) - 1
                track_tilemap = z <= 10
                z_tm_set: Optional[Set[Tuple[int, int]]] = set() if track_tilemap else None

                cur = conn.execute(
                    "SELECT tile_column, tile_row, tile_data, "
                    "((? - tile_row) / 128) AS brow, (tile_column / 128) AS bcol "
                    "FROM tiles WHERE zoom_level = ? "
                    "ORDER BY brow, bcol",
                    (max_row_idx, z),
                )

                cur_key: Optional[Tuple[int, int]] = None
                cur_bundle_tiles: List[Tuple[int, int, bytes]] = []
                z_tile_count = 0
                z_bundles = 0

                def _flush_bundle(bkey: Tuple[int, int], btiles: List[Tuple[int, int, bytes]]) -> None:
                    nonlocal z_bundles
                    base_row = bkey[0] * _BUNDLE_DIM
                    base_col = bkey[1] * _BUNDLE_DIM
                    bundle_bytes = _pack_compact_v2_bundle(btiles)
                    entry_name = f"p12/tile/L{z:02d}/R{base_row:04x}C{base_col:04x}.bundle"
                    zf.writestr(entry_name, bundle_bytes)
                    z_bundles += 1

                for x, tms_y, data, brow, bcol in cur:
                    if cancel_cb and cancel_cb():
                        break
                    y = max_row_idx - tms_y
                    if z_tm_set is not None:
                        z_tm_set.add((x, y))
                    key = (brow, bcol)
                    if cur_key is not None and key != cur_key:
                        _flush_bundle(cur_key, cur_bundle_tiles)
                        cur_bundle_tiles.clear()
                        if progress_pct_cb and expected_tiles > 0:
                            progress_pct_cb(min(95.0, ((total_tiles + z_tile_count) / expected_tiles) * 95.0))
                    cur_key = key
                    cur_bundle_tiles.append((y - brow * _BUNDLE_DIM, x - bcol * _BUNDLE_DIM, data))
                    z_tile_count += 1

                if cur_key is not None and cur_bundle_tiles and not (cancel_cb and cancel_cb()):
                    _flush_bundle(cur_key, cur_bundle_tiles)
                    cur_bundle_tiles.clear()

                if z_tm_set is not None:
                    tiles_by_zoom[z] = z_tm_set
                total_tiles += z_tile_count
                total_bundles += z_bundles
                if progress_pct_cb and expected_tiles > 0:
                    progress_pct_cb(min(95.0, (total_tiles / expected_tiles) * 95.0))
                if progress_cb:
                    progress_cb(
                        f"    ... VTPK L{z:02d}: {z_tile_count:,} tiles -> {z_bundles} bundle(s)"
                    )

            if cancel_cb and cancel_cb():
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                return {"cancelled": True}

            # 2. Build & write Esri tilemap/root.json
            tilemap_obj = _build_tilemap_index(tiles_by_zoom, max_zoom)
            zf.writestr(
                "p12/tilemap/root.json",
                json.dumps(tilemap_obj, separators=(",", ":")).encode("utf-8"),
            )

            # 3. Build & write Esri single-source style + p12/metadata.json
            esri_style, vector_layers = _build_esri_style(style_path, bounds, min_zoom, max_zoom)
            zf.writestr(
                "p12/resources/styles/root.json",
                json.dumps(esri_style, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )
            zf.writestr(
                "p12/metadata.json",
                json.dumps({"vector_layers": vector_layers}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )

            # 4. Copy merged sprites (1x & @2x)
            if sprites_dir and os.path.isdir(sprites_dir):
                for fn in sorted(os.listdir(sprites_dir)):
                    if fn.lower() in ("sprite.json", "sprite.png", "sprite@2x.json", "sprite@2x.png"):
                        full = os.path.join(sprites_dir, fn)
                        if os.path.isfile(full):
                            zf.write(full, f"p12/resources/sprites/{fn}")
                            resource_info_list.append(f"../sprites/{fn}")

            # 5. Copy merged font glyph .pbf files
            if fonts_dir and os.path.isdir(fonts_dir):
                for root_d, dirs, files in os.walk(fonts_dir):
                    dirs.sort()
                    for fn in sorted(files):
                        if not fn.lower().endswith(".pbf"):
                            continue
                        full = os.path.join(root_d, fn)
                        rel = os.path.relpath(full, fonts_dir).replace("\\", "/")
                        zf.write(full, f"p12/resources/fonts/{rel}")
                        resource_info_list.append(f"../fonts/{rel}")

            # 6. Write p12/resources/info/root.json
            zf.writestr(
                "p12/resources/info/root.json",
                json.dumps({"resourceInfo": resource_info_list}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )

            # 7. Write p12/root.json
            lods = _build_lods(max_zoom)
            xmin_m, ymin_m = _lonlat_to_mercator(bounds[0], bounds[1])
            xmax_m, ymax_m = _lonlat_to_mercator(bounds[2], bounds[3])
            extent_3857 = {
                "xmin": xmin_m,
                "ymin": ymin_m,
                "xmax": xmax_m,
                "ymax": ymax_m,
                "spatialReference": {"wkid": 102100, "latestWkid": 3857},
            }
            p12_root = {
                "currentVersion": 11.2,
                "name": pkg_title,
                "capabilities": "TilesOnly",
                "type": "indexedVector",
                "tileMap": "tilemap",
                "defaultStyles": "resources/styles",
                "tiles": ["tile/{z}/{y}/{x}.pbf"],
                "exportTilesAllowed": False,
                "initialExtent": extent_3857,
                "fullExtent": extent_3857,
                "minScale": lods[0]["scale"],
                "maxScale": lods[-1]["scale"],
                "tileInfo": {
                    "rows": 512,
                    "cols": 512,
                    "dpi": 96,
                    "format": "pbf",
                    "origin": {"x": -_MAX_MERCATOR, "y": _MAX_MERCATOR},
                    "spatialReference": {"wkid": 102100, "latestWkid": 3857},
                    "lods": lods,
                },
                "maxzoom": len(lods) - 1,
                "minLOD": min_zoom,
                "maxLOD": max_zoom,
                "resourceInfo": {
                    "styleVersion": 8,
                    "tileCompression": "gzip",
                    "cacheInfo": {
                        "storageInfo": {
                            "packetSize": _BUNDLE_DIM,
                            "storageFormat": "compactV2",
                        }
                    },
                },
            }
            zf.writestr(
                "p12/root.json",
                json.dumps(p12_root, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )

            # 8. Write esriinfo/item.pkinfo & esriinfo/iteminfo.xml
            zf.writestr("esriinfo/item.pkinfo", _build_item_pkinfo(item_guid, pkg_title).encode("utf-8"))
            zf.writestr(
                "esriinfo/iteminfo.xml",
                _build_iteminfo_xml(item_guid, pkg_title, bounds, lods[0]["scale"], lods[-1]["scale"]).encode("utf-8"),
            )

        if os.path.exists(vtpk_path):
            os.remove(vtpk_path)
        os.replace(tmp_path, vtpk_path)
    finally:
        conn.close()

    return {
        "vtpk_path": os.path.abspath(vtpk_path),
        "vtpk_bytes": os.path.getsize(vtpk_path),
        "total_tiles": total_tiles,
        "total_bundles": total_bundles,
        "min_zoom": min_zoom,
        "max_zoom": max_zoom,
    }
