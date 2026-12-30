"""
Pure-Python PMTiles v3 writer (spec v3.0).

Exports a MasterMBTilesStore (SQLite) into a single cloud-optimized .pmtiles archive:
- Hilbert curve TileID ordering (clustered = 1)
- Content-addressed tile deduplication (blake2b-128) + run-length encoding
- Automatic root + leaf directory splitting (root directory guaranteed <= 16,257 bytes)
- Streaming disk-backed tile data write to keep RAM usage low on multi-GB datasets
"""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import tempfile
from typing import Callable, Dict, List, Optional, Tuple

_PMTILES_MAGIC = b"PMTiles"
_PMTILES_VERSION = 3
_HEADER_SIZE = 127
_MAX_ROOT_DIR_BYTES = 16384 - _HEADER_SIZE  # 16,257 bytes

# PMTiles v3 enum constants
_COMPRESSION_GZIP = 2
_TILE_TYPE_MVT = 1


@dataclass
class DirEntry:
    tile_id: int
    offset: int
    length: int
    run_length: int


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while val > 0x7F:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def _rotate(n: int, x: int, y: int, rx: int, ry: int) -> Tuple[int, int]:
    if ry == 0:
        if rx == 1:
            x = n - 1 - x
            y = n - 1 - y
        return y, x
    return x, y


def zxy_to_tileid(z: int, x: int, y: int) -> int:
    """Convert XYZ tile coordinates to PMTiles v3 Hilbert curve TileID."""
    if z == 0:
        return 0
    acc = ((1 << (2 * z)) - 1) // 3
    n = 1 << z
    d = 0
    s = n >> 1
    tx, ty = x, y
    while s > 0:
        rx = 1 if (tx & s) > 0 else 0
        ry = 1 if (ty & s) > 0 else 0
        d += s * s * ((3 * rx) ^ ry)
        tx, ty = _rotate(s, tx, ty, rx, ry)
        s >>= 1
    return acc + d


def _serialize_directory(entries: List[DirEntry]) -> bytes:
    """Serialize a PMTiles v3 directory and gzip-compress it."""
    buf = bytearray()
    buf.extend(_encode_varint(len(entries)))

    last_id = 0
    for e in entries:
        buf.extend(_encode_varint(e.tile_id - last_id))
        last_id = e.tile_id

    for e in entries:
        buf.extend(_encode_varint(e.run_length))

    for e in entries:
        buf.extend(_encode_varint(e.length))

    for i, e in enumerate(entries):
        if i > 0 and e.offset == entries[i - 1].offset + entries[i - 1].length:
            buf.extend(b"\x00")
        else:
            buf.extend(_encode_varint(e.offset + 1))

    return gzip.compress(bytes(buf), compresslevel=6)


def _build_directories(entries: List[DirEntry]) -> Tuple[bytes, bytes]:
    """
    Build compressed (root_dir_bytes, leaf_dirs_bytes) ensuring root_dir_bytes <= 16,257 bytes.
    """
    if not entries:
        return _serialize_directory([]), b""

    root_bytes = _serialize_directory(entries)
    if len(root_bytes) <= _MAX_ROOT_DIR_BYTES:
        return root_bytes, b""

    leaf_size = 4096
    while True:
        root_entries: List[DirEntry] = []
        leaf_buf = bytearray()
        for i in range(0, len(entries), leaf_size):
            chunk = entries[i : i + leaf_size]
            leaf_bytes = _serialize_directory(chunk)
            root_entries.append(
                DirEntry(
                    tile_id=chunk[0].tile_id,
                    offset=len(leaf_buf),
                    length=len(leaf_bytes),
                    run_length=0,
                )
            )
            leaf_buf.extend(leaf_bytes)
        root_bytes = _serialize_directory(root_entries)
        if len(root_bytes) <= _MAX_ROOT_DIR_BYTES:
            return root_bytes, bytes(leaf_buf)
        leaf_size = int(leaf_size * 1.25) + 1


