# Changelog

All notable changes to **VTPK Multi-Scale Merger** will be documented in this file.

## [1.0.0] - 2026-12-29

### Added
- **Core Engine (`vtpk_merger`)**:
  - Streaming Esri Compact Cache V2 (`.bundle`) reader directly from `.vtpk` archives without full ZIP extraction.
  - Pure-Python **MVT v2 Protobuf merger** (`mvt_merge.py`) for colliding provincial/AOI border tiles (preserves all features from neighboring regions with tag remapping and zero duplicate layer names).
  - Incremental **Master MBTiles** staging store (`mbtiles_store.py`) with `vtpk_ingest_log` (idempotent multi-batch ingestion), O(1) in-memory collision index + O(log N) primary-key lookup, automatic tight WGS84 bounds calculation, and **Border Shadow Table** (`tile_owners` + `border_source_tiles`) enabling clean `--replace-aoi` updates.
  - Pure-Python **PMTiles v3** writer (`pmtiles_writer.py`) with Hilbert curve TileID ordering, blake2b-128 content deduplication, run-length encoding, streaming disk-backed tile packing, and automatic root/leaf directory splitting (`root_dir <= 16,257` bytes).
  - **Style, Sprite & Font Merger** (`style_merger.py`) with lossless MapLibre `match` expression layer consolidation, incremental `metadata.raw_layer_ids` tracking, 1x/@2x sprite atlas shelf-packing (Pillow), font glyph `.pbf` extraction, and 3-tier anti-blank source wiring (`esri-base` pinned Z6 + `esri-overview` Z0–Z11 + `esri` detail).
  - Multi-CPU parallel pipeline (`pipeline.py`) with per-bundle real-time progress logging and full CLI (`cli.py`: `build`, `ingest`, `export`, `status`).
- **MapLibre GL JS Web Viewer (`viewer/`)**:
  - Interactive viewer (`viewer/index.html`) with HUD (PMTiles status, active zoom/scale, coordinates), Esri orientation basemap switcher (Topographic, Imagery, Street, Light Gray, None), RBI vector toggle, anti-blank underlay toggle, and click-to-inspect feature popup.
  - Pure-Python HTTP Range-Request server (`viewer/serve.py`) with `206 Partial Content`, `ETag`, `Cache-Control`, and CORS headers.
- **QGIS 3.28 – 3.44+ Processing Plugin (`qgis_plugin/vtpk_merger_plugin/`)**:
  - 4 Processing Toolbox algorithms: `Merge / Update VTPK to PMTiles & MBTiles`, `Export PMTiles v3 from Master MBTiles`, `Preview Merged Output in Browser (MapLibre GL JS)`, and `Inspect Master MBTiles Status & Ingest History`.
  - Plugins menu shortcuts, custom `icon.svg`, auto-load MBTiles to QGIS Canvas, and embedded background Range-Request server for 1-click MapLibre browser preview.
  - Packaging script (`scripts/build_zip.py`) and local installer (`install_qgis_plugin.bat` / `install_qgis_plugin.ps1`).
