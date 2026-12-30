"""Command-line interface for vtpk_merger."""

from __future__ import annotations

import argparse
import os
import sys

from .mbtiles_store import MasterMBTilesStore
from .pipeline import build_web_bundle, ingest_vtpks
from .pmtiles_writer import export_mbtiles_to_pmtiles
from .vtpk_writer import export_mbtiles_to_vtpk


def _cmd_ingest(args: argparse.Namespace) -> int:
    summary, _ = ingest_vtpks(
        inputs=args.inputs,
        master_mbtiles=args.master,
        scale_config_path=args.scale_config,
        workers=args.workers,
        force=args.force,
        replace_aoi=args.replace_aoi,
        aoi_override=args.aoi,
    )
    print(
        f"\nRingkasan Ingest: {summary.processed_files} diproses, {summary.skipped_files} dilewati, "
        f"{summary.tiles_inserted:,} tile baru, {summary.tiles_merged:,} tile perbatasan di-merge "
        f"({summary.elapsed_seconds:.2f}s)."
    )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    stats = export_mbtiles_to_pmtiles(
        mbtiles_path=args.master,
        pmtiles_path=args.output,
        max_zoom_limit=args.max_zoom,
        progress_cb=lambda m: print(m, flush=True),
    )
    print(
        f"\nEkspor PMTiles selesai: {args.output} "
        f"({stats['pmtiles_bytes'] / (1024 * 1024):.2f} MB, "
        f"{stats['addressed_tiles']:,} tiles, {stats['unique_tile_contents']:,} unik)."
    )
    return 0