def _pack_header(
    root_dir_offset: int,
    root_dir_bytes: int,
    json_metadata_offset: int,
    json_metadata_bytes: int,
    leaf_dirs_offset: int,
    leaf_dirs_bytes: int,
    tile_data_offset: int,
    tile_data_bytes: int,
    addressed_tiles_count: int,
    tile_entries_count: int,
    tile_contents_count: int,
    min_zoom: int,
    max_zoom: int,
    bounds: Tuple[float, float, float, float],
    center: Tuple[float, float, int],
) -> bytes:
    """Pack the exact 127-byte PMTiles v3 binary header."""
    min_lon, min_lat, max_lon, max_lat = bounds
    c_lon, c_lat, c_zoom = center

    header = struct.pack(
        "<7sB11Q6B4iB2i",
        _PMTILES_MAGIC,
        _PMTILES_VERSION,
        root_dir_offset,
        root_dir_bytes,
        json_metadata_offset,
        json_metadata_bytes,
        leaf_dirs_offset,
        leaf_dirs_bytes,
        tile_data_offset,
        tile_data_bytes,
        addressed_tiles_count,
        tile_entries_count,
        tile_contents_count,
        1,  # clustered = true
        _COMPRESSION_GZIP,  # internal_compression
        _COMPRESSION_GZIP,  # tile_compression
        _TILE_TYPE_MVT,  # tile_type
        min_zoom,
        max_zoom,
        int(round(min_lon * 1e7)),
        int(round(min_lat * 1e7)),
        int(round(max_lon * 1e7)),
        int(round(max_lat * 1e7)),
        c_zoom,
        int(round(c_lon * 1e7)),
        int(round(c_lat * 1e7)),
    )
    if len(header) != _HEADER_SIZE:
        raise ValueError(f"Invalid PMTiles header length: {len(header)}")
    return header


