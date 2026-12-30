"""QGIS Processing Provider for VTPK Multi-Scale Merger."""

from __future__ import annotations

import os

from qgis.PyQt.QtGui import QIcon
from qgis.core import QgsProcessingProvider

from .algorithms import (
    VtpkBuildAlgorithm,
    VtpkExportPmtilesAlgorithm,
    VtpkExportVtpkAlgorithm,
    VtpkPreviewBrowserAlgorithm,
    VtpkStatusAlgorithm,
)


class VtpkMergerProvider(QgsProcessingProvider):
    def id(self) -> str:
        return "vtpk_merger"

    def name(self) -> str:
        return "VTPK Multi-Scale Merger"

    def longName(self) -> str:
        return "VTPK Multi-Scale & Multi-Region Merger (PMTiles / MBTiles)"

    def icon(self) -> QIcon:
        icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")
        if os.path.isfile(icon_path):
            return QIcon(icon_path)
        return super().icon()

    def loadAlgorithms(self) -> None:
        self.addAlgorithm(VtpkBuildAlgorithm())
        self.addAlgorithm(VtpkExportPmtilesAlgorithm())
        self.addAlgorithm(VtpkExportVtpkAlgorithm())
        self.addAlgorithm(VtpkPreviewBrowserAlgorithm())
        self.addAlgorithm(VtpkStatusAlgorithm())
