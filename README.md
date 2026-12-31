# VTPK Multi-Scale Merger v1.1.1 — QGIS Plugin & CLI

> **Convert & Merge Multi-Scale / Multi-Region Esri VTPK Packages Incrementally into PMTiles v3, MBTiles, and Merged Esri VTPK (ArcGIS Portal / Pro)**
>
> *Plugin QGIS & CLI ringan (tanpa dependensi eksternal berat) untuk mengonversi dan menggabungkan satu atau banyak Esri Vector Tile Package (`.vtpk`, Compact Cache V2) lintas skala dan lintas wilayah/provinsi secara bertahap menjadi paket web PMTiles v3 (MapLibre GL JS), Master MBTiles, maupun 1 file Esri `.vtpk` gabungan siap upload ke ArcGIS Portal.*

---

## Key Features

1. **Streaming Esri VTPK (Compact Cache V2 `.bundle`) Reader**:
   - Reads `.bundle` grids (128×128 tiles) directly from `.vtpk` archives without extracting gigabytes of ZIP contents to disk.
   - Multi-CPU parallel bundle parsing & MVT merging (`ThreadPoolExecutor`) with O(1) in-memory collision detection and O(log N) primary-key lookups.

2. **Seamless 2D Merging (Multi-Scale + Multi-Region) & Auto-Detect LOD**:
   - **Auto-Detect LOD/Zoom**: Works out-of-the-box on **any Esri `.vtpk` worldwide** (even without scale naming conventions) by reading actual `.bundle` zoom levels & `p12/root.json` metadata while preserving original layer zoom bounds.
   - **Vertical (Multi-Scale Pyramid)**: Maps named scales cleanly to non-overlapping integer zooms (`1000K` Z0–Z8, `500K` Z9, `250K` Z10–Z11, `50K` Z12, `25K` Z13–Z14, `5K` Z15–Z16; customizable via JSON).
   - **Horizontal (Provincial / AOI Borders)**: Pure-Python **MVT v2 Protobuf merger** combines colliding border tiles layer-by-layer and remaps feature tags without overwriting neighbor features or duplicating layer names.

3. **Incremental Staging & Clean AOI Replacement (*Border Shadow Table*)**:
   - Uses a mutable SQLite **Master MBTiles** (`*_master.mbtiles`) with `vtpk_ingest_log` so future batches of new regions automatically skip already-ingested VTPKs (*idempotent*).
   - Includes a lightweight **Border Shadow Table** (`tile_owners` + `border_source_tiles`, ~0.4% of tiles) enabling clean **`--replace-aoi`** updates when a revised `.vtpk` arrives for an already-merged region — zero duplicate features, zero lost neighbor border features.

4. **Cloud-Optimized PMTiles v3 & Split Overview Pyramid**:
   - Pure-Python **PMTiles v3** writer with Hilbert curve TileID ordering, blake2b content deduplication, run-length encoding, and automatic root/leaf directory splitting (`root_dir <= 16 KB`).
   - **Lossless `style.json` Layer Consolidation**: Collapses consecutive `_symbol` layers into MapLibre GPU `match` expressions (e.g. `692 → 266 layers`, >60% reduction) while preserving exact z-order and strict non-overlapping zoom ranges.
   - **Automatic Sprite Atlas Stitching (1x & @2x)** via Pillow + **Font Glyph `.pbf` Extraction**.
   - **Split Overview Pyramid (`*_overview.pmtiles`)**: Automatically exports a lightweight `Z0–Z11` overview archive (single root directory, no leaf lookups) and routes low/mid-zoom scales to `esri-overview` while keeping exact zoom boundaries so coarse tiles never protrude at coastlines or regional edges.

5. **Dual Export: Cloud-Optimized PMTiles v3 + Merged Esri `.vtpk` (ArcGIS Portal / Pro)**:
   - Export to **PMTiles v3** (for MapLibre GL JS, static cloud hosting, Martin, TileServer GL) AND/OR back to a **single merged Esri `.vtpk`** (Compact Cache V2 with quadtree `tilemap/root.json`, single-source style, sprites, fonts, `esriinfo/` XML) ready for direct upload to **ArcGIS Portal / ArcGIS Enterprise** or **ArcGIS Pro**.

