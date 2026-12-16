# getpif

Buat `pif.prop` (format Play Integrity Fix) langsung dari zip OTA Android penuh. Tool ini dipakai di GitHub Actions, jadi repo ini bisa generate otomatis tiap hari.

Alurnya: unduh OTA → ambil `payload.bin` → unpack image `system/vendor/product` pakai `payload-dumper-go` → baca `build.prop` (ext4 atau EROFS) → tulis `pif.prop`.

## Pakai di GitHub Actions

1. Buat repo baru bernama `getpif`, lalu push isi folder ini ke branch `main`.
2. Buka tab **Actions**, pilih workflow **getpif**, klik **Run workflow**.
3. Isi `ota_url` kalau mau ganti OTA. Kosongkan untuk memakai URL default. Isi `model` kalau OTA tidak punya `build.prop` yang bisa dibaca.
4. Selesai. File `pif.prop` akan di-commit ke repo dan juga tersedia sebagai artifact.

Workflow juga jalan otomatis tiap hari jam 03:23 UTC. Untuk mengubah jadwal atau URL default, edit `.github/workflows/getpif.yml`.

Cara ganti URL tanpa edit file: tambahkan repository variable `OTA_URL` di **Settings → Secrets and variables → Variables**. Nilai variable ini dipakai kalau input kosong.

## Jalankan lokal

Butuh Python 3.9+, `e2fsprogs` (`debugfs`), dan `erofs-utils`. `payload-dumper-go` akan diunduh otomatis kalau belum ada di PATH.

```sh
sudo apt-get install e2fsprogs erofs-utils
python3 getpif.py --ota "https://android.googleapis.com/packages/ota-api/package/....zip"
python3 getpif.py --file ota.zip --out pif.prop
```

Opsi lain: `--dumper` (path ke `payload-dumper-go`), `--workdir`, `--keep`.

## Output

Lihat `example/pif.prop` untuk contoh formatnya. Nilai aslinya diambil dari `build.prop`, jadi `RELEASE`, `ID`, dan field lainnya mengikuti build yang dipakai, bukan menyalin contoh.

Field diambil dari prop generic maupun prop tiap partisi (`ro.product.vendor.*`, `ro.vendor.build.*`, `ro.product.*_for_attestation`, dll.), dengan fallback ke `META-INF/com/android/metadata` kalau ada.

## Catatan

Untuk **incremental OTA** (seperti OTA Infinix di repo ini), image partisi tidak bisa diekstrak tanpa image dasar. Workflow mengunduh full OTA build sebelumnya, membongkar image `system/vendor/product/system_ext/odm`, lalu memakai `payload-dumper-go -old` untuk menerapkan delta OTA kamu. Dengan begitu `build.prop` asli dari build tujuan bisa dibaca, tanpa menebak `MODEL`, `MANUFACTURER`, atau `first_api_level`.

Input `base_ota_url` bisa diganti lewat input workflow atau repository variable `BASE_OTA_URL`. Kalau pembongkaran gagal, tool masih punya fallback metadata dari `META-INF/com/android/metadata` dan input `model`.

Tool ini hanya membaca properti build publik dari paket OTA. Tidak ada modifikasi sistem, tidak ada flash, tidak ada patch.
