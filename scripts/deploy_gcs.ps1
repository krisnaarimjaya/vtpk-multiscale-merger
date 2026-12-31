<#
.SYNOPSIS
    Upload merged PMTiles web bundle (PMTiles, style.json, sprites, fonts) to Google Cloud Storage
    for hosting with GitHub Pages (MapLibre GL JS).

.DESCRIPTION
    Automatically excludes staging/desktop files (*_master.mbtiles, *.vtpk, *.qml, style_esri.json),
    applies HTTP Range Request CORS policy (docs/gcs_cors.json), sets public read access, and
    sets long-lived Cache-Control headers.

.EXAMPLE
    .\scripts\deploy_gcs.ps1 -BucketName "my-rbi-tiles-demo" -Prefix "sulawesi" -OutputDir ".\output"
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$BucketName,

    [string]$Prefix = "sulawesi",

    [string]$OutputDir = ".\output",

    [string]$Region = "asia-southeast2",

    [switch]$CreateBucket
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$corsFile = Join-Path $repoRoot "docs\gcs_cors.json"
$absOutput = Resolve-Path $OutputDir

if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
    throw "Google Cloud CLI ('gcloud') tidak ditemukan. Instal dari https://cloud.google.com/sdk/docs/install lalu jalankan 'gcloud auth login'."
}

$bucketUri = "gs://$BucketName"
$destUri = if ($Prefix) { "$bucketUri/$($Prefix.Trim('/'))" } else { $bucketUri }

if ($CreateBucket) {
    Write-Host "[1/4] Membuat bucket $bucketUri di region $Region (Uniform bucket-level access)..." -ForegroundColor Cyan
    gcloud storage buckets create $bucketUri --location=$Region --uniform-bucket-level-access
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host "[2/4] Menerapkan CORS policy ($corsFile) & akses baca publik (allUsers:objectViewer)..." -ForegroundColor Cyan
gcloud storage buckets update $bucketUri --cors-file=$corsFile
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

gcloud storage buckets add-iam-policy-binding $bucketUri `
    --member="allUsers" `
    --role="roles/storage.objectViewer"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/4] Mengunggah file web-publish (*.pmtiles, style.json, sprites/, fonts/) ke $destUri ..." -ForegroundColor Cyan

# Upload PMTiles archives (immutable-friendly cache, parallel composite upload for multi-GB files)
Get-ChildItem -Path $absOutput -Filter "*.pmtiles" | ForEach-Object {
    Write-Host "  -> Uploading $($_.Name) ($([math]::Round($_.Length / 1MB, 2)) MB)..."
    gcloud storage cp $_.FullName "$destUri/$($_.Name)" `
        --cache-control="public, max-age=86400" `
        --content-type="application/octet-stream"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# Upload style.json (shorter cache so style updates propagate quickly)
$styleJson = Join-Path $absOutput "style.json"
if (Test-Path $styleJson) {
    Write-Host "  -> Uploading style.json..."
    gcloud storage cp $styleJson "$destUri/style.json" `
        --cache-control="public, max-age=300" `
        --content-type="application/json"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# Upload sprites/ and fonts/
$spritesDir = Join-Path $absOutput "sprites"
if (Test-Path $spritesDir) {
    Write-Host "  -> Uploading sprites/..."
    gcloud storage cp -r $spritesDir "$destUri/" --cache-control="public, max-age=86400"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$fontsDir = Join-Path $absOutput "fonts"
if (Test-Path $fontsDir) {
    Write-Host "  -> Uploading fonts/ (glyph .pbf)..."
    gcloud storage cp -r $fontsDir "$destUri/" --cache-control="public, max-age=604800"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$publicBase = "https://storage.googleapis.com/$BucketName/$($Prefix.Trim('/'))/"
Write-Host "`n[4/4] SELESAI! Aset PMTiles sudah tersedia di:" -ForegroundColor Green
Write-Host "  $publicBase"
Write-Host "`nLangkah selanjutnya:" -ForegroundColor Yellow
Write-Host "  1. Uji langsung live demo di browser:"
Write-Host "     https://krisnaarimjaya.github.io/vtpk-multiscale-merger/?base=$publicBase"
Write-Host "  2. (Opsional) Ubah DEFAULT_GCS_BASE_URL di docs/index.html menjadi URL di atas lalu push ke GitHub."
