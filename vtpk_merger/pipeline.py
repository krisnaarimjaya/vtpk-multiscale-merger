"""
Multi-CPU parallel orchestration pipeline for VTPK ingestion, incremental merging,
style/asset unification, and PMTiles v3 export.

Designed with clean callback hooks (`log_cb`, `cancel_cb`) so it can be driven
both by CLI and by a QGIS Processing Algorithm (QgsProcessingFeedback).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import os
import time
from typing import Callable, Dict, List, Optional, Tuple
import zipfile

from .config import (
    ScaleRule,
    build_auto_scale_rule,
    detect_aoi_from_filename,
    detect_scale_from_filename,
    discover_vtpk_files,
    load_scale_rules,
)
from .mbtiles_store import MasterMBTilesStore
from .pmtiles_writer import export_mbtiles_to_pmtiles
from .style_merger import merge_fonts, merge_sprites, merge_styles
from .vtpk_reader import BundleRef, extract_bundle_tiles, list_target_bundles, read_vtpk_bounds, read_vtpk_lod_range
from .vtpk_writer import export_mbtiles_to_vtpk

LogCallback = Callable[[str], None]
CancelCallback = Callable[[], bool]
ProgressPctCallback = Callable[[float], None]


def _default_log(msg: str) -> None:
    print(msg, flush=True)


@dataclass
class IngestSummary:
    processed_files: int = 0
    skipped_files: int = 0
    unmatched_files: List[str] = field(default_factory=list)
    tiles_inserted: int = 0
    tiles_merged: int = 0
    tiles_identical: int = 0
    elapsed_seconds: float = 0.0


def _resolve_vtpk_entries(
    inputs: List[str],
    scale_rules: Dict[str, ScaleRule],
    log_cb: LogCallback,
) -> Tuple[List[Tuple[str, ScaleRule]], List[str]]:
    paths = discover_vtpk_files(inputs)
    matched: List[Tuple[str, ScaleRule]] = []
    unmatched: List[str] = []
    for p in paths:
        rule = detect_scale_from_filename(p, scale_rules)
        if rule is None:
            lod_range = read_vtpk_lod_range(p)
            if lod_range is not None:
                rule = build_auto_scale_rule(lod_range[0], lod_range[1])
                log_cb(
                    f"[INFO] Auto-detect LOD dari metadata VTPK: {os.path.basename(p)} -> Z{rule.min_zoom}-Z{rule.max_zoom}"
                )
                matched.append((p, rule))
            else:
                unmatched.append(p)
                log_cb(f"[WARN] Skala & LOD tidak dapat dideteksi, dilewati: {os.path.basename(p)}")
        else:
            matched.append((p, rule))
    # Process coarsest -> finest
    matched.sort(key=lambda item: (item[1].order, item[0]))
    return matched, unmatched


def ingest_vtpks(
    inputs: List[str],
    master_mbtiles: str,
    scale_config_path: Optional[str] = None,
    workers: Optional[int] = None,
    force: bool = False,
    replace_aoi: bool = False,
    aoi_override: Optional[str] = None,
    batch_tiles_limit: int = 8000,
    log_cb: LogCallback = _default_log,
    cancel_cb: Optional[CancelCallback] = None,
    progress_pct_cb: Optional[ProgressPctCallback] = None,
) -> Tuple[IngestSummary, List[Tuple[str, ScaleRule]]]:
    """
    Ingest one or more .vtpk files into `master_mbtiles`.
    - Idempotent: files already recorded in `vtpk_ingest_log` are skipped unless `force=True`.
    - Incremental: colliding tiles at provincial borders are MVT-merged in parallel.
    """
    t0 = time.perf_counter()
    scale_rules = load_scale_rules(scale_config_path)
    entries, unmatched = _resolve_vtpk_entries(inputs, scale_rules, log_cb)
    summary = IngestSummary(unmatched_files=unmatched)

    if not entries:
        log_cb("[WARN] Tidak ada file .vtpk yang cocok ditemukan.")
        return summary, entries

    num_workers = workers or min(os.cpu_count() or 4, 16)
    log_cb(f"[INFO] Master MBTiles: {os.path.abspath(master_mbtiles)}")
    log_cb(f"[INFO] Menggunakan {num_workers} worker threads untuk parsing & MVT merge.")
    # Yield briefly so host GUIs (e.g. QGIS Qt event loop) finish switching to the Log tab cleanly
    time.sleep(0.02)

    with MasterMBTilesStore(master_mbtiles) as store, ThreadPoolExecutor(max_workers=num_workers) as executor:
        for idx, (vtpk_path, rule) in enumerate(entries, start=1):
            if cancel_cb and cancel_cb():
                log_cb("[INFO] Proses dibatalkan oleh pengguna.")
                break

            fname = os.path.basename(vtpk_path)
            fsize = os.path.getsize(vtpk_path)
            aoi_key = (aoi_override.strip().upper() if aoi_override else detect_aoi_from_filename(vtpk_path))

            if not force and not replace_aoi and store.is_vtpk_ingested(fname, fsize, rule.scale, rule.min_zoom, rule.max_zoom):
                log_cb(f"[{idx}/{len(entries)}] SKIP (sudah ter-ingest): {fname} [{rule.scale} | AOI: {aoi_key}]")
                summary.skipped_files += 1
                if progress_pct_cb:
                    progress_pct_cb((idx / len(entries)) * 100.0)
                continue

            if replace_aoi:
                del_int, reb_brd = store.remove_aoi_zoom_range(aoi_key, rule.min_zoom, rule.max_zoom, executor=executor)
                if del_int > 0 or reb_brd > 0:
                    log_cb(
                        f"    [REPLACE-AOI] Membersihkan AOI lama '{aoi_key}' (Z{rule.min_zoom}-Z{rule.max_zoom}): "
                        f"{del_int:,} tile interior dihapus, {reb_brd:,} tile perbatasan direstorasi."
                    )

            ft0 = time.perf_counter()
            bundles: List[BundleRef] = list_target_bundles(vtpk_path, rule.min_zoom, rule.max_zoom)
            log_cb(
                f"[{idx}/{len(entries)}] INGEST: {fname} | AOI: {aoi_key} | Skala {rule.scale} -> Z{rule.min_zoom}-Z{rule.max_zoom} "
                f"({len(bundles)} bundles)"
            )

            bounds = read_vtpk_bounds(vtpk_path)
            if bounds:
                store.update_bounds(bounds)

            file_inserted = 0
            file_merged = 0
            file_identical = 0

            # Read bundle bytes sequentially from ZIP (fast I/O), parse & MVT-merge in parallel
            pending_tiles: List[Tuple[int, int, int, bytes]] = []
            chunk_bundles = max(4, min(num_workers, 8))
            total_bundles = len(bundles)

            with zipfile.ZipFile(vtpk_path, "r") as zf:
                for b_start in range(0, total_bundles, chunk_bundles):
                    if cancel_cb and cancel_cb():
                        break
                    sub_refs = bundles[b_start : b_start + chunk_bundles]
                    raw_pairs = [(zf.read(ref.entry_name), ref) for ref in sub_refs]
                    futs = [
                        executor.submit(extract_bundle_tiles, data, ref.z, ref.base_row, ref.base_col)
                        for data, ref in raw_pairs
                    ]
                    for fut in futs:
                        pending_tiles.extend(fut.result())

                    if len(pending_tiles) >= batch_tiles_limit:
                        st = store.upsert_xyz_tiles_batch(pending_tiles, executor=executor, aoi_key=aoi_key)
                        file_inserted += st.inserted
                        file_merged += st.merged
                        file_identical += st.skipped_identical
                        pending_tiles.clear()

                    done_b = min(b_start + len(sub_refs), total_bundles)
                    if progress_pct_cb and total_bundles > 0:
                        file_frac = done_b / total_bundles
                        overall_pct = (((idx - 1) + file_frac) / len(entries)) * 100.0
                        progress_pct_cb(overall_pct)
                    if total_bundles >= 8:
                        pct = (done_b / total_bundles) * 100.0
                        elapsed = time.perf_counter() - ft0
                        log_cb(
                            f"    ... bundle {done_b}/{total_bundles} ({pct:5.1f}%) | "
                            f"baru: {file_inserted:,} | merged: {file_merged:,} | {elapsed:.1f}s"
                        )
                    # Brief GIL yield between bundle chunks so QGIS GUI & progress bar stay responsive
                    time.sleep(0.005)

            if pending_tiles:
                st = store.upsert_xyz_tiles_batch(pending_tiles, executor=executor, aoi_key=aoi_key)
                file_inserted += st.inserted
                file_merged += st.merged
                file_identical += st.skipped_identical
                pending_tiles.clear()

            store.record_vtpk_ingested(
                fname, fsize, rule.scale, rule.min_zoom, rule.max_zoom, file_inserted, file_merged, aoi_key=aoi_key
            )
            summary.processed_files += 1
            summary.tiles_inserted += file_inserted
            summary.tiles_merged += file_merged
            summary.tiles_identical += file_identical

            dt = time.perf_counter() - ft0
            log_cb(
                f"    -> Selesai dalam {dt:.2f}s | baru: {file_inserted:,} | "
                f"border MVT-merged: {file_merged:,} | identik: {file_identical:,}"
            )
            if progress_pct_cb:
                progress_pct_cb((idx / len(entries)) * 100.0)

        min_z, max_z, total = store.refresh_zoom_metadata()
        log_cb(f"[INFO] Total tile di Master MBTiles: {total:,} (Z{min_z}..Z{max_z})")

    summary.elapsed_seconds = time.perf_counter() - t0
    return summary, entries


def build_web_bundle(
    inputs: List[str],
    output_dir: str,
    name: str = "basemap",
    master_mbtiles: Optional[str] = None,
    scale_config_path: Optional[str] = None,
    workers: Optional[int] = None,
    force: bool = False,
    replace_aoi: bool = False,
    aoi_override: Optional[str] = None,
    skip_pmtiles: bool = False,
    overview_max_zoom: Optional[int] = 11,
    export_vtpk: bool = False,
    log_cb: LogCallback = _default_log,
    cancel_cb: Optional[CancelCallback] = None,
    progress_pct_cb: Optional[ProgressPctCallback] = None,
) -> Dict:
    """
    End-to-end incremental build:
    1. Ingest new VTPKs into master MBTiles (with MVT border merging & Border Shadow Table).
    2. Merge consolidated style.json (with optional overview PMTiles routing), style_esri.json, sprites, and fonts.
    3. Export master MBTiles -> `<output_dir>/<name>.pmtiles` and `<name>_overview.pmtiles`.
    4. Optionally export merged Esri `<output_dir>/<name>.vtpk` (Compact Cache V2 for ArcGIS Portal / Pro).
    """
    os.makedirs(output_dir, exist_ok=True)
    mbtiles_path = master_mbtiles or os.path.join(output_dir, f"{name}_master.mbtiles")
    pmtiles_filename = f"{name}.pmtiles"
    pmtiles_path = os.path.join(output_dir, pmtiles_filename)
    overview_filename = f"{name}_overview.pmtiles" if overview_max_zoom is not None else None
    overview_path = os.path.join(output_dir, overview_filename) if overview_filename else None
    vtpk_out_path = os.path.join(output_dir, f"{name}.vtpk") if export_vtpk else None

    # Allocate 0..100% progress bands dynamically based on active stages
    ingest_end = 55.0 if (not skip_pmtiles or export_vtpk) else 90.0
    assets_end = ingest_end + 5.0 if (not skip_pmtiles or export_vtpk) else 100.0
    pmtiles_end = 80.0 if (not skip_pmtiles and export_vtpk) else (100.0 if not skip_pmtiles else assets_end)

    def _emit_pct(pct: float) -> None:
        if progress_pct_cb:
            progress_pct_cb(max(0.0, min(100.0, pct)))

    _emit_pct(1.0)
    summary, entries = ingest_vtpks(
        inputs=inputs,
        master_mbtiles=mbtiles_path,
        scale_config_path=scale_config_path,
        workers=workers,
        force=force,
        replace_aoi=replace_aoi,
        aoi_override=aoi_override,
        log_cb=log_cb,
        cancel_cb=cancel_cb,
        progress_pct_cb=lambda p: _emit_pct((p / 100.0) * ingest_end),
    )

    if cancel_cb and cancel_cb():
        return {"cancelled": True}

    _emit_pct(ingest_end)

    # Read bounds from master store for style center
    bounds = None
    with MasterMBTilesStore(mbtiles_path) as store:
        meta = store.get_metadata()
        if "bounds" in meta:
            try:
                p = [float(v) for v in meta["bounds"].split(",")]
                if len(p) == 4:
                    bounds = (p[0], p[1], p[2], p[3])
            except ValueError:
                pass

    vtpk_paths = [p for p, _ in entries]
    log_cb("[INFO] Menggabungkan style.json (teroptimasi), sprites (1x & 2x), dan font glyphs...")
    style_path, vector_layers = merge_styles(
        vtpk_entries=entries,
        output_dir=output_dir,
        pmtiles_filename=pmtiles_filename,
        overview_pmtiles_filename=overview_filename,
        overview_max_zoom=overview_max_zoom or 11,
        bounds=bounds,
    )
    sprite_counts = merge_sprites(vtpk_paths, output_dir)
    fonts_copied = merge_fonts(vtpk_paths, output_dir)
    log_cb(
        f"    -> Style: {style_path} | Sprites: {sprite_counts} | Font PBF baru disalin: {fonts_copied}"
    )
    _emit_pct(assets_end)

    pmtiles_stats = None
    overview_stats = None
    if not skip_pmtiles:
        if overview_path and overview_max_zoom is not None:
            log_cb(f"[INFO] Mengekspor Overview PMTiles (Z0-Z{overview_max_zoom}) -> {overview_path} ...")
            overview_stats = export_mbtiles_to_pmtiles(
                mbtiles_path=mbtiles_path,
                pmtiles_path=overview_path,
                vector_layers=vector_layers,
                max_zoom_limit=overview_max_zoom,
            )
            ov_mb = overview_stats["pmtiles_bytes"] / (1024 * 1024)
            log_cb(
                f"    -> Overview PMTiles selesai | {overview_stats['addressed_tiles']:,} tiles | {ov_mb:.2f} MB"
            )
            _emit_pct(assets_end + (pmtiles_end - assets_end) * 0.25)

        log_cb(f"[INFO] Mengekspor PMTiles v3 -> {pmtiles_path} ...")
        pt0 = time.perf_counter()
        pmtiles_stats = export_mbtiles_to_pmtiles(
            mbtiles_path=mbtiles_path,
            pmtiles_path=pmtiles_path,
            vector_layers=vector_layers,
            progress_cb=log_cb,
        )
        pdt = time.perf_counter() - pt0
        size_mb = pmtiles_stats["pmtiles_bytes"] / (1024 * 1024)
        log_cb(
            f"[DONE] PMTiles selesai dalam {pdt:.2f}s | {pmtiles_stats['addressed_tiles']:,} tiles "
            f"({pmtiles_stats['unique_tile_contents']:,} unik) | {size_mb:.2f} MB"
        )
        _emit_pct(pmtiles_end)

    vtpk_stats = None
    if export_vtpk and vtpk_out_path and not (cancel_cb and cancel_cb()):
        log_cb(f"[INFO] Mengekspor Esri VTPK (Compact Cache V2) -> {vtpk_out_path} ...")
        vt0 = time.perf_counter()
        vtpk_stats = export_mbtiles_to_vtpk(
            mbtiles_path=mbtiles_path,
            vtpk_path=vtpk_out_path,
            style_path=style_path,
            sprites_dir=os.path.join(output_dir, "sprites"),
            fonts_dir=os.path.join(output_dir, "fonts"),
            title=name,
            progress_cb=log_cb,
            progress_pct_cb=lambda p: _emit_pct(pmtiles_end + (p / 100.0) * (100.0 - pmtiles_end)),
            cancel_cb=cancel_cb,
        )
        if not vtpk_stats.get("cancelled"):
            vdt = time.perf_counter() - vt0
            v_mb = vtpk_stats["vtpk_bytes"] / (1024 * 1024)
            log_cb(
                f"[DONE] Esri VTPK selesai dalam {vdt:.2f}s | {vtpk_stats['total_tiles']:,} tiles "
                f"({vtpk_stats['total_bundles']:,} bundles, Z{vtpk_stats['min_zoom']}-Z{vtpk_stats['max_zoom']}) | {v_mb:.2f} MB"
            )
    _emit_pct(100.0)

    return {
        "master_mbtiles": mbtiles_path,
        "pmtiles_path": pmtiles_path if not skip_pmtiles else None,
        "overview_pmtiles_path": overview_path if not skip_pmtiles else None,
        "vtpk_path": vtpk_out_path if export_vtpk else None,
        "style_path": style_path,
        "ingest": summary,
        "pmtiles": pmtiles_stats,
        "overview_pmtiles": overview_stats,
        "vtpk": vtpk_stats,
    }
