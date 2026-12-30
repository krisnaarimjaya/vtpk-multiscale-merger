"""
Pure-Python Mapbox Vector Tile (MVT v2) Protobuf merger.

Merges two gzip-compressed (or raw) MVT tiles at the same (z, x, y) coordinate
(e.g. provincial border tiles) without overwriting features:
- Non-overlapping source-layers are copied verbatim as raw bytes.
- Overlapping source-layers merge their keys/values tables and remap Feature tags
  while copying geometry and Value bytes untouched.
"""

from __future__ import annotations

from typing import Dict, List, Tuple
import zlib

_GZIP_MAGIC = b"\x1f\x8b"


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Decode an unsigned base-128 varint starting at pos."""
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _encode_varint(val: int) -> bytes:
    """Encode a non-negative integer as an unsigned base-128 varint."""
    out = bytearray()
    while val > 0x7F:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def _skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    """Advance pos past a protobuf field of the given wire_type."""
    if wire_type == 0:  # varint
        _, pos = _read_varint(buf, pos)
        return pos
    if wire_type == 1:  # 64-bit
        return pos + 8
    if wire_type == 2:  # length-delimited
        length, pos = _read_varint(buf, pos)
        return pos + length
    if wire_type == 5:  # 32-bit
        return pos + 4
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def _extract_layer_name(layer_bytes: bytes) -> str:
    """Fast scan of a Layer message to extract field 1 (name)."""
    pos = 0
    n = len(layer_bytes)
    while pos < n:
        tag, pos = _read_varint(layer_bytes, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 1 and wire_type == 2:
            length, pos = _read_varint(layer_bytes, pos)
            return layer_bytes[pos : pos + length].decode("utf-8", errors="replace")
        pos = _skip_field(layer_bytes, pos, wire_type)
    return ""


def _split_tile_layers(mvt_raw: bytes) -> List[Tuple[str, bytes]]:
    """Split a Tile message into an ordered list of (layer_name, raw_layer_bytes)."""
    layers: List[Tuple[str, bytes]] = []
    pos = 0
    n = len(mvt_raw)
    while pos < n:
        tag, pos = _read_varint(mvt_raw, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 3 and wire_type == 2:
            length, pos = _read_varint(mvt_raw, pos)
            layer_bytes = mvt_raw[pos : pos + length]
            pos += length
            layers.append((_extract_layer_name(layer_bytes), layer_bytes))
        else:
            pos = _skip_field(mvt_raw, pos, wire_type)
    return layers


def _parse_layer_components(layer_bytes: bytes):
    """
    Parse a Layer message into:
      name_bytes, version, extent, keys (list[bytes]), values (list[bytes]), features (list[bytes])
    """
    name_bytes = b""
    version = 2
    extent = 4096
    keys: List[bytes] = []
    values: List[bytes] = []
    features: List[bytes] = []

    pos = 0
    n = len(layer_bytes)
    while pos < n:
        tag, pos = _read_varint(layer_bytes, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 1 and wire_type == 2:
            length, pos = _read_varint(layer_bytes, pos)
            name_bytes = layer_bytes[pos : pos + length]
            pos += length
        elif field_num == 2 and wire_type == 2:
            length, pos = _read_varint(layer_bytes, pos)
            features.append(layer_bytes[pos : pos + length])
            pos += length
        elif field_num == 3 and wire_type == 2:
            length, pos = _read_varint(layer_bytes, pos)
            keys.append(layer_bytes[pos : pos + length])
            pos += length
        elif field_num == 4 and wire_type == 2:
            length, pos = _read_varint(layer_bytes, pos)
            values.append(layer_bytes[pos : pos + length])
            pos += length
        elif field_num == 5 and wire_type == 0:
            extent, pos = _read_varint(layer_bytes, pos)
        elif field_num == 15 and wire_type == 0:
            version, pos = _read_varint(layer_bytes, pos)
        else:
            pos = _skip_field(layer_bytes, pos, wire_type)

    return name_bytes, version, extent, keys, values, features


def _remap_feature_tags(feat_bytes: bytes, key_map: List[int], val_map: List[int]) -> bytes:
    """Rewrite field 2 (packed uint32 tags) of a Feature message using key_map and val_map."""
    out = bytearray()
    pos = 0
    n = len(feat_bytes)
    while pos < n:
        field_start = pos
        tag, pos = _read_varint(feat_bytes, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 2 and wire_type == 2:
            length, pos = _read_varint(feat_bytes, pos)
            end = pos + length
            new_tags = bytearray()
            is_key = True
            while pos < end:
                idx, pos = _read_varint(feat_bytes, pos)
                mapped = key_map[idx] if is_key else val_map[idx]
                new_tags.extend(_encode_varint(mapped))
                is_key = not is_key
            out.append(0x12)  # field 2, wire type 2
            out.extend(_encode_varint(len(new_tags)))
            out.extend(new_tags)
        else:
            pos = _skip_field(feat_bytes, pos, wire_type)
            out.extend(feat_bytes[field_start:pos])
    return bytes(out)


def _merge_two_layers(layer_a: bytes, layer_b: bytes) -> bytes:
    """Merge two MVT Layer messages with the same layer name."""
    name_a, ver_a, ext_a, keys_a, vals_a, feats_a = _parse_layer_components(layer_a)
    _, _, _, keys_b, vals_b, feats_b = _parse_layer_components(layer_b)

    if not feats_b:
        return layer_a
    if not feats_a:
        return layer_b

    # Start unified tables with Layer A so Layer A's features need ZERO remapping
    unified_keys = list(keys_a)
    key_index: Dict[bytes, int] = {k: i for i, k in enumerate(unified_keys)}
    key_map_b: List[int] = []
    for k in keys_b:
        idx = key_index.get(k)
        if idx is None:
            idx = len(unified_keys)
            unified_keys.append(k)
            key_index[k] = idx
        key_map_b.append(idx)

    unified_vals = list(vals_a)
    val_index: Dict[bytes, int] = {v: i for i, v in enumerate(unified_vals)}
    val_map_b: List[int] = []
    for v in vals_b:
        idx = val_index.get(v)
        if idx is None:
            idx = len(unified_vals)
            unified_vals.append(v)
            val_index[v] = idx
        val_map_b.append(idx)

    # Check if Layer B's maps are identity (no remapping needed)
    needs_remap = any(i != m for i, m in enumerate(key_map_b)) or any(i != m for i, m in enumerate(val_map_b))

    out = bytearray()
    # Field 15: version (varint) -> tag (15 << 3 | 0) = 120 = 0x78
    out.append(0x78)
    out.extend(_encode_varint(ver_a))
    # Field 1: name -> tag 0x0a
    out.append(0x0A)
    out.extend(_encode_varint(len(name_a)))
    out.extend(name_a)
    # Field 2: features from A (verbatim)
    for f in feats_a:
        out.append(0x12)
        out.extend(_encode_varint(len(f)))
        out.extend(f)
    # Field 2: features from B (remapped if needed)
    for f in feats_b:
        fb = _remap_feature_tags(f, key_map_b, val_map_b) if needs_remap else f
        out.append(0x12)
        out.extend(_encode_varint(len(fb)))
        out.extend(fb)
    # Field 3: keys -> tag 0x1a
    for k in unified_keys:
        out.append(0x1A)
        out.extend(_encode_varint(len(k)))
        out.extend(k)
    # Field 4: values -> tag 0x22
    for v in unified_vals:
        out.append(0x22)
        out.extend(_encode_varint(len(v)))
        out.extend(v)
    # Field 5: extent -> tag 0x28
    out.append(0x28)
    out.extend(_encode_varint(ext_a))
    return bytes(out)


def decompress_mvt(tile_bytes: bytes) -> bytes:
    """Decompress gzip MVT bytes if compressed, otherwise return as-is."""
    if tile_bytes[:2] == _GZIP_MAGIC:
        return zlib.decompress(tile_bytes, 16 + zlib.MAX_WBITS)
    return tile_bytes


def compress_mvt(raw_mvt: bytes, level: int = 6) -> bytes:
    """Compress raw MVT bytes with gzip header."""
    comp = zlib.compressobj(level, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return comp.compress(raw_mvt) + comp.flush()


def merge_mvt_tiles(tile_a: bytes, tile_b: bytes, compress_level: int = 6) -> bytes:
    """
    Merge two gzip-compressed (or raw) MVT tiles into a single gzip-compressed MVT tile.
    Fast-paths identical tiles and empty tiles.
    """
    if tile_a == tile_b:
        return tile_a if tile_a[:2] == _GZIP_MAGIC else compress_mvt(tile_a, compress_level)

    raw_a = decompress_mvt(tile_a)
    raw_b = decompress_mvt(tile_b)
    if not raw_a:
        return tile_b if tile_b[:2] == _GZIP_MAGIC else compress_mvt(raw_b, compress_level)
    if not raw_b:
        return tile_a if tile_a[:2] == _GZIP_MAGIC else compress_mvt(raw_a, compress_level)

    layers_a = _split_tile_layers(raw_a)
    layers_b = _split_tile_layers(raw_b)

    merged_order: List[str] = []
    merged_map: Dict[str, bytes] = {}

    for name, lbytes in layers_a:
        if name in merged_map:
            merged_map[name] = _merge_two_layers(merged_map[name], lbytes)
        else:
            merged_order.append(name)
            merged_map[name] = lbytes

    for name, lbytes in layers_b:
        if name in merged_map:
            merged_map[name] = _merge_two_layers(merged_map[name], lbytes)
        else:
            merged_order.append(name)
            merged_map[name] = lbytes

    out = bytearray()
    for name in merged_order:
        lb = merged_map[name]
        out.append(0x1A)  # Tile.layers (field 3, wire type 2)
        out.extend(_encode_varint(len(lb)))
        out.extend(lb)

    return compress_mvt(bytes(out), compress_level)
