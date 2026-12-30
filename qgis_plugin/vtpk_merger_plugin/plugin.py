"""Main QGIS Plugin class registering the Processing Provider and Plugins menu shortcuts."""

from __future__ import annotations

import os
from qgis.PyQt.QtWidgets import QAction, QFileDialog, QMessageBox
from qgis.core import QgsApplication
import processing

from .preview_server import PREVIEW_SERVER
from .provider import VtpkMergerProvider


class VtpkMergerPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.actions = []
        self.menu_name = "&VTPK Multi-Scale Merger"

    def initProcessing(self) -> None:
        self.provider = VtpkMergerProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self) -> None:
        self.initProcessing()

        act_build = QAction("Merge / Update VTPK to PMTiles & MBTiles...", self.iface.mainWindow())
        act_build.triggered.connect(lambda: processing.execAlgorithmDialog("vtpk_merger:build", {}))
        self.iface.addPluginToMenu(self.menu_name, act_build)
        self.actions.append(act_build)

        act_preview = QAction("Preview Output Folder in Browser (MapLibre GL JS)...", self.iface.mainWindow())
        act_preview.triggered.connect(self._quick_preview_folder)
        self.iface.addPluginToMenu(self.menu_name, act_preview)
        self.actions.append(act_preview)

        act_status = QAction("Inspect Master MBTiles Status...", self.iface.mainWindow())
        act_status.triggered.connect(lambda: processing.execAlgorithmDialog("vtpk_merger:status", {}))
        self.iface.addPluginToMenu(self.menu_name, act_status)
        self.actions.append(act_status)

    def _quick_preview_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self.iface.mainWindow(),
            "Pilih Folder Output (berisi style.json & *.pmtiles)",
            "",
        )
        if not folder:
            return
        if not os.path.isfile(os.path.join(folder, "style.json")):
            QMessageBox.warning(
                self.iface.mainWindow(),
                "VTPK Multi-Scale Merger",
                f"File style.json tidak ditemukan di:\n{folder}",
            )
            return
        viewer_dir = os.path.join(os.path.dirname(__file__), "viewer")
        url = PREVIEW_SERVER.start_and_open(folder, viewer_dir, open_browser=True)
        self.iface.messageBar().pushInfo(
            "VTPK Multi-Scale Merger",
            f"MapLibre Preview aktif di {url} (Folder: {folder})",
        )

    def unload(self) -> None:
        PREVIEW_SERVER.stop()
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
        for act in self.actions:
            self.iface.removePluginMenu(self.menu_name, act)
        self.actions.clear()
