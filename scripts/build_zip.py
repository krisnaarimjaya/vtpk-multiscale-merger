"""
scripts/build_zip.py
Builds a clean, QGIS-Plugin-Repository-ready ZIP package:
  dist/vtpk_merger_plugin-<version>.zip
containing ONLY the 'vtpk_merger_plugin/' root folder (bundled with vtpk_merger/,
viewer/index.html, icon.svg, metadata.txt, and LICENSE — no __pycache__, tests, or data).
"""

from __future__ import annotations

import configparser
import os
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_SRC = os.path.join(REPO_ROOT, "qgis_plugin", "vtpk_merger_plugin")
CORE_SRC = os.path.join(REPO_ROOT, "vtpk_merger")
VIEWER_HTML = os.path.join(REPO_ROOT, "viewer", "index.html")
LICENSE_FILE = os.path.join(REPO_ROOT, "LICENSE")
DIST_DIR = os.path.join(REPO_ROOT, "dist")

PLUGIN_ROOT_NAME = "vtpk_merger_plugin"
EXCLUDED_DIRS = {"__pycache__", ".git", "tests", ".pytest_cache"}
EXCLUDED_EXTS = {".pyc", ".pyo", ".pyd", ".log", ".bak"}


def read_plugin_version() -> str:
    meta_path = os.path.join(PLUGIN_SRC, "metadata.txt")
    cp = configparser.ConfigParser()
    cp.read(meta_path, encoding="utf-8")
    return cp.get("general", "version", fallback="0.0.0").strip()


def _add_dir_to_zip(zf: zipfile.ZipFile, src_dir: str, arc_prefix: str) -> int:
    count = 0
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith("."))
        for fn in sorted(files):
            if any(fn.lower().endswith(ext) for ext in EXCLUDED_EXTS):
                continue
            full_path = os.path.join(root, fn)
            rel = os.path.relpath(full_path, src_dir).replace("\\", "/")
            arc_name = f"{arc_prefix}/{rel}"
            zf.write(full_path, arc_name)
            count += 1
    return count


def build_zip() -> str:
    version = read_plugin_version()
    os.makedirs(DIST_DIR, exist_ok=True)
    zip_name = f"{PLUGIN_ROOT_NAME}-{version}.zip"
    zip_path = os.path.join(DIST_DIR, zip_name)

    file_count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        file_count += _add_dir_to_zip(zf, PLUGIN_SRC, PLUGIN_ROOT_NAME)
        file_count += _add_dir_to_zip(zf, CORE_SRC, f"{PLUGIN_ROOT_NAME}/vtpk_merger")
        if os.path.isfile(VIEWER_HTML):
            zf.write(VIEWER_HTML, f"{PLUGIN_ROOT_NAME}/viewer/index.html")
            file_count += 1
        if os.path.isfile(LICENSE_FILE):
            zf.write(LICENSE_FILE, f"{PLUGIN_ROOT_NAME}/LICENSE")
            file_count += 1

    print(f"Built QGIS plugin package: {zip_path} ({file_count} files)")
    return zip_path


if __name__ == "__main__":
    build_zip()
