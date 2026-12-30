# VTPK Multi-Scale Merger — User Guide & Technical Reference

## 1. Architecture Overview

`vtpk_merger` uses a **2-Stage Incremental Architecture (Master Staging → Web Publish)**:

```text
[Batch 1: Region A+B VTPKs] ──┐
                              ├──► [Master Staging: *_master.mbtiles (SQLite)]
[Batch 2: Region C VTPKs]   ──┤       ├── tiles (Z0–Z16, MVT gzip)
[Batch 3: Revised Region A] ──┘       ├── vtpk_ingest_log (idempotent skip)
                                      └── tile_owners + border_source_tiles
                                            (Border Shadow Table for clean Replace AOI)
                                                      │
                                                      ▼
                                   [Output / Publish Directory]
                                      ├── <name>.pmtiles            (Full Z0–Z16 for MapLibre / CDN)
                                      ├── <name>_overview.pmtiles   (Z0–Z11, ~23 MB, no leaf dir)
                                      ├── <name>.vtpk               (Optional merged Esri VTPK for ArcGIS Portal / Pro)
                                      ├── style.json                (Consolidated 3-tier anti-blank for MapLibre)
                                      ├── style_esri.json           (Unconsolidated native style for QGIS & Esri VTPK)
                                      ├── sprites/                  (Stitched 1x & @2x atlases)
                                      └── fonts/                    (Glyph .pbf stacks)
```

### Default Scale-to-Zoom Pyramid (RBI Indonesia)
| Scale | Tile Zoom Range | Style `minzoom` | Style `maxzoom` |
| :--- | :--- | :--- | :--- |
| `1000K` | `Z0 – Z8` | *(open)* | `9` |
| `500K` | `Z9` | `9` | `10` |
| `250K` | `Z10 – Z11` | `10` | `12` |
| `50K` | `Z12` | `12` | `13` |
| `25K` | `Z13 – Z14` | `13` | `15` |
| `5K` | `Z15 – Z16` | `15` | *(open / overzoom Z17+)* |

To customize zoom boundaries, pass `--scale-config custom_scales.json` in CLI:
```json
{
  "1000K": { "min_zoom": 0, "max_zoom": 8, "style_minzoom": null, "style_maxzoom": 9.0, "order": 0 },
  "250K":  { "min_zoom": 9, "max_zoom": 11, "style_minzoom": 9.0, "style_maxzoom": 12.0, "order": 1 },
  "25K":   { "min_zoom": 12, "max_zoom": 14, "style_minzoom": 12.0, "style_maxzoom": 15.0, "order": 2 },
  "5K":    { "min_zoom": 15, "max_zoom": 16, "style_minzoom": 15.0, "style_maxzoom": null, "order": 3 }
}
```

> **Automatic LOD Detection (International / Generic VTPKs)**: If a `.vtpk` filename does not match any scale key (`1000K`–`5K` or custom JSON), the engine automatically detects its `(min_zoom, max_zoom)` from the actual `.bundle` levels (falling back to `p12/root.json` `minLOD`/`maxLOD`) and preserves each layer's original `minzoom`/`maxzoom`.

---

## 2. Using the QGIS Plugin

