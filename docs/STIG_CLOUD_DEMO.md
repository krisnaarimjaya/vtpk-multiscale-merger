# Studi Kasus Publikasi Cloud-Native Vector Tiles (GitHub Pages + Google Cloud Storage)

Dokumen ini disiapkan sebagai bahan presentasi dan referensi teknis (misalnya untuk diskusi bersama **Tim STIG BIG**) mengenai publikasi peta dasar multi-skala (**1:1.000.000 s.d. 1:5.000**) dalam format **PMTiles v3** tanpa membutuhkan *tile server* proprietary maupun database spasial di sisi web.

---

## 1. Arsitektur Solusi

```mermaid
flowchart LR
    VTPK["12x Esri .vtpk<br/>(Sulsel + Sulteng, 1000K–5K)"]
    QGIS["QGIS Plugin<br/>vtpk-multiscale-merger"]
    GCS["Google Cloud Storage<br/>asia-southeast2 (Jakarta)<br/>• sulawesi.pmtiles (7.49 GB)<br/>• sulawesi_overview.pmtiles (23 MB)<br/>• style.json, sprites/, fonts/"]
    GHP["GitHub Pages (Static HTML)<br/>MapLibre GL JS + pmtiles.js<br/>docs/index.html"]
    USER["Browser Pengguna / WebGIS Publik"]
    OPT["(Opsional) Martin / TileServer GL<br/>Endpoint API {z}/{x}/{y}.pbf & WMTS"]

    VTPK --> QGIS
    QGIS -->|"Upload 1x (deploy_gcs.ps1)"| GCS
    USER -->|"Buka halaman web"| GHP
    GHP -->|"HTTP Range Request (206 Partial Content)<br/>Hanya unduh tile yang terlihat (~3–8 MB/sesi)"| GCS
    GCS -.->|"Jika butuh API {z}/{x}/{y}.pbf<br/>untuk QGIS / Leaflet / GIS lain"| OPT
```

### Mengapa PMTiles di Cloud Storage Sangat Efisien?
- **Tanpa Tile Server / Database di Web**: Browser membaca potongan byte tile yang dibutuhkan saja melalui **HTTP Range Request (`Range: bytes=...`)** langsung ke Google Cloud Storage — file `7,49 GB` **tidak pernah diunduh utuh** oleh pengguna.
- **Skalabilitas Tinggi**: Object storage Google Cloud menangani ribuan permintaan paralel secara otomatis tanpa perawatan server (*zero-ops*).
- **Siap Dikembangkan ke API Standar `{z}/{x}/{y}.pbf`**: Jika ke depan dibutuhkan URL API vector tile standar untuk klien non-PMTiles (QGIS Desktop, OpenLayers lama, Leaflet, atau integrasi lintas K/L), cukup letakkan container ringan **Martin** (Rust) atau **TileServer GL** membaca file `.pmtiles` yang sama — tanpa mengulang proses *tiling*.

---

## 2. Estimasi Biaya Google Cloud Storage (`asia-southeast2` — Jakarta)

Tarif acuan **Google Cloud Storage — Standard Storage (Regional `asia-southeast2`, Jakarta)**:
- **Storage**: `$0,023 / GB / bulan`
- **Operasi Class B (`GET` / HTTP Range Request)**: `$0,0004 / 1.000 request`
- **Network Egress (Internet Data Transfer Out, APAC/Jakarta)**: kisaran `$0,12 – $0,19 / GB` *(tergantung Network Service Tier; pemakaian di bawah kuota Free Tier / Cloud CDN dapat lebih rendah)*
- **Ingress (Upload data ke GCS)**: **Gratis (`$0`)**

### Tabel Simulasi Biaya Bulanan
*Asumsi realistis: 1 sesi pengguna membuka peta + pan/zoom hingga skala 5K mengunduh rata-rata **5 MB** vector tile (~40 HTTP Range Request). Kurs acuan: **Rp 16.500 / USD**.*

| Skenario Penggunaan | Ukuran Data di GCS | Trafik / Bulan | Estimasi Egress | Storage / bln | Operasi (Class B) | Egress / bln | **Total Estimasi / Bulan** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Demo / Presentasi STIG** *(Sulawesi 1000K–5K)* | ~7,55 GB | 100 sesi | ~0,5 GB | \$0,17 | < \$0,01 | ~\$0,08 | **~ \$0,25 (~Rp 4.100)** |
| **2. Uji Coba Pilot Internal** *(Sulawesi 1000K–5K)* | ~7,55 GB | 1.000 sesi | ~5 GB | \$0,17 | \$0,02 | \$0,60 – \$0,95 | **~ \$0,80 – \$1,15 (~Rp 13 rb – 19 rb)** |
| **3. Publikasi Regional Aktif** *(Sulawesi 1000K–5K)* | ~7,55 GB | 10.000 sesi | ~50 GB | \$0,17 | \$0,16 | \$6,00 – \$9,50 | **~ \$6,30 – \$9,85 (~Rp 104 rb – 163 rb)** |
| **4. Skala Nasional Ramai** *(Proyeksi Se-Indonesia)* | ~100 GB | 100.000 sesi | ~500 GB | \$2,30 | \$1,60 | \$60 – \$95 | **~ \$64 – \$99 (~Rp 1,05 jt – 1,63 jt)** |