6. **QGIS 3.28 – 3.44+ Processing Plugin, Auto-Styled Canvas & 1-Click MapLibre Preview**:
   - 5 Processing Toolbox algorithms with a **unified multi-file / folder `.vtpk` input selector**:
     - `Merge / Update VTPK to PMTiles & MBTiles` *(with optional `.vtpk` export)*
     - `Export PMTiles v3 from Master MBTiles`
     - `Export Esri VTPK (.vtpk) from Master MBTiles`
     - `Preview Merged Output in Browser (MapLibre GL JS)`
     - `Inspect Master MBTiles Status & Ingest History`
   - **Automatic QGIS Canvas Cartographic Styling**: Auto-loaded MBTiles layers automatically receive native QGIS symbology, sprites, and labels converted from `style_esri.json` (plus a saved `.qml` sidecar).
   - Built-in **embedded HTTP Range-Request server** inside QGIS (auto-selects a free localhost port) to preview your merged output directly in Chrome/Edge with Esri orientation basemaps.

---

## Installation

### Option A — QGIS Plugin Manager / Install from ZIP (Recommended)
1. Download `vtpk_merger_plugin-1.1.1.zip` from [GitHub Releases](https://github.com/krisnaarimjaya/vtpk-multiscale-merger/releases) (or build locally with `python scripts/build_zip.py`).
2. In QGIS: **Plugins → Manage and Install Plugins → Install from ZIP** → select the ZIP file → enable **VTPK Multi-Scale Merger**.
3. Access from **Plugins → VTPK Multi-Scale Merger** or **Processing Toolbox → VTPK Multi-Scale Merger**.

### Option B — CLI Usage
```bat
:: Full incremental build (ingest -> master MBTiles -> style/sprites/fonts -> PMTiles + Overview PMTiles)
run_merger.bat build "path\to\vtpk_folder" -o output --name sulawesi

:: Also export a single merged Esri .vtpk ready for ArcGIS Portal / ArcGIS Pro
run_merger.bat build "path\to\vtpk_folder" -o output --name sulawesi --export-vtpk

:: Standalone export from an existing Master MBTiles to Esri .vtpk
run_merger.bat export-vtpk -m output\sulawesi_master.mbtiles -o output\sulawesi_merged.vtpk --assets-dir output

:: Append new AOI batch later (already-ingested VTPKs are automatically skipped)
run_merger.bat build "path\to\new_provinces" -o output --name sulawesi --master staging\sulawesi_master.mbtiles

:: Replace/update an existing AOI cleanly using Border Shadow Table
run_merger.bat build "SKALA 5K - SULAWESI SELATAN_v2.vtpk" -o output --name sulawesi --replace-aoi

:: Inspect Master MBTiles status & ingest history
run_merger.bat status -m output\sulawesi_master.mbtiles

:: Launch local Range-Request MapLibre viewer
run_viewer.bat
```

---

## Documentation & Live Demo
- **Live Demo (GitHub Pages + Google Cloud Storage, 1000K–5K)**: **[https://krisnaarimjaya.github.io/vtpk-multiscale-merger/](https://krisnaarimjaya.github.io/vtpk-multiscale-merger/)**
- **Cloud Case Study, GCS Cost Estimation (Jakarta `asia-southeast2`) & Data Attribution**: **[docs/STIG_CLOUD_DEMO.md](docs/STIG_CLOUD_DEMO.md)**
- Full walkthrough, disk-saving testing guide, custom scale mapping JSON, and production deployment guide (Nginx / Cloudflare R2 / S3): **[docs/USER_GUIDE.md](docs/USER_GUIDE.md)**
- Release history: **[CHANGELOG.md](CHANGELOG.md)**

---

## License & Data Attribution
- **Software & Plugin**: Licensed under the **GNU General Public License v3.0** — see [LICENSE](LICENSE).
- **Demo Spatial Data**: Indonesian Topographic Map (*Peta Rupabumi Indonesia / RBI*) displayed in the live demo is © **Badan Informasi Geospasial (BIG)** and used strictly for technical demonstration of cloud-native vector tile publishing. See [docs/STIG_CLOUD_DEMO.md](docs/STIG_CLOUD_DEMO.md#4-lisensi-perangkat-lunak--atribusi-data-spasial) for full attribution and terms.
