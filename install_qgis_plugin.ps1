$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$pluginSrc = Join-Path $repoRoot "qgis_plugin\vtpk_merger_plugin"
$coreSrc   = Join-Path $repoRoot "vtpk_merger"
$viewerSrc = Join-Path $repoRoot "viewer\index.html"

$qgisPluginsDir = Join-Path $env:APPDATA "QGIS\QGIS3\profiles\default\python\plugins"
$targetDir = Join-Path $qgisPluginsDir "vtpk_merger_plugin"

Write-Host "Installing VTPK Multi-Scale Merger plugin to:"
Write-Host "  $targetDir"

New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $targetDir "vtpk_merger") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $targetDir "viewer") | Out-Null

# Copy plugin wrapper files
Copy-Item -Force (Join-Path $pluginSrc "*.py") $targetDir
Copy-Item -Force (Join-Path $pluginSrc "metadata.txt") $targetDir
if (Test-Path (Join-Path $pluginSrc "icon.svg")) { Copy-Item -Force (Join-Path $pluginSrc "icon.svg") $targetDir }
if (Test-Path (Join-Path $repoRoot "LICENSE")) { Copy-Item -Force (Join-Path $repoRoot "LICENSE") $targetDir }

# Copy pure-Python Core Engine (skip __pycache__)
Get-ChildItem -Path $coreSrc -Filter "*.py" | ForEach-Object {
    Copy-Item -Force $_.FullName (Join-Path $targetDir "vtpk_merger")
}

# Copy MapLibre viewer HTML
Copy-Item -Force $viewerSrc (Join-Path $targetDir "viewer\index.html")

# Also package a portable ZIP for "Install from ZIP" on other machines
$zipOut = Join-Path $repoRoot "qgis_plugin\vtpk_merger_plugin.zip"
if (Test-Path $zipOut) { Remove-Item -Force $zipOut }
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open($zipOut, [System.IO.Compression.ZipArchiveMode]::Create)
Get-ChildItem -Path $targetDir -Recurse -File | Where-Object { $_.FullName -notmatch "__pycache__" } | ForEach-Object {
    $rel = $_.FullName.Substring($qgisPluginsDir.Length + 1).Replace("\", "/")
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $_.FullName, $rel) | Out-Null
}
$zip.Dispose()

Write-Host "[OK] Plugin installed successfully!"
Write-Host "[OK] Portable ZIP created at: $zipOut"
Write-Host "Buka/restart QGIS 3.44.12 -> Plugins -> Manage and Install Plugins -> centang 'VTPK Multi-Scale Merger'."