> **Catatan Pengendalian Biaya untuk Skala Produksi BIG**:
> 1. Komponen terbesar pada trafik tinggi adalah **Egress (bandwidth keluar)**, bukan storage.
> 2. **Pasang Budget Alert** di Google Cloud Billing (misalnya alert di `$5` / `$10`) selama masa demo/pilot.
> 3. Untuk **produksi publik nasional bertrafik tinggi**, terdapat 2 alternatif pemangkasan biaya egress hampir **100%**:
>    - **On-Premise MinIO + Nginx** di Data Center internal BIG (**`$0` biaya cloud**, menggunakan bandwidth & infrastruktur yang sudah dimiliki BIG), atau
>    - **Cloudflare R2** (`$0,015/GB` storage, **`$0` biaya egress / bandwidth tidak terbatas**, gratis hingga 10 GB storage).

---

## 3. Langkah Deployment (Google Cloud Storage + GitHub Pages)

### A. Unggah Aset Web ke Google Cloud Storage
Pastikan [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) sudah terpasang dan login (`gcloud auth login` & `gcloud config set project <PROJECT-ID>`).

Jalankan skrip siap pakai [scripts/deploy_gcs.ps1](../scripts/deploy_gcs.ps1):
```powershell
# Pertama kali (otomatis membuat bucket di region Jakarta asia-southeast2, set CORS & akses publik):
.\scripts\deploy_gcs.ps1 -BucketName "rbi-sulawesi-pmtiles-demo" -Prefix "sulawesi" -OutputDir ".\output" -CreateBucket

# Update selanjutnya (jika bucket sudah ada):
.\scripts\deploy_gcs.ps1 -BucketName "rbi-sulawesi-pmtiles-demo" -Prefix "sulawesi" -OutputDir ".\output"
```
Skrip ini **hanya mengunggah file web** (`sulawesi.pmtiles`, `sulawesi_overview.pmtiles`, `style.json`, `sprites/`, `fonts/`) dan otomatis **melewati** file staging besar (`*_master.mbtiles`, `*.vtpk`, `*.qml`).

### B. Aktifkan GitHub Pages
1. Buka repository di GitHub → **Settings → Pages**.
2. Pada bagian **Build and deployment**:
   - **Source**: `Deploy from a branch`
   - **Branch**: `main` → folder **`/docs`** → klik **Save**.
3. Setelah 1–2 menit, live demo tersedia di:
   `https://krisnaarimjaya.github.io/vtpk-multiscale-merger/`
4. Uji langsung dengan URL bucket Anda:
   `https://krisnaarimjaya.github.io/vtpk-multiscale-merger/?base=https://storage.googleapis.com/rbi-sulawesi-pmtiles-demo/sulawesi/`
5. Setelah terverifikasi jalan mulus, ubah `DEFAULT_GCS_BASE_URL` di [docs/index.html](./index.html) ke URL bucket Anda lalu push agar pengunjung cukup membuka URL utama tanpa parameter `?base=...`.

---

## 4. Lisensi Perangkat Lunak & Atribusi Data Spasial

Penting untuk memisahkan secara tegas antara **lisensi kode perangkat lunak** dan **hak cipta / ketentuan data spasial**:

### A. Lisensi Perangkat Lunak (`vtpk-multiscale-merger`)
- Seluruh kode sumber plugin QGIS, CLI, skrip deployment, dan halaman viewer pada repository ini dilisensikan di bawah **GNU General Public License v3.0 (GPL-3.0)** — lihat [LICENSE](../LICENSE).

### B. Lisensi, Hak Cipta & Disclaimer Data pada Live Demo
- **Sumber Data Peta Dasar**: Peta Rupabumi Indonesia (RBI) Skala 1:1.000.000 hingga 1:5.000 (wilayah Sulawesi Selatan & Sulawesi Tengah) merupakan produk dan hak cipta **Badan Informasi Geospasial (BIG)** — Republik Indonesia ([tanahair.indonesia.go.id](https://tanahair.indonesia.go.id)).
- **Status Keterbukaan & Batasan**: Peta dasar RBI disediakan sebagai data geospasial terbuka sesuai kebijakan akses data BIG (Peraturan BIG tentang Penyebarluasan Data dan Informasi Geospasial). Penggunaan ulang data tetap wajib mencantumkan atribusi sumber **Badan Informasi Geospasial (BIG)** serta mematuhi ketentuan penggunaan resmi yang berlaku di Geoportal BIG.
- **Tujuan Live Demo**: Live demo ini diselenggarakan semata-mata sebagai **studi kasus dan demonstrasi teknis (*proof of concept*)** arsitektur publikasi *cloud-native vector tiles* (PMTiles v3 + MapLibre GL JS), dan **bukan** merupakan layanan peta dasar produksi resmi BIG.
- **Basemap Orientasi**: Layer referensi latar belakang (*Light Gray Canvas*, *World Topographic*, *World Imagery*, *World Street Map*) disajikan langsung dari layanan tile publik **Esri** (`Tiles © Esri`) dan tunduk pada ketentuan penggunaan layanan Esri.
