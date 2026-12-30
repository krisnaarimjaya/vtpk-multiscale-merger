"""
Incremental Master MBTiles (SQLite) staging store.

Supports:
- Storing standard MBTiles 1.3 tables (`metadata`, `tiles`) with TMS Y-flip
- Tracking ingested VTPKs in `vtpk_ingest_log` for idempotent incremental runs
- Fast batch upsert with automatic MVT Protobuf merging on colliding border tiles
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import os
import sqlite3
from typing import Dict, Iterable, List, Optional, Tuple

from .mvt_merge import merge_mvt_tiles


@dataclass
class BatchUpsertStats:
    inserted: int = 0
    merged: int = 0
    skipped_identical: int = 0


class MasterMBTilesStore:
    """Mutable SQLite MBTiles store designed for incremental multi-batch VTPK ingestion."""

    def __init__(self, db_path: str, name: str = "Merged VTPK Vector Tiles"):
        self.db_path = os.path.abspath(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self._configure_pragmas()
        self._init_schema(name)
        self._known_keys: Optional[set] = None

    def _configure_pragmas(self) -> None:
        cur = self.conn.cursor()
        cur.execute("PRAGMA journal_mode = WAL;")
        cur.execute("PRAGMA synchronous = NORMAL;")
        cur.execute("PRAGMA temp_store = MEMORY;")
        cur.execute("PRAGMA cache_size = -131072;")  # ~128 MB page cache
        cur.execute("PRAGMA page_size = 8192;")
        self.conn.commit()

    def _init_schema(self, name: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                name TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tiles (
                zoom_level INTEGER NOT NULL,
                tile_column INTEGER NOT NULL,
                tile_row INTEGER NOT NULL,
                tile_data BLOB NOT NULL,
                PRIMARY KEY (zoom_level, tile_column, tile_row)
            ) WITHOUT ROWID;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS vtpk_ingest_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                scale TEXT NOT NULL,
                aoi_key TEXT NOT NULL DEFAULT '',
                min_zoom INTEGER NOT NULL,
                max_zoom INTEGER NOT NULL,
                tiles_inserted INTEGER NOT NULL DEFAULT 0,
                tiles_merged INTEGER NOT NULL DEFAULT 0,
                ingested_at TEXT NOT NULL,
                UNIQUE(file_name, file_size, scale, min_zoom, max_zoom)
            );
            """
        )
        # Backward-compatible migration if existing DB lacks aoi_key column
        cols = {row[1] for row in cur.execute("PRAGMA table_info(vtpk_ingest_log);").fetchall()}
        if "aoi_key" not in cols:
            cur.execute("ALTER TABLE vtpk_ingest_log ADD COLUMN aoi_key TEXT NOT NULL DEFAULT '';")

        # Tile ownership + lightweight Border Shadow Table (~0.4% of tiles)
        # Enables clean update/replace of an existing AOI without duplicating features
        # or erasing neighboring AOIs along shared border tiles.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tile_owners (
                zoom_level INTEGER NOT NULL,
                tile_column INTEGER NOT NULL,
                tile_row INTEGER NOT NULL,
                owner_aoi TEXT NOT NULL,
                PRIMARY KEY (zoom_level, tile_column, tile_row)
            ) WITHOUT ROWID;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS border_source_tiles (
                zoom_level INTEGER NOT NULL,
                tile_column INTEGER NOT NULL,
                tile_row INTEGER NOT NULL,
                aoi_key TEXT NOT NULL,
                tile_data BLOB NOT NULL,
                PRIMARY KEY (zoom_level, tile_column, tile_row, aoi_key)
            ) WITHOUT ROWID;
            """
        )
        defaults = {
            "name": name,
            "format": "pbf",
            "type": "baselayer",
            "version": "1.3",
            "description": "Multi-scale, multi-region merged Esri VTPK vector tiles",
        }
        for k, v in defaults.items():
            cur.execute("INSERT OR IGNORE INTO metadata (name, value) VALUES (?, ?);", (k, v))
        self.conn.commit()

    def close(self) -> None:
        if self.conn:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "MasterMBTilesStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def is_vtpk_ingested(
        self, file_name: str, file_size: int, scale: str, min_zoom: int, max_zoom: int
    ) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM vtpk_ingest_log
            WHERE file_name = ? AND file_size = ? AND scale = ? AND min_zoom = ? AND max_zoom = ?
            LIMIT 1;
            """,
            (file_name, file_size, scale, min_zoom, max_zoom),
        ).fetchone()
        return row is not None

    def record_vtpk_ingested(
        self,
        file_name: str,
        file_size: int,
        scale: str,
        min_zoom: int,
        max_zoom: int,
        tiles_inserted: int,
        tiles_merged: int,
        aoi_key: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO vtpk_ingest_log
                (file_name, file_size, scale, aoi_key, min_zoom, max_zoom, tiles_inserted, tiles_merged, ingested_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (file_name, file_size, scale, aoi_key, min_zoom, max_zoom, tiles_inserted, tiles_merged, now),
        )
        self.conn.commit()

    def remove_aoi_zoom_range(
        self,
        aoi_key: str,
        min_zoom: int,
        max_zoom: int,
        executor: Optional[ThreadPoolExecutor] = None,
    ) -> Tuple[int, int]:
        """
        Cleanly remove an existing AOI from [min_zoom, max_zoom] before re-ingesting a revised VTPK:
        - Interior tiles owned exclusively by `aoi_key` are deleted.
        - Shared border tiles in `border_source_tiles` remove `aoi_key` and re-merge remaining neighbor AOIs.
        Returns (deleted_interior_count, rebuilt_border_count).
        """
        cur = self.conn.cursor()

        # 1. Delete exclusive interior tiles owned by aoi_key
        interior_keys = cur.execute(
            """
            SELECT zoom_level, tile_column, tile_row FROM tile_owners
            WHERE owner_aoi = ? AND zoom_level >= ? AND zoom_level <= ?;
            """,
            (aoi_key, min_zoom, max_zoom),
        ).fetchall()

        if interior_keys:
            cur.executemany(
                "DELETE FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                interior_keys,
            )
            cur.executemany(
                "DELETE FROM tile_owners WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                interior_keys,
            )
            if self._known_keys is not None:
                for k in interior_keys:
                    self._known_keys.discard(k)

        # 2. Rebuild any border tiles that included aoi_key
        border_coords = cur.execute(
            """
            SELECT DISTINCT zoom_level, tile_column, tile_row FROM border_source_tiles
            WHERE aoi_key = ? AND zoom_level >= ? AND zoom_level <= ?;
            """,
            (aoi_key, min_zoom, max_zoom),
        ).fetchall()

        rebuilt_borders = 0
        if border_coords:
            cur.execute(
                """
                DELETE FROM border_source_tiles
                WHERE aoi_key = ? AND zoom_level >= ? AND zoom_level <= ?;
                """,
                (aoi_key, min_zoom, max_zoom),
            )

            for z, x, ty in border_coords:
                remaining = cur.execute(
                    """
                    SELECT aoi_key, tile_data FROM border_source_tiles
                    WHERE zoom_level=? AND tile_column=? AND tile_row=?
                    ORDER BY aoi_key ASC;
                    """,
                    (z, x, ty),
                ).fetchall()

                if not remaining:
                    cur.execute(
                        "DELETE FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (z, x, ty),
                    )
                    cur.execute(
                        "DELETE FROM tile_owners WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (z, x, ty),
                    )
                    if self._known_keys is not None:
                        self._known_keys.discard((z, x, ty))
                elif len(remaining) == 1:
                    other_aoi, other_blob = remaining[0][0], bytes(remaining[0][1])
                    cur.execute(
                        "UPDATE tiles SET tile_data=? WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (other_blob, z, x, ty),
                    )
                    cur.execute(
                        "UPDATE tile_owners SET owner_aoi=? WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (other_aoi, z, x, ty),
                    )
                    cur.execute(
                        "DELETE FROM border_source_tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (z, x, ty),
                    )
                    rebuilt_borders += 1
                else:
                    merged = bytes(remaining[0][1])
                    for _, blob in remaining[1:]:
                        merged = merge_mvt_tiles(merged, bytes(blob))
                    cur.execute(
                        "UPDATE tiles SET tile_data=? WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (merged, z, x, ty),
                    )
                    cur.execute(
                        "UPDATE tile_owners SET owner_aoi='__MERGED__' WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                        (z, x, ty),
                    )
                    rebuilt_borders += 1

        # 3. Clear old ingest log records for this AOI + zoom range
        cur.execute(
            """
            DELETE FROM vtpk_ingest_log
            WHERE aoi_key = ? AND min_zoom = ? AND max_zoom = ?;
            """,
            (aoi_key, min_zoom, max_zoom),
        )
        self.conn.commit()
        return len(interior_keys), rebuilt_borders

    def get_ingest_log(self) -> List[Dict]:
        rows = self.conn.execute(
            """
            SELECT file_name, file_size, scale, min_zoom, max_zoom, tiles_inserted, tiles_merged, ingested_at
            FROM vtpk_ingest_log
            ORDER BY id ASC;
            """
        ).fetchall()
        return [
            {
                "file_name": r[0],
                "file_size": r[1],
                "scale": r[2],
                "min_zoom": r[3],
                "max_zoom": r[4],
                "tiles_inserted": r[5],
                "tiles_merged": r[6],
                "ingested_at": r[7],
            }
            for r in rows
        ]

    def get_metadata(self) -> Dict[str, str]:
        return dict(self.conn.execute("SELECT name, value FROM metadata;").fetchall())

    def set_metadata(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO metadata (name, value) VALUES (?, ?);",
            (key, value),
        )
        self.conn.commit()

    def update_bounds(self, bounds: Tuple[float, float, float, float]) -> None:
        """Expand stored WGS84 bounds to include the new (min_lon, min_lat, max_lon, max_lat)."""
        meta = self.get_metadata()
        min_lon, min_lat, max_lon, max_lat = bounds
        if "bounds" in meta:
            try:
                old = [float(v) for v in meta["bounds"].split(",")]
                if len(old) == 4:
                    min_lon = min(min_lon, old[0])
                    min_lat = min(min_lat, old[1])
                    max_lon = max(max_lon, old[2])
                    max_lat = max(max_lat, old[3])
            except ValueError:
                pass
        self.set_metadata("bounds", f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}")
        c_lon = (min_lon + max_lon) / 2.0
        c_lat = (min_lat + max_lat) / 2.0
        self.set_metadata("center", f"{c_lon:.6f},{c_lat:.6f},8")

    def refresh_zoom_metadata(self) -> Tuple[int, int, int]:
        """Compute minzoom, maxzoom, tight WGS84 bounds/center, and total tile count from `tiles`."""
        row = self.conn.execute(
            "SELECT MIN(zoom_level), MAX(zoom_level), COUNT(*) FROM tiles;"
        ).fetchone()
        min_z = int(row[0]) if row[0] is not None else 0
        max_z = int(row[1]) if row[1] is not None else 0
        count = int(row[2]) if row[2] is not None else 0
        self.set_metadata("minzoom", str(min_z))
        self.set_metadata("maxzoom", str(max_z))

        if count > 0:
            # Compute exact tight WGS84 bounds from actual tiles at max_zoom
            b_row = self.conn.execute(
                "SELECT MIN(tile_column), MAX(tile_column), MIN(tile_row), MAX(tile_row) FROM tiles WHERE zoom_level=?;",
                (max_z,),
            ).fetchone()
            if b_row and b_row[0] is not None:
                min_x, max_x, min_tms_y, max_tms_y = int(b_row[0]), int(b_row[1]), int(b_row[2]), int(b_row[3])
                n = float(1 << max_z)
                min_y_xyz = (1 << max_z) - 1 - max_tms_y
                max_y_xyz = (1 << max_z) - 1 - min_tms_y

                min_lon = (min_x / n) * 360.0 - 180.0
                max_lon = ((max_x + 1) / n) * 360.0 - 180.0
                max_lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * min_y_xyz / n))))
                min_lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (max_y_xyz + 1) / n))))

                self.set_metadata("bounds", f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}")
                c_lon = (min_lon + max_lon) / 2.0
                c_lat = (min_lat + max_lat) / 2.0
                self.set_metadata("center", f"{c_lon:.6f},{c_lat:.6f},7")

        return min_z, max_z, count

    def _ensure_known_keys(self) -> set:
        """Load existing (zoom_level, tile_column, tile_row) keys into memory once for O(1) collision checks."""
        if self._known_keys is None:
            self._known_keys = set(
                self.conn.execute("SELECT zoom_level, tile_column, tile_row FROM tiles;")
            )
        return self._known_keys

    def upsert_xyz_tiles_batch(
        self,
        tiles: List[Tuple[int, int, int, bytes]],
        executor: Optional[ThreadPoolExecutor] = None,
        aoi_key: str = "",
    ) -> BatchUpsertStats:
        """
        Upsert a batch of XYZ tiles (z, x, y, gzip_mvt_bytes) into MBTiles (TMS Y-flip).
        Uses an in-memory key index for O(1) collision detection and O(log N) point lookups
        only for colliding border tiles, which are MVT-merged in parallel using `executor`
        and tracked in `border_source_tiles` for clean future AOI replacement.
        """
        stats = BatchUpsertStats()
        if not tiles:
            return stats

        # Convert XYZ -> TMS (zoom_level, tile_column, tile_row) and dedup within batch
        tms_map: Dict[Tuple[int, int, int], bytes] = {}
        for z, x, y, payload in tiles:
            tms_y = (1 << z) - 1 - y
            key = (z, x, tms_y)
            if key in tms_map:
                tms_map[key] = merge_mvt_tiles(tms_map[key], payload)
            else:
                tms_map[key] = payload

        known = self._ensure_known_keys()
        cur = self.conn.cursor()

        to_insert: List[Tuple[int, int, int, bytes]] = []
        to_insert_owners: List[Tuple[int, int, int, str]] = []
        to_merge: List[Tuple[Tuple[int, int, int], bytes, bytes, Optional[str]]] = []

        for key, new_data in tms_map.items():
            if key not in known:
                to_insert.append((key[0], key[1], key[2], new_data))
                if aoi_key:
                    to_insert_owners.append((key[0], key[1], key[2], aoi_key))
                known.add(key)
            else:
                # O(log N) exact primary-key point lookup (only for colliding border tiles!)
                row = cur.execute(
                    "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                    key,
                ).fetchone()
                if row is None:
                    to_insert.append((key[0], key[1], key[2], new_data))
                    if aoi_key:
                        to_insert_owners.append((key[0], key[1], key[2], aoi_key))
                else:
                    old_data = bytes(row[0])
                    if old_data == new_data:
                        stats.skipped_identical += 1
                    else:
                        owner_row = cur.execute(
                            "SELECT owner_aoi FROM tile_owners WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
                            key,
                        ).fetchone()
                        old_owner = owner_row[0] if owner_row else None
                        to_merge.append((key, old_data, new_data, old_owner))

        to_update: List[Tuple[bytes, int, int, int]] = []
        border_shadow_rows: List[Tuple[int, int, int, str, bytes]] = []
        merged_owner_rows: List[Tuple[int, int, int, str]] = []

        if to_merge:
            if executor is not None and len(to_merge) > 4:
                futures = [executor.submit(merge_mvt_tiles, old_d, new_d) for _, old_d, new_d, _ in to_merge]
                for (key, old_d, new_d, old_owner), fut in zip(to_merge, futures):
                    merged_bytes = fut.result()
                    to_update.append((merged_bytes, key[0], key[1], key[2]))
                    if aoi_key:
                        if old_owner and old_owner != "__MERGED__" and old_owner != aoi_key:
                            border_shadow_rows.append((key[0], key[1], key[2], old_owner, old_d))
                        border_shadow_rows.append((key[0], key[1], key[2], aoi_key, new_d))
                        merged_owner_rows.append((key[0], key[1], key[2], "__MERGED__"))
            else:
                for key, old_d, new_d, old_owner in to_merge:
                    merged_bytes = merge_mvt_tiles(old_d, new_d)
                    to_update.append((merged_bytes, key[0], key[1], key[2]))
                    if aoi_key:
                        if old_owner and old_owner != "__MERGED__" and old_owner != aoi_key:
                            border_shadow_rows.append((key[0], key[1], key[2], old_owner, old_d))
                        border_shadow_rows.append((key[0], key[1], key[2], aoi_key, new_d))
                        merged_owner_rows.append((key[0], key[1], key[2], "__MERGED__"))

        if to_insert:
            cur.executemany(
                "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?);",
                to_insert,
            )
            stats.inserted = len(to_insert)

        if to_insert_owners:
            cur.executemany(
                "INSERT OR REPLACE INTO tile_owners (zoom_level, tile_column, tile_row, owner_aoi) VALUES (?, ?, ?, ?);",
                to_insert_owners,
            )

        if to_update:
            cur.executemany(
                "UPDATE tiles SET tile_data = ? WHERE zoom_level = ? AND tile_column = ? AND tile_row = ?;",
                to_update,
            )
            stats.merged = len(to_update)

        if border_shadow_rows:
            cur.executemany(
                """
                INSERT OR REPLACE INTO border_source_tiles
                    (zoom_level, tile_column, tile_row, aoi_key, tile_data)
                VALUES (?, ?, ?, ?, ?);
                """,
                border_shadow_rows,
            )

        if merged_owner_rows:
            cur.executemany(
                "INSERT OR REPLACE INTO tile_owners (zoom_level, tile_column, tile_row, owner_aoi) VALUES (?, ?, ?, ?);",
                merged_owner_rows,
            )

        self.conn.commit()
        return stats

    def iter_all_xyz_coords(self) -> Iterable[Tuple[int, int, int]]:
        """Yield (z, x, y_xyz) for every tile stored in MBTiles."""
        cur = self.conn.execute("SELECT zoom_level, tile_column, tile_row FROM tiles;")
        for z, x, tms_y in cur:
            y_xyz = (1 << z) - 1 - tms_y
            yield z, x, y_xyz

    def get_tile_xyz(self, z: int, x: int, y_xyz: int) -> Optional[bytes]:
        tms_y = (1 << z) - 1 - y_xyz
        row = self.conn.execute(
            "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?;",
            (z, x, tms_y),
        ).fetchone()
        return bytes(row[0]) if row else None
