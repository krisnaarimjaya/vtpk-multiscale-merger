"""QGIS Plugin entry point for VTPK Multi-Scale Merger."""

from __future__ import annotations


def classFactory(iface):
    from .plugin import VtpkMergerPlugin

    return VtpkMergerPlugin(iface)
