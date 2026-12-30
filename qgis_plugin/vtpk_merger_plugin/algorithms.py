"""QGIS Processing Algorithms wrapping the vtpk_merger Core Engine."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, List, Optional

from qgis.PyQt.QtGui import QImage
from qgis.core import (
    QgsMapBoxGlStyleConversionContext,
    QgsMapBoxGlStyleConverter,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFile,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsProject,
    QgsVectorTileLayer,
)

from .preview_server import PREVIEW_SERVER
from .vtpk_merger.mbtiles_store import MasterMBTilesStore
from .vtpk_merger.pipeline import build_web_bundle
from .vtpk_merger.pmtiles_writer import export_mbtiles_to_pmtiles
from .vtpk_merger.vtpk_writer import export_mbtiles_to_vtpk


def _apply_mapbox_style_to_layer(
    layer: QgsVectorTileLayer,
    output_dir: Optional[str],
    feedback=None,
) -> bool:
    """
    Convert merged Esri/Mapbox GL style (`style_esri.json` or `style.json`) + local sprites
    into native QGIS Vector Tile symbology & labeling via QgsMapBoxGlStyleConverter.
    """
    if not output_dir or not os.path.isdir(output_dir):
        return False

    style_candidates = [
        os.path.join(output_dir, "style_esri.json"),
        os.path.join(output_dir, "style.json"),
    ]
    style_path = next((p for p in style_candidates if os.path.isfile(p)), None)
    if not style_path:
        return False

    try:
        with open(style_path, "r", encoding="utf-8") as f:
            style_dict = json.load(f)

        ctx = QgsMapBoxGlStyleConversionContext()
        ctx.setLayerId(layer.id())

        # Load local sprite atlas (prefer 1x sprite.png/json; fallback to @2x)
        sprites_dir = os.path.join(output_dir, "sprites")
        for suffix in ("", "@2x"):
            s_png = os.path.join(sprites_dir, f"sprite{suffix}.png")
            s_json = os.path.join(sprites_dir, f"sprite{suffix}.json")
            if os.path.isfile(s_png) and os.path.isfile(s_json):
                img = QImage(s_png)
                if not img.isNull():
                    with open(s_json, "r", encoding="utf-8") as sf:
                        sprite_defs = json.load(sf)
                    ctx.setSprites(img, sprite_defs)
                    break

        converter = QgsMapBoxGlStyleConverter()
        res = converter.convert(style_dict, ctx)
        if res == QgsMapBoxGlStyleConverter.Success:
            if converter.renderer() is not None:
                layer.setRenderer(converter.renderer())
            if converter.labeling() is not None:
                layer.setLabeling(converter.labeling())
            layer.triggerRepaint()
            return True
        elif feedback:
            feedback.pushWarning(f"[QGIS] Gagal konversi style otomatis: {converter.errorMessage()}")
    except Exception as exc:
        if feedback:
            feedback.pushWarning(f"[QGIS] Peringatan saat menerapkan style kartografi: {exc}")
    return False


def _load_mbtiles_to_qgis(
    mbtiles_path: str,
    layer_name: str,
    output_dir: Optional[str] = None,
    feedback=None,
) -> bool:
    """Safely load an MBTiles vector tile layer into QGIS with cartographic style applied (main thread)."""
    if not mbtiles_path or not os.path.isfile(mbtiles_path):
        return False
    norm_path = mbtiles_path.replace("\\", "/")
    uri = f"type=mbtiles&url={norm_path}"
    layer = QgsVectorTileLayer(uri, layer_name)
    if layer.isValid():
        styled = _apply_mapbox_style_to_layer(layer, output_dir, feedback=feedback)
        if styled:
            # Save sidecar .qml alongside .mbtiles so reopening the MBTiles later keeps its cartography
            qml_path = os.path.splitext(mbtiles_path)[0] + ".qml"
            try:
                layer.saveNamedStyle(qml_path)
            except Exception:
                pass
        QgsProject.instance().addMapLayer(layer)
        return True
    return False


class VtpkBuildAlgorithm(QgsProcessingAlgorithm):
    INPUT_VTPKS = "INPUT_VTPKS"
    OUTPUT_DIR = "OUTPUT_DIR"
    BASE_NAME = "BASE_NAME"
    MASTER_MBTILES = "MASTER_MBTILES"
    INGEST_MODE = "INGEST_MODE"
    AOI_OVERRIDE = "AOI_OVERRIDE"
    EXPORT_PMTILES = "EXPORT_PMTILES"
    EXPORT_OVERVIEW = "EXPORT_OVERVIEW"
    OVERVIEW_MAX_ZOOM = "OVERVIEW_MAX_ZOOM"
    EXPORT_VTPK = "EXPORT_VTPK"
    WORKERS = "WORKERS"
    LOAD_TO_QGIS = "LOAD_TO_QGIS"
    OPEN_BROWSER = "OPEN_BROWSER"

    def name(self) -> str:
        return "build"

    def displayName(self) -> str:
        return "Merge / Update VTPK to PMTiles & MBTiles"

    def group(self) -> str:
        return "VTPK Merger"

    def groupId(self) -> str:
        return "vtpk_merger_group"

    def shortHelpString(self) -> str:
        return (
            "Menggabungkan satu atau beberapa file Esri .vtpk (atau folder berisi .vtpk) lintas skala dan lintas wilayah (AOI) "
            "secara inkremental ke dalam Master MBTiles (dengan Border Shadow Table) lalu mengekspor paket web "
            "PMTiles v3 + Overview PMTiles (Z0–Z11) + consolidated style.json + sprites + fonts, "
            "serta opsional mengekspor kembali ke 1 file Esri .vtpk siap upload ArcGIS Portal / Pro.\n\n"
            "Cara memilih input:\n"
            "- Klik tombol '...' pada 'Input .vtpk File(s) or Folder(s)' -> gunakan 'Add File(s)...' untuk memilih 1 atau beberapa file .vtpk, "
            "atau 'Add Directory...' untuk memilih satu folder sekaligus.\n"
            "- Anda juga bisa menaruh Master MBTiles di folder staging terpisah agar folder Output bersih berisi file web saja."
        )

    def createInstance(self):
        return VtpkBuildAlgorithm()

    def initAlgorithm(self, config=None) -> None:
        self.addParameter(
            QgsProcessingParameterMultipleLayers(
                self.INPUT_VTPKS,
                "Input .vtpk File(s) or Folder(s) (Add File(s) or Add Directory)",
                layerType=QgsProcessing.TypeFile,
            )
        )
        self.addParameter(
            QgsProcessingParameterFolderDestination(
                self.OUTPUT_DIR,
                "Output Web Directory (PMTiles, style.json, sprites, fonts)",
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.BASE_NAME,
                "Output Base Name (e.g. sulawesi)",
                defaultValue="basemap",
            )
        )
        self.addParameter(
            QgsProcessingParameterFile(
                self.MASTER_MBTILES,
                "Existing/Custom Master Staging MBTiles Path (optional — defaults to <output>/<name>_master.mbtiles)",
                behavior=QgsProcessingParameterFile.File,
                fileFilter="MBTiles (*.mbtiles)",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.INGEST_MODE,
                "Ingest / Update Mode",
                options=[
                    "Append / Incremental (Skip already ingested VTPKs)",
                    "Replace / Update Existing AOI (Clean Border Shadow Table)",
                    "Force Re-ingest (Re-merge all input VTPKs)",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.AOI_OVERRIDE,
                "AOI / Region Name Override (optional — auto-detected from filename if empty)",
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.EXPORT_PMTILES,
                "Export PMTiles v3 for Web (uncheck to build MBTiles only)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.EXPORT_OVERVIEW,
                "Generate Split Overview PMTiles (Z0–Z11 lightweight overview archive)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.OVERVIEW_MAX_ZOOM,
                "Overview PMTiles Max Zoom",
                type=QgsProcessingParameterNumber.Integer,
                defaultValue=11,
                minValue=4,
                maxValue=14,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.EXPORT_VTPK,
                "Export Merged Esri VTPK (.vtpk for ArcGIS Portal / ArcGIS Pro)",
                defaultValue=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.WORKERS,
                "CPU Worker Threads (4 recommended in QGIS GUI to keep UI responsive)",
                type=QgsProcessingParameterNumber.Integer,
                defaultValue=min(os.cpu_count() or 4, 4),
                minValue=1,
                maxValue=32,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.LOAD_TO_QGIS,
                "Auto-load Master MBTiles layer into QGIS Canvas",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.OPEN_BROWSER,
                "Auto-open MapLibre GL JS Preview in Browser (embedded Range server)",
                defaultValue=True,
            )
        )

    def processAlgorithm(self, parameters: Dict[str, Any], context, feedback):
        inputs: List[str] = [
            p.strip()
            for p in self.parameterAsFileList(parameters, self.INPUT_VTPKS, context)
            if p and p.strip()
        ]
        if not inputs:
            raise QgsProcessingException("Harap pilih minimal 1 file .vtpk atau 1 folder berisi file .vtpk.")

        output_dir = self.parameterAsString(parameters, self.OUTPUT_DIR, context).strip()
        base_name = self.parameterAsString(parameters, self.BASE_NAME, context).strip() or "basemap"
        master_mbtiles = self.parameterAsString(parameters, self.MASTER_MBTILES, context).strip() or None
        mode = self.parameterAsEnum(parameters, self.INGEST_MODE, context)
        aoi_override = self.parameterAsString(parameters, self.AOI_OVERRIDE, context).strip() or None
        export_pmtiles = self.parameterAsBool(parameters, self.EXPORT_PMTILES, context)
        export_overview = self.parameterAsBool(parameters, self.EXPORT_OVERVIEW, context)
        overview_max_z = self.parameterAsInt(parameters, self.OVERVIEW_MAX_ZOOM, context)
        export_vtpk = self.parameterAsBool(parameters, self.EXPORT_VTPK, context)
        workers = self.parameterAsInt(parameters, self.WORKERS, context)

        self._load_to_qgis = self.parameterAsBool(parameters, self.LOAD_TO_QGIS, context)
        self._open_browser = self.parameterAsBool(parameters, self.OPEN_BROWSER, context)
        self._base_name = base_name
        self._output_dir = output_dir

        result = build_web_bundle(
            inputs=inputs,
            output_dir=output_dir,
            name=base_name,
            master_mbtiles=master_mbtiles,
            workers=workers,
            force=(mode == 2),
            replace_aoi=(mode == 1),
            aoi_override=aoi_override,
            skip_pmtiles=not export_pmtiles,
            overview_max_zoom=(overview_max_z if (export_pmtiles and export_overview) else None),
            export_vtpk=export_vtpk,
            log_cb=lambda msg: feedback.pushInfo(msg),
            cancel_cb=lambda: feedback.isCanceled(),
            progress_pct_cb=lambda pct: feedback.setProgress(int(pct)),
        )

        self._result = result
        return {
            self.OUTPUT_DIR: output_dir,
            "MASTER_MBTILES_OUT": result.get("master_mbtiles") or "",
            "PMTILES_OUT": result.get("pmtiles_path") or "",
            "OVERVIEW_PMTILES_OUT": result.get("overview_pmtiles_path") or "",
            "VTPK_OUT": result.get("vtpk_path") or "",
            "STYLE_OUT": result.get("style_path") or "",
        }

    def postProcessAlgorithm(self, context, feedback):
        res = getattr(self, "_result", None) or {}
        if res.get("cancelled"):
            return {}

        if getattr(self, "_load_to_qgis", False) and res.get("master_mbtiles"):
            ok = _load_mbtiles_to_qgis(
                res["master_mbtiles"],
                f"{self._base_name} (MBTiles)",
                output_dir=self._output_dir,
                feedback=feedback,
            )
            if ok:
                feedback.pushInfo(f"[QGIS] Layer + kartografi style berhasil dimuat ke Canvas: {res['master_mbtiles']}")

        if getattr(self, "_open_browser", False) and res.get("pmtiles_path"):
            viewer_dir = os.path.join(os.path.dirname(__file__), "viewer")
            url = PREVIEW_SERVER.start_and_open(self._output_dir, viewer_dir, open_browser=True)
            feedback.pushInfo(f"[PREVIEW] MapLibre GL JS Viewer dibuka di browser: {url}")

        return {}


class VtpkExportPmtilesAlgorithm(QgsProcessingAlgorithm):
    MASTER_MBTILES = "MASTER_MBTILES"
    OUTPUT_PMTILES = "OUTPUT_PMTILES"
    MAX_ZOOM = "MAX_ZOOM"

    def name(self) -> str:
        return "export"

    def displayName(self) -> str:
        return "Export PMTiles v3 from Master MBTiles"

    def group(self) -> str:
        return "VTPK Merger"

    def groupId(self) -> str:
        return "vtpk_merger_group"

    def shortHelpString(self) -> str:
        return (
            "Mengekspor file Master MBTiles (SQLite) menjadi 1 file PMTiles v3 (Hilbert-sorted & deduplicated). "
            "Isi 'Max Zoom Limit' = 11 jika ingin mengekspor file overview ringan (Z0–Z11), atau biarkan -1 untuk semua zoom."
        )

    def createInstance(self):
        return VtpkExportPmtilesAlgorithm()

    def initAlgorithm(self, config=None) -> None:
        self.addParameter(
            QgsProcessingParameterFile(
                self.MASTER_MBTILES,
                "Master MBTiles File",
                behavior=QgsProcessingParameterFile.File,
                fileFilter="MBTiles (*.mbtiles)",
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.OUTPUT_PMTILES,
                "Output PMTiles File",
                fileFilter="PMTiles (*.pmtiles)",
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.MAX_ZOOM,
                "Max Zoom Limit (-1 for all zooms, e.g. 11 for overview)",
                type=QgsProcessingParameterNumber.Integer,
                defaultValue=-1,
                minValue=-1,
                maxValue=22,
            )
        )

    def processAlgorithm(self, parameters: Dict[str, Any], context, feedback):
        mbtiles = self.parameterAsString(parameters, self.MASTER_MBTILES, context)
        out_pmtiles = self.parameterAsString(parameters, self.OUTPUT_PMTILES, context)
        max_z = self.parameterAsInt(parameters, self.MAX_ZOOM, context)

        stats = export_mbtiles_to_pmtiles(
            mbtiles_path=mbtiles,
            pmtiles_path=out_pmtiles,
            max_zoom_limit=(None if max_z < 0 else max_z),
            progress_cb=lambda msg: feedback.pushInfo(msg),
        )
        feedback.pushInfo(
            f"[DONE] PMTiles selesai: {out_pmtiles} "
            f"({stats['pmtiles_bytes'] / (1024 * 1024):.2f} MB, {stats['addressed_tiles']:,} tiles)"
        )
        return {self.OUTPUT_PMTILES: out_pmtiles}


class VtpkPreviewBrowserAlgorithm(QgsProcessingAlgorithm):
    OUTPUT_DIR = "OUTPUT_DIR"

    def name(self) -> str:
        return "preview"

    def displayName(self) -> str:
        return "Preview Merged Output in Browser (MapLibre GL JS)"

    def group(self) -> str:
        return "VTPK Merger"

    def groupId(self) -> str:
        return "vtpk_merger_group"

    def shortHelpString(self) -> str:
        return (
            "Menjalankan server HTTP Range-Request lokal di dalam QGIS (tanpa perlu terminal) "
            "dan langsung membuka viewer MapLibre GL JS di browser untuk folder output yang sudah ada "
            "(berisi style.json, *.pmtiles, sprites/, fonts/). Tidak membuat file baru di disk."
        )

    def createInstance(self):
        return VtpkPreviewBrowserAlgorithm()

    def initAlgorithm(self, config=None) -> None:
        self.addParameter(
            QgsProcessingParameterFile(
                self.OUTPUT_DIR,
                "Output Folder (containing style.json & *.pmtiles)",
                behavior=QgsProcessingParameterFile.Folder,
            )
        )

    def processAlgorithm(self, parameters: Dict[str, Any], context, feedback):
        out_dir = self.parameterAsString(parameters, self.OUTPUT_DIR, context).strip()
        if not os.path.isfile(os.path.join(out_dir, "style.json")):
            raise QgsProcessingException(f"File style.json tidak ditemukan di folder: {out_dir}")
        viewer_dir = os.path.join(os.path.dirname(__file__), "viewer")
        url = PREVIEW_SERVER.start_and_open(out_dir, viewer_dir, open_browser=True)
        feedback.pushInfo(f"[PREVIEW] MapLibre GL JS Viewer aktif di: {url}")
        return {"PREVIEW_URL": url}


class VtpkStatusAlgorithm(QgsProcessingAlgorithm):
    MASTER_MBTILES = "MASTER_MBTILES"

    def name(self) -> str:
        return "status"

    def displayName(self) -> str:
        return "Inspect Master MBTiles Status & Ingest History"

    def group(self) -> str:
        return "VTPK Merger"

    def groupId(self) -> str:
        return "vtpk_merger_group"

    def shortHelpString(self) -> str:
        return "Menampilkan statistik, rentang zoom, bounds, Border Shadow Table, dan riwayat ingest VTPK dari file Master MBTiles."

    def createInstance(self):
        return VtpkStatusAlgorithm()

    def initAlgorithm(self, config=None) -> None:
        self.addParameter(
            QgsProcessingParameterFile(
                self.MASTER_MBTILES,
                "Master MBTiles File",
                behavior=QgsProcessingParameterFile.File,
                fileFilter="MBTiles (*.mbtiles)",
            )
        )

    def processAlgorithm(self, parameters: Dict[str, Any], context, feedback):
        mbtiles = self.parameterAsString(parameters, self.MASTER_MBTILES, context)
        if not os.path.isfile(mbtiles):
            raise QgsProcessingException(f"File tidak ditemukan: {mbtiles}")

        with MasterMBTilesStore(mbtiles) as store:
            meta = store.get_metadata()
            min_z, max_z, count = store.refresh_zoom_metadata()
            logs = store.get_ingest_log()

        conn = sqlite3.connect(mbtiles)
        try:
            shadow_cnt = conn.execute("SELECT COUNT(*) FROM border_source_tiles;").fetchone()[0]
        except Exception:
            shadow_cnt = 0
        finally:
            conn.close()

        size_mb = os.path.getsize(mbtiles) / (1024 * 1024)
        feedback.pushInfo(f"=== Master MBTiles Status ===")
        feedback.pushInfo(f"File             : {os.path.abspath(mbtiles)}")
        feedback.pushInfo(f"Ukuran           : {size_mb:.2f} MB")
        feedback.pushInfo(f"Total Tiles      : {count:,} (Z{min_z}..Z{max_z})")
        feedback.pushInfo(f"Bounds (WGS84)   : {meta.get('bounds', '-')}")
        feedback.pushInfo(f"Border Shadow    : {shadow_cnt:,} source entries")
        feedback.pushInfo(f"Riwayat Ingest   : {len(logs)} file")
        for i, item in enumerate(logs, start=1):
            feedback.pushInfo(
                f"  {i:2d}. {item['file_name']} | {item['scale']} (Z{item['min_zoom']}-Z{item['max_zoom']}) | "
                f"+{item['tiles_inserted']:,} baru, {item['tiles_merged']:,} merged | {item['ingested_at']}"
            )
        return {"TOTAL_TILES": count, "INGESTED_FILES": len(logs)}


class VtpkExportVtpkAlgorithm(QgsProcessingAlgorithm):
    MASTER_MBTILES = "MASTER_MBTILES"
    ASSETS_DIR = "ASSETS_DIR"
    OUTPUT_VTPK = "OUTPUT_VTPK"
    TITLE = "TITLE"
    MAX_ZOOM = "MAX_ZOOM"

    def name(self) -> str:
        return "export_vtpk"

    def displayName(self) -> str:
        return "Export Esri VTPK (.vtpk) from Master MBTiles"

    def group(self) -> str:
        return "VTPK Merger"

    def groupId(self) -> str:
        return "vtpk_merger_group"

    def shortHelpString(self) -> str:
        return (
            "Mengekspor Master MBTiles (SQLite) beserta style.json, sprites, dan fonts hasil merge menjadi "
            "1 file Esri Vector Tile Package (.vtpk, Compact Cache V2) yang siap diunggah ke ArcGIS Portal / ArcGIS Enterprise atau dibuka di ArcGIS Pro."
        )

    def createInstance(self):
        return VtpkExportVtpkAlgorithm()

    def initAlgorithm(self, config=None) -> None:
        self.addParameter(
            QgsProcessingParameterFile(
                self.MASTER_MBTILES,
                "Master MBTiles File",
                behavior=QgsProcessingParameterFile.File,
                fileFilter="MBTiles (*.mbtiles)",
            )
        )
        self.addParameter(
            QgsProcessingParameterFile(
                self.ASSETS_DIR,
                "Merged Output Folder containing style.json, sprites/, fonts/ (optional — auto-detected from output folder if empty)",
                behavior=QgsProcessingParameterFile.Folder,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.OUTPUT_VTPK,
                "Output Esri VTPK File (.vtpk)",
                fileFilter="Esri Vector Tile Package (*.vtpk)",
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.TITLE,
                "Package Title in ArcGIS Metadata (optional)",
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.MAX_ZOOM,
                "Max Zoom Limit (-1 for all zooms)",
                type=QgsProcessingParameterNumber.Integer,
                defaultValue=-1,
                minValue=-1,
                maxValue=22,
            )
        )

    def processAlgorithm(self, parameters: Dict[str, Any], context, feedback):
        mbtiles = self.parameterAsString(parameters, self.MASTER_MBTILES, context).strip()
        assets_dir = self.parameterAsString(parameters, self.ASSETS_DIR, context).strip() or None
        out_vtpk = self.parameterAsString(parameters, self.OUTPUT_VTPK, context).strip()
        title = self.parameterAsString(parameters, self.TITLE, context).strip() or None
        max_z = self.parameterAsInt(parameters, self.MAX_ZOOM, context)

        style_path = os.path.join(assets_dir, "style.json") if assets_dir else None
        sprites_dir = os.path.join(assets_dir, "sprites") if assets_dir else None
        fonts_dir = os.path.join(assets_dir, "fonts") if assets_dir else None

        stats = export_mbtiles_to_vtpk(
            mbtiles_path=mbtiles,
            vtpk_path=out_vtpk,
            style_path=style_path,
            sprites_dir=sprites_dir,
            fonts_dir=fonts_dir,
            title=title,
            max_zoom_limit=(None if max_z < 0 else max_z),
            progress_cb=lambda m: feedback.pushInfo(m),
            progress_pct_cb=lambda pct: feedback.setProgress(int(pct)),
            cancel_cb=lambda: feedback.isCanceled(),
        )
        if stats.get("cancelled"):
            feedback.pushInfo("[INFO] Ekspor VTPK dibatalkan oleh pengguna.")
            return {}
        size_mb = stats["vtpk_bytes"] / (1024 * 1024)
        feedback.pushInfo(
            f"[DONE] Esri VTPK selesai: {out_vtpk} ({size_mb:.2f} MB, "
            f"{stats['total_tiles']:,} tiles, {stats['total_bundles']:,} bundles, "
            f"Z{stats['min_zoom']}-Z{stats['max_zoom']})"
        )
        return {self.OUTPUT_VTPK: out_vtpk}
