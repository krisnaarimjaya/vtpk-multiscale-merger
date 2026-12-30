@echo off
setlocal
set "QGIS_PY=C:\Program Files\QGIS 3.44.12\apps\Python312\python.exe"
if exist "%QGIS_PY%" (
    "%QGIS_PY%" -m vtpk_merger.cli %*
) else (
    python -m vtpk_merger.cli %*
)
