# nv-addon-archive — Internet Archive

Addon NovarioN untuk katalog **archive.org**: koleksi `netlabels`, `etree` (live music),
dan `audio_music`. Tanpa akun, tanpa kredensial.

## Yang dilakukan addon

- Mencari lewat `advancedsearch.php` dengan filter `mediatype:audio` dan koleksi terpilih.
- Mengambil metadata setiap item, lalu memilih **rendition terbaik**:
  DSD/DFF > FLAC 24-bit > FLAC/WAV/AIFF > MP3/OGG/Opus.
- **Memverifikasi header berkas penyokong lewat `Range`** sebelum kelas final dipakai,
  sehingga label seperti `FLAC 24-bit` bukan sekadar klaim metadata.
- Metadata diambil **paralel** dan di-cache (memori + TTL), dengan batas jumlah item
  supaya pencarian tetap cepat dan sopan terhadap archive.org.

## Cara pakai

1. `cp config.example.json config.json` (default sudah bisa langsung jalan).
2. `./run.sh` atau `run.bat` (port default **8788**).
3. Periksa: `python3 selftest.py beethoven`.
4. Tempel `http://<ip-lan>:8788/manifest.json` di **NovarioN → Pengaturan → Sumber**.

## Konfigurasi penting

| Kunci | Arti |
|---|---|
| `ia_collection` | Daftar koleksi yang dicari (`["netlabels", "etree", "audio_music"]`) |
| `ia_rows` | Jumlah dokumen dari advancedsearch (default 25) |
| `ia_docs` | Item yang dipakai setelah skor kecocokan (default 12) |
| `ia_meta_max` | Item yang diambil metadatanya (default 8) |
| `ia_workers` | Worker pengambilan metadata paralel (default 8) |
| `ia_verify` | Jumlah berkas yang header-nya diverifikasi per pencarian (default 2) |
| `ia_verify_timeout` | Timeout verifikasi (default 5 s) |
| `ia_cache_minutes` | Umur cache metadata/verifikasi (default 10 menit) |

## Rute tambahan

- `GET /cache` — jumlah entri cache.
- `GET /selftest` — unduh header satu berkas uji archive.org untuk membuktikan konektivitas + probe.

## Batasan yang jujur

- Rate limit archive.org **tidak diukur**; addon membatasi jumlah permintaan dan menyimpan cache.
- Lisensi tiap item berbeda. Medan `license` ditampilkan bila tersedia; item tanpa lisensi eksplisit
  harus kamu periksa sendiri. Koleksi `audio_music` bisa memuat rekaman berhak cipta.
- Katalog gratis tidak menyediakan master asli, jadi jangan harap tier Impossible dari addon ini.

## Keamanan (v1.1.0)

- **Bind default `127.0.0.1`.** Addon hanya menerima koneksi dari komputer yang
  menjalankannya. Untuk memakai dari HP di jaringan rumah, ubah jadi
  `"host": "0.0.0.0"` di `config.json` (sadar risiko: perangkat lain di jaringan
  yang sama juga bisa memakai addon, aktifkan `token` bila jaringan tidak
  dipercaya).
- **Rute sensitif menuntut `token`** bila `token` diisi: `/search`, `/stream/{id}`,
  `/file/`, `/dav/`, `/raw/`, `/debug/`, `/stats`, `/rescan`, `/reindex`,
  `/health`, `/selftest`. Token dibandingkan dengan `hmac.compare_digest`.
  Cara utama: header `X-Addon-Token` atau `Authorization: Bearer <token>`.
  Parameter `?token=` tetap diterima demi kompatibilitas NovarioN (protokol
  addon hanya bisa menambah parameter query); matikan dengan
  `"allow_query_token": false`.
- **URL berkas tidak memuat token tetap.** `streamURL` yang dikirim ke NovarioN
  memakai tiket sementara (`?k=<exp>.<hmac>`, masa berlaku `ticket_minutes`),
  jadi token aktif tidak pernah muncul di URL yang tercatat di log/perantara.
- **Host header tidak dipercaya mentah.** `public_base` kosong + `Host` tidak
  berbentuk host/port yang sah -> addon memakai `127.0.0.1:<port>`.
  `X-Forwarded-Host` hanya dipakai bila `"trust_forwarded_host": true`.
- **Pesan galat tidak bocor.** HTTP 500 mengirim pesan generik; rincian hanya ke log.
- **`Content-Disposition` di-escape** (tanpa CR/LF/kutip liar).
- **Cache dibatasi**: `cache_max` entri + TTL (`cache_ttl_minutes`), entri terlama dibuang.
