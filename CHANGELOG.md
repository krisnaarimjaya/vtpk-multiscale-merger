# Changelog

All notable changes to **VTPK Multi-Scale Merger** will be documented in this file.

## [1.1.1] - 2026-12-30

### Fixed
- **Eliminated Protruding Coarse Ocean/Regional Tile Edges (`style_merger.py`, `viewer/index.html`)**:
  - Removed the `base-z6/` duplicate underlay and open-`maxzoom` override on `250K` layers; all scales now strictly preserve their exact non-overlapping `minzoom`/`maxzoom` boundaries while still routing `Z0–Z11` scales to the lightweight `*_overview.pmtiles` archive.
- **Low-RAM 1-Bundle Streaming in Esri `.vtpk` Exporter (`vtpk_writer.py`)**:
  - Streams tiles bundle-by-bundle via SQL ordering (`< 30 MB` peak RAM even at Z16), caps `p12/tilemap/root.json` depth to Z10 for compact JSON, and adds full cancellation (`cancel_cb`) support.

### Improved
- **Real 0–100% QGIS Progress Bar & Smoother GUI (`pipeline.py`, `algorithms.py`)**:
  - Wired `feedback.setProgress(...)` across ingest (per-bundle), style/assets, PMTiles export, and VTPK export stages.
  - Lowered default QGIS GUI worker threads to `4` and added brief GIL yields at startup and between bundle chunks to prevent Qt GUI starvation (`Not Responding`) on large multi-GB builds.
- **Cleaner International Terminology (`viewer/index.html`, `README.md`, `docs/USER_GUIDE.md`, `algorithms.py`, `metadata.txt`)**:
  - Replaced internal *"Anti-Blank"* phrasing with standard **Split Overview PMTiles (`Z0–Z11`)** terminology.

## [1.1.0] - 2026-12-30

### Added
- **Auto-Detect LOD/Zoom for Any `.vtpk` (`vtpk_reader.py`, `config.py`, `pipeline.py`)**:
  - Automatically detects `(min_zoom, max_zoom)` directly from actual `.bundle` levels (and `p12/root.json` fallback) when a `.vtpk` filename does not follow a scale naming pattern (e.g. `1000K`/`250K`/`5K`).
  - Preserves original per-layer `minzoom`/`maxzoom` from source styles for generic/international VTPKs so single-VTPK conversion and multi-region merging work out-of-the-box worldwide.
- **Pure-Python Esri `.vtpk` (Compact Cache V2) Exporter (`vtpk_writer.py`)**:
  - Exports Master MBTiles + merged style, sprites (1x/@2x), and fonts back into a **single merged Esri `.vtpk`** archive ready for direct upload to **ArcGIS Portal / ArcGIS Enterprise** or opening in **ArcGIS Pro**.
  - Generates standard 128×128 Compact Cache V2 `.bundle` files (`ZIP_STORED`, Zip64-capable), recursive quadtree `p12/tilemap/root.json`, single-source `p12/resources/styles/root.json`, `p12/root.json`, `p12/metadata.json`, `p12/resources/info/root.json`, `esriinfo/item.pkinfo`, and `esriinfo/iteminfo.xml`.
  - Exposed in CLI (`build --export-vtpk` and `export-vtpk`) and QGIS Processing Toolbox (`Export Merged Esri VTPK` option + dedicated `Export Esri VTPK (.vtpk) from Master MBTiles` algorithm).
- **Automatic QGIS Canvas Cartographic Styling (`style_merger.py`, `algorithms.py`)**:
  - Automatically generates an unconsolidated Esri/QGIS-native style (`style_esri.json`) alongside the consolidated MapLibre web `style.json` (also used by `vtpk_writer.py` for maximum ArcGIS Portal / Pro compatibility).
  - Auto-applies symbology, local sprite atlases, and labels directly to auto-loaded MBTiles layers in QGIS Canvas via `QgsMapBoxGlStyleConverter`, and saves a `<name>_master.qml` sidecar style file for future QGIS sessions.

### Changed
- **Unified QGIS Input Selector (`algorithms.py`)**:
  - Replaced separate `Input Folder` and `Single .vtpk File` parameters with a single native `QgsProcessingParameterMultipleLayers` (`Input .vtpk File(s) or Folder(s)`), allowing users to select 1 file, multiple `.vtpk` files, or entire directories from one dialog.

### Fixed
- **Clean Coastal Underlay (`style_merger.py`)**:
  - Excluded marine/bathymetry fill layers from the pinned Z6 anti-blank underlay (`base-z6/`) to prevent coarse ocean tile edges from protruding along coastlines on regional/partial datasets.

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