def export_mbtiles_to_pmtiles(
    mbtiles_path: str,
    pmtiles_path: str,
    vector_layers: Optional[List[Dict]] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    max_zoom_limit: Optional[int] = None,
) -> Dict[str, int]:
    """
    Convert an MBTiles SQLite database into a single PMTiles v3 file.
    Returns summary statistics dict.
    """
    conn = sqlite3.connect(mbtiles_path)
    meta = dict(conn.execute("SELECT name, value FROM metadata;").fetchall())

    # Parse bounds & center
    bounds = (-180.0, -85.05112878, 180.0, 85.05112878)
    if "bounds" in meta:
        try:
            parts = [float(v) for v in meta["bounds"].split(",")]
            if len(parts) == 4:
                bounds = (parts[0], parts[1], parts[2], parts[3])
        except ValueError:
            pass

    center_lon = (bounds[0] + bounds[2]) / 2.0
    center_lat = (bounds[1] + bounds[3]) / 2.0
    center_zoom = 8
    if "center" in meta:
        try:
            parts = meta["center"].split(",")
            if len(parts) >= 3:
                center_lon, center_lat, center_zoom = float(parts[0]), float(parts[1]), int(float(parts[2]))
        except ValueError:
            pass

    if progress_cb:
        progress_cb("Indexing tiles by Hilbert TileID...")

    # Pass 1: Collect and sort (tile_id, z, x, tms_y)
    coords: List[Tuple[int, int, int, int]] = []
    min_zoom = 255
    max_zoom = 0
    if max_zoom_limit is not None:
        query_rows = conn.execute(
            "SELECT zoom_level, tile_column, tile_row FROM tiles WHERE zoom_level <= ?;",
            (max_zoom_limit,),
        )
    else:
        query_rows = conn.execute("SELECT zoom_level, tile_column, tile_row FROM tiles;")

    for z, x, tms_y in query_rows:
        y_xyz = (1 << z) - 1 - tms_y
        tid = zxy_to_tileid(z, x, y_xyz)
        coords.append((tid, z, x, tms_y))
        if z < min_zoom:
            min_zoom = z
        if z > max_zoom:
            max_zoom = z

    if not coords:
        conn.close()
        raise ValueError(f"MBTiles database has no tiles: {mbtiles_path}")

    coords.sort(key=lambda t: t[0])
    total_tiles = len(coords)
    if progress_cb:
        progress_cb(f"Writing {total_tiles:,} Hilbert-sorted tiles with deduplication...")

    # Pass 2: Stream tile payloads to a temporary file with content deduplication & RLE
    out_dir = os.path.dirname(os.path.abspath(pmtiles_path)) or "."
    os.makedirs(out_dir, exist_ok=True)
    tmp_fd, tmp_data_path = tempfile.mkstemp(prefix="pmtiles_data_", suffix=".tmp", dir=out_dir)

    entries: List[DirEntry] = []
    hash_to_loc: Dict[bytes, Tuple[int, int]] = {}
    tile_data_offset_cursor = 0
    unique_contents = 0

    try:
        with os.fdopen(tmp_fd, "wb") as tmp_f:
            cur = conn.cursor()
            for idx, (tid, z, x, tms_y) in enumerate(coords):
                row = cur.execute(
                    "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                    (z, x, tms_y),
                ).fetchone()
                if row is None:
                    continue
                data = bytes(row[0])
                # Ensure gzip compression (PMTiles header declares tile_compression = GZIP)
                if data[:2] != b"\x1f\x8b":
                    data = gzip.compress(data, compresslevel=6)

                digest = hashlib.blake2b(data, digest_size=16).digest()
                loc = hash_to_loc.get(digest)
                if loc is None:
                    offset = tile_data_offset_cursor
                    length = len(data)
                    tmp_f.write(data)
                    tile_data_offset_cursor += length
                    hash_to_loc[digest] = (offset, length)
                    unique_contents += 1
                else:
                    offset, length = loc

                # Run-length encode consecutive TileIDs pointing to identical tile content
                if (
                    entries
                    and entries[-1].offset == offset
                    and entries[-1].length == length
                    and entries[-1].tile_id + entries[-1].run_length == tid
                ):
                    entries[-1].run_length += 1
                else:
                    entries.append(DirEntry(tile_id=tid, offset=offset, length=length, run_length=1))

                if progress_cb and (idx + 1) % 50000 == 0:
                    progress_cb(f"  packed {idx + 1:,}/{total_tiles:,} tiles ({unique_contents:,} unique)...")

        conn.close()

        if progress_cb:
            progress_cb("Building PMTiles v3 directories and assembling final archive...")

        # Metadata JSON
        json_meta: Dict = {
            "name": meta.get("name", "Merged VTPK"),
            "description": meta.get("description", ""),
            "format": "pbf",
            "minzoom": str(min_zoom),
            "maxzoom": str(max_zoom),
            "bounds": f"{bounds[0]:.6f},{bounds[1]:.6f},{bounds[2]:.6f},{bounds[3]:.6f}",
        }
        if vector_layers:
            json_meta["vector_layers"] = vector_layers
        metadata_bytes = gzip.compress(json.dumps(json_meta, separators=(",", ":")).encode("utf-8"), compresslevel=6)

        root_dir_bytes, leaf_dirs_bytes = _build_directories(entries)

        root_dir_offset = _HEADER_SIZE
        json_metadata_offset = root_dir_offset + len(root_dir_bytes)
        leaf_dirs_offset = json_metadata_offset + len(metadata_bytes)
        tile_data_offset = leaf_dirs_offset + len(leaf_dirs_bytes)

        header = _pack_header(
            root_dir_offset=root_dir_offset,
            root_dir_bytes=len(root_dir_bytes),
            json_metadata_offset=json_metadata_offset,
            json_metadata_bytes=len(metadata_bytes),
            leaf_dirs_offset=leaf_dirs_offset,
            leaf_dirs_bytes=len(leaf_dirs_bytes),
            tile_data_offset=tile_data_offset,
            tile_data_bytes=tile_data_offset_cursor,
            addressed_tiles_count=total_tiles,
            tile_entries_count=len(entries),
            tile_contents_count=unique_contents,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            bounds=bounds,
            center=(center_lon, center_lat, max(min_zoom, min(max_zoom, center_zoom))),
        )

        # Write final .pmtiles atomically via temp file
        tmp_final_path = pmtiles_path + ".writing"
        with open(tmp_final_path, "wb") as out_f:
            out_f.write(header)
            out_f.write(root_dir_bytes)
            out_f.write(metadata_bytes)
            out_f.write(leaf_dirs_bytes)
            with open(tmp_data_path, "rb") as src_f:
                shutil.copyfileobj(src_f, out_f, length=4 * 1024 * 1024)

        os.replace(tmp_final_path, pmtiles_path)
    finally:
        if os.path.exists(tmp_data_path):
            try:
                os.remove(tmp_data_path)
            except OSError:
                pass

    return {
        "addressed_tiles": total_tiles,
        "directory_entries": len(entries),
        "unique_tile_contents": unique_contents,
        "min_zoom": min_zoom,
        "max_zoom": max_zoom,
        "pmtiles_bytes": os.path.getsize(pmtiles_path),
    }