def _cmd_export_vtpk(args: argparse.Namespace) -> int:
    assets_dir = args.assets_dir
    style_path = os.path.join(assets_dir, "style.json") if assets_dir else None
    sprites_dir = os.path.join(assets_dir, "sprites") if assets_dir else None
    fonts_dir = os.path.join(assets_dir, "fonts") if assets_dir else None
    stats = export_mbtiles_to_vtpk(
        mbtiles_path=args.master,
        vtpk_path=args.output,
        style_path=style_path,
        sprites_dir=sprites_dir,
        fonts_dir=fonts_dir,
        title=args.title,
        max_zoom_limit=args.max_zoom,
        progress_cb=lambda m: print(m, flush=True),
    )
    print(
        f"\nEkspor Esri VTPK selesai: {args.output} "
        f"({stats['vtpk_bytes'] / (1024 * 1024):.2f} MB, "
        f"{stats['total_tiles']:,} tiles, {stats['total_bundles']:,} bundles, "
        f"Z{stats['min_zoom']}-Z{stats['max_zoom']})."
    )
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    build_web_bundle(
        inputs=args.inputs,
        output_dir=args.output_dir,
        name=args.name,
        master_mbtiles=args.master,
        scale_config_path=args.scale_config,
        workers=args.workers,
        force=args.force,
        replace_aoi=args.replace_aoi,
        aoi_override=args.aoi,
        skip_pmtiles=args.skip_pmtiles,
        overview_max_zoom=None if args.no_overview else args.overview_max_zoom,
        export_vtpk=args.export_vtpk,
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    if not os.path.isfile(args.master):
        print(f"File tidak ditemukan: {args.master}", file=sys.stderr)
        return 1
    with MasterMBTilesStore(args.master) as store:
        meta = store.get_metadata()
        min_z, max_z, count = store.refresh_zoom_metadata()
        logs = store.get_ingest_log()

    print(f"Master MBTiles : {os.path.abspath(args.master)}")
    print(f"Ukuran File    : {os.path.getsize(args.master) / (1024 * 1024):.2f} MB")
    print(f"Total Tiles    : {count:,} (Z{min_z}..Z{max_z})")
    print(f"Bounds (WGS84) : {meta.get('bounds', '-')}")
    print(f"Riwayat Ingest : {len(logs)} file")
    for i, item in enumerate(logs, start=1):
        print(
            f"  {i:2d}. {item['file_name']} | {item['scale']} (Z{item['min_zoom']}-Z{item['max_zoom']}) | "
            f"+{item['tiles_inserted']:,} baru, {item['tiles_merged']:,} merged | {item['ingested_at']}"
        )
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="vtpk_merger",
        description="Merge multi-scale & multi-region Esri .vtpk files incrementally into MBTiles & PMTiles for MapLibre GL JS.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_build = sub.add_parser("build", help="Incremental ingest VTPK + merge style/sprites/fonts + export PMTiles.")
    p_build.add_argument("inputs", nargs="+", help="File .vtpk atau folder berisi .vtpk")
    p_build.add_argument("-o", "--output-dir", required=True, help="Folder output (PMTiles, style.json, sprites, fonts)")
    p_build.add_argument("--name", default="basemap", help="Nama dasar output PMTiles (default: basemap)")
    p_build.add_argument("--master", default=None, help="Path file master.mbtiles (default: <output-dir>/<name>_master.mbtiles)")
    p_build.add_argument("--scale-config", default=None, help="JSON custom pemetaan skala -> zoom")
    p_build.add_argument("--workers", type=int, default=None, help="Jumlah CPU worker threads")
    p_build.add_argument("--force", action="store_true", help="Proses ulang VTPK meskipun sudah ada di log")
    p_build.add_argument("--replace-aoi", action="store_true", help="Ganti/update AOI lama secara bersih (menggunakan Border Shadow Table, tanpa duplikasi)")
    p_build.add_argument("--aoi", default=None, help="Override nama AOI secara manual (default: deteksi otomatis dari nama file)")
    p_build.add_argument("--skip-pmtiles", action="store_true", help="Hanya ingest ke master MBTiles & merge assets tanpa ekspor PMTiles")
    p_build.add_argument("--overview-max-zoom", type=int, default=11, help="Max zoom untuk overview PMTiles anti-blank (default: 11)")
    p_build.add_argument("--no-overview", action="store_true", help="Jangan buat file *_overview.pmtiles terpisah")
    p_build.add_argument("--export-vtpk", action="store_true", help="Juga ekspor hasil merge ke 1 file Esri .vtpk (siap upload ArcGIS Portal / Pro)")
    p_build.set_defaults(func=_cmd_build)

    # ingest
    p_ing = sub.add_parser("ingest", help="Ingest/append VTPK ke Master MBTiles saja.")
    p_ing.add_argument("inputs", nargs="+", help="File .vtpk atau folder berisi .vtpk")
    p_ing.add_argument("-m", "--master", required=True, help="Path file master.mbtiles")
    p_ing.add_argument("--scale-config", default=None, help="JSON custom pemetaan skala -> zoom")
    p_ing.add_argument("--workers", type=int, default=None, help="Jumlah CPU worker threads")
    p_ing.add_argument("--force", action="store_true", help="Proses ulang VTPK meskipun sudah ada di log")
    p_ing.add_argument("--replace-aoi", action="store_true", help="Ganti/update AOI lama secara bersih (Border Shadow Table)")
    p_ing.add_argument("--aoi", default=None, help="Override nama AOI secara manual")
    p_ing.set_defaults(func=_cmd_ingest)

    # export
    p_exp = sub.add_parser("export", help="Ekspor Master MBTiles ke PMTiles v3.")
    p_exp.add_argument("-m", "--master", required=True, help="Path file master.mbtiles")
    p_exp.add_argument("-o", "--output", required=True, help="Path file output .pmtiles")
    p_exp.add_argument("--max-zoom", type=int, default=None, help="Batasi zoom maksimum (mis. 11 untuk overview)")
    p_exp.set_defaults(func=_cmd_export)

    # export-vtpk
    p_evtpk = sub.add_parser("export-vtpk", help="Ekspor Master MBTiles + style/sprites/fonts ke 1 file Esri .vtpk (Compact Cache V2).")
    p_evtpk.add_argument("-m", "--master", required=True, help="Path file master.mbtiles")
    p_evtpk.add_argument("-o", "--output", required=True, help="Path file output .vtpk")
    p_evtpk.add_argument("--assets-dir", default=None, help="Folder berisi style.json, sprites/, fonts/ hasil merge (opsional)")
    p_evtpk.add_argument("--title", default=None, help="Judul item di metadata Esri VTPK (default: nama file output)")
    p_evtpk.add_argument("--max-zoom", type=int, default=None, help="Batasi zoom maksimum (opsional)")
    p_evtpk.set_defaults(func=_cmd_export_vtpk)

    # status
    p_st = sub.add_parser("status", help="Lihat status dan riwayat ingest Master MBTiles.")
    p_st.add_argument("-m", "--master", required=True, help="Path file master.mbtiles")
    p_st.set_defaults(func=_cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
