"""Streaming reader for Esri Vector Tile Packages (.vtpk) using Compact Cache V2 (.bundle)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import struct
from typing import Iterator, List, Optional, Tuple
import zipfile

_BUNDLE_RE = re.compile(r"^p12/tile/L(\d+)/R([0-9a-fA-F]+)C([0-9a-fA-F]+)\.bundle$")
_BUNDLE_HEADER_SIZE = 64
_BUNDLE_INDEX_COUNT = 128 * 128  # 16,384 tiles per bundle
_BUNDLE_INDEX_BYTES = _BUNDLE_INDEX_COUNT * 8  # 131,072 bytes
_MAX_MERCATOR = 20037508.342789244


@dataclass(frozen=True)
class BundleRef:
    """Reference to a single .bundle entry inside a VTPK zip."""

    entry_name: str
    z: int
    base_row: int
    base_col: int
    uncompressed_size: int


def mercator_to_lonlat(x: float, y: float) -> Tuple[float, float]:
    """Convert EPSG:3857 (WKID 102100) meters to WGS84 (lon, lat) degrees."""
    lon = (x / _MAX_MERCATOR) * 180.0
    lat = (180.0 / math.pi) * (2.0 * math.atan(math.exp((y / _MAX_MERCATOR) * math.pi)) - math.pi / 2.0)
    lon = max(-180.0, min(180.0, lon))
    lat = max(-85.05112878, min(85.05112878, lat))
    return lon, lat


def read_vtpk_bounds(vtpk_path: str) -> Optional[Tuple[float, float, float, float]]:
    """Read WGS84 bounding box (min_lon, min_lat, max_lon, max_lat) from p12/root.json."""
    try:
        with zipfile.ZipFile(vtpk_path, "r") as zf:
            if "p12/root.json" not in zf.namelist():
                return None
            root = json.loads(zf.read("p12/root.json"))
    except Exception:
        return None

    ext = root.get("fullExtent") or root.get("initialExtent")
    if not ext:
        return None
    xmin, ymin = float(ext["xmin"]), float(ext["ymin"])
    xmax, ymax = float(ext["xmax"]), float(ext["ymax"])
    wkid = (ext.get("spatialReference") or {}).get("wkid")
    if wkid in (4326, 4269):
        return (xmin, ymin, xmax, ymax)
    min_lon, min_lat = mercator_to_lonlat(xmin, ymin)
    max_lon, max_lat = mercator_to_lonlat(xmax, ymax)
    return (min_lon, min_lat, max_lon, max_lat)


def read_vtpk_lod_range(vtpk_path: str) -> Optional[Tuple[int, int]]:
    """
    Auto-detect the (min_zoom, max_zoom) of a VTPK directly from its archive.
    Prefers actual non-empty .bundle zoom levels in p12/tile/L<zz>/, falling back
    to minLOD/maxLOD in p12/root.json.
    """
    bundle_zooms = set()
    root_min: Optional[int] = None
    root_max: Optional[int] = None
    try:
        with zipfile.ZipFile(vtpk_path, "r") as zf:
            for info in zf.infolist():
                m = _BUNDLE_RE.match(info.filename)
                if m and info.file_size > _BUNDLE_HEADER_SIZE + _BUNDLE_INDEX_BYTES:
                    bundle_zooms.add(int(m.group(1)))
            if "p12/root.json" in zf.namelist():
                root = json.loads(zf.read("p12/root.json"))
                if "minLOD" in root:
                    root_min = int(root["minLOD"])
                if "maxLOD" in root:
                    root_max = int(root["maxLOD"])
                elif "maxzoom" in root:
                    root_max = int(root["maxzoom"])
    except Exception:
        return None

    if bundle_zooms:
        return (min(bundle_zooms), max(bundle_zooms))
    if root_min is not None and root_max is not None:
        return (root_min, root_max)
    return None


def list_target_bundles(vtpk_path: str, min_zoom: int, max_zoom: int) -> List[BundleRef]:
    """List all .bundle entries inside a VTPK whose zoom level falls within [min_zoom, max_zoom]."""
    refs: List[BundleRef] = []
    with zipfile.ZipFile(vtpk_path, "r") as zf:
        for info in zf.infolist():
            m = _BUNDLE_RE.match(info.filename)
            if not m:
                continue
            z = int(m.group(1))
            if z < min_zoom or z > max_zoom:
                continue
            base_row = int(m.group(2), 16)
            base_col = int(m.group(3), 16)
            # Bundles with size <= header + index contain zero tile payload bytes
            if info.file_size <= _BUNDLE_HEADER_SIZE + _BUNDLE_INDEX_BYTES:
                continue
            refs.append(BundleRef(info.filename, z, base_row, base_col, info.file_size))
    refs.sort(key=lambda r: (r.z, r.base_row, r.base_col))
    return refs


def extract_bundle_tiles(bundle_bytes: bytes, z: int, base_row: int, base_col: int) -> List[Tuple[int, int, int, bytes]]:
    """
    Parse an Esri Compact Cache V2 .bundle buffer and return a list of
    (z, x, y, tile_bytes) in standard XYZ coordinates.
    """
    buf_len = len(bundle_bytes)
    min_len = _BUNDLE_HEADER_SIZE + _BUNDLE_INDEX_BYTES
    if buf_len <= min_len:
        return []

    mv = memoryview(bundle_bytes)
    tiles: List[Tuple[int, int, int, bytes]] = []
    index_slice = mv[_BUNDLE_HEADER_SIZE:min_len]

    for idx, (val,) in enumerate(struct.iter_unpack("<Q", index_slice)):
        size = (val >> 40) & 0xFFFFFF
        if size == 0:
            continue
        offset = val & 0xFFFFFFFFFF
        end = offset + size
        if end > buf_len:
            continue
        r = idx >> 7  # idx // 128
        c = idx & 127  # idx % 128
        x = base_col + c
        y = base_row + r
        tiles.append((z, x, y, bundle_bytes[offset:end]))
    return tiles


def iter_vtpk_tiles(vtpk_path: str, min_zoom: int, max_zoom: int) -> Iterator[Tuple[int, int, int, bytes]]:
    """Stream all non-empty tiles (z, x, y, tile_bytes) from a VTPK for [min_zoom, max_zoom]."""
    refs = list_target_bundles(vtpk_path, min_zoom, max_zoom)
    with zipfile.ZipFile(vtpk_path, "r") as zf:
        for ref in refs:
            bundle_bytes = zf.read(ref.entry_name)
            for tile in extract_bundle_tiles(bundle_bytes, ref.z, ref.base_row, ref.base_col):
                yield tile