1. Open **Plugins → VTPK Multi-Scale Merger** or **Processing Toolbox → VTPK Multi-Scale Merger**.
2. Choose one of the 5 tools:
   - **Merge / Update VTPK to PMTiles & MBTiles**:
     - Click `...` on **Input `.vtpk` File(s) or Folder(s)** → use **Add File(s)...** (1 or multiple `.vtpk` files) or **Add Directory...** (entire folder).
     - Set **Output Web Directory** and **Output Base Name** (e.g. `sulawesi`).
     - *(Recommended for production)* Set **Master Staging MBTiles Path** to a separate folder (e.g. `D:\staging\sulawesi_master.mbtiles`) so your Output Web Directory contains only web-ready files.
     - Choose **Ingest / Update Mode**:
       - `Append / Incremental` — skips already-ingested VTPKs and merges new AOIs seamlessly.
       - `Replace / Update Existing AOI` — deletes old interior tiles for that AOI, restores shared border tiles from the Border Shadow Table, and cleanly re-merges the revised VTPK.
       - `Force Re-ingest` — re-processes all input files.
     - *(Optional)* Check **Export Merged Esri VTPK (`.vtpk` for ArcGIS Portal / ArcGIS Pro)** to also output `<name>.vtpk`.
     - When **Auto-load Master MBTiles layer into QGIS Canvas** is enabled, the plugin automatically converts `style_esri.json` + local sprites into native QGIS symbology/labeling and saves a `<name>_master.qml` sidecar file.
   - **Export PMTiles v3 from Master MBTiles**: Standalone export (set `Max Zoom Limit = 11` for overview or `-1` for all zooms).
   - **Export Esri VTPK (`.vtpk`) from Master MBTiles**: Standalone export of Master MBTiles + merged `style_esri.json`, `sprites/`, and `fonts/` into a single Compact Cache V2 `.vtpk` ready for ArcGIS Portal / ArcGIS Enterprise / ArcGIS Pro.
   - **Preview Merged Output in Browser (MapLibre GL JS)**: Select any existing output folder containing `style.json` & `*.pmtiles` to launch the embedded Range-Request server and preview in Chrome/Edge with zero new disk usage.
   - **Inspect Master MBTiles Status & Ingest History**: View tile counts, zoom range, bounds, Border Shadow Table entries, and full ingest log.

### Disk-Saving Testing Tips
- Test workflows with small `1000K` or `500K` VTPKs (~10 MB, completes in `< 2s`) inside a temporary `test_sandbox/` folder before running multi-GB `5K` datasets.
- You only need to keep `*_master.mbtiles` on your workstation/staging drive if you plan to append new AOIs or replace revised AOIs later. Do **not** upload `*_master.mbtiles` to your web server.

---

## 3. Deploying to Production Web Servers (MapLibre GL JS)

Upload ONLY the web publish directory (`<name>.pmtiles`, `<name>_overview.pmtiles`, `style.json`, `sprites/`, `fonts/`) to:
- **Cloudflare R2 / AWS S3 + CDN** (enable CORS with `AllowedHeaders: ["Range"]`, `ExposeHeaders: ["Content-Length", "Content-Range", "ETag"]`), or
- **Nginx / Caddy** with **HTTP/2** enabled and long-term caching:

```nginx
location /tiles/ {
    alias /var/www/sulawesi/;
    add_header Access-Control-Allow-Origin *;
    add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges, ETag";
    add_header Cache-Control "public, max-age=31536000, immutable";
}
```

In your custom MapLibre GL JS app, register `pmtiles.Protocol()` and configure `maxTileCacheZoomLevels: 20` so the pinned Z6 base (`esri-base`) and `Z0–Z11` overview tiles stay in RAM for smooth two-way zoom transitions:
```js
const protocol = new pmtiles.Protocol();
maplibregl.addProtocol("pmtiles", protocol.tile);

const map = new maplibregl.Map({
  container: "map",
  style: "https://your-domain.com/tiles/style.json",
  maxTileCacheSize: 1024,
  maxTileCacheZoomLevels: 20,
  fadeDuration: 100
});
```

---

## 4. Packaging a New Release (For Maintainers)

1. Update `version` and `changelog` in `qgis_plugin/vtpk_merger_plugin/metadata.txt`, `CHANGELOG.md`, and `README.md`.
2. Build the clean QGIS Plugin Repository ZIP:
   ```bat
   "C:\Program Files\QGIS 3.44.12\apps\Python312\python.exe" scripts\build_zip.py
   ```
   Output: `dist/vtpk_merger_plugin-<version>.zip` (ready to upload to `plugins.qgis.org` and GitHub Releases).
3. Commit and push to GitHub:
   ```bat
   git add .
   git commit -m "Release v1.1.0"
   git tag v1.1.0
   git push origin main --tags
   ```
