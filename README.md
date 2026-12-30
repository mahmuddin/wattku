# WattKu

Monitor & kalkulator penggunaan listrik perangkat Linux secara real-time (Laptop, PC Desktop, Mini PC, hingga Raspberry Pi / SBC), lengkap dengan Web Dashboard lokal, Desktop GUI (GTK3), CLI, dan pencatatan riwayat otomatis ke SQLite. Tanpa dependency pihak ketiga (*zero third-party dependencies*).

- **Web Dashboard:** `http://127.0.0.1:8765/`
- **Kebutuhan Sistem:** Linux dengan Python 3.10+ (opsional `python3-gobject` / `gtk3` untuk mode GUI desktop)
- **Sumber Data:** `/sys/class/powercap` (Intel/AMD RAPL), `/sys/class/power_supply` (baterai & AC), `/sys/class/backlight` (layar internal), `/proc/device-tree/model`, dan `/proc`

---

## Instalasi Cepat

```bash
git clone <URL_REPO_WATTKU> wattku
cd wattku
chmod +x install.sh
./install.sh
```

Opsi tambahan pada `./install.sh`:
- `./install.sh --rapl` — Memasang aturan `udev` (butuh `sudo`) agar sensor daya CPU (`/sys/class/powercap/*/energy_uj`) dapat dibaca user biasa pada kernel Linux modern (5.10+).
- `./install.sh --port 8899` — Menggunakan port khusus untuk service Web Dashboard.
- `./install.sh --no-service` — Hanya memasang CLI & shortcut tanpa membuat unit `systemd --user`.
- `./install.sh --uninstall` — Menghapus wrapper CLI, service `systemd --user`, shortcut desktop, dan ikon (konfigurasi & database riwayat tetap disimpan).

> **Tanpa instalasi:** Anda juga dapat langsung menjalankan `python3 cli.py status` atau `python3 cli.py web` dari dalam direktori project.

---

## Struktur Project

```text
wattku/
├── cli.py           # Entrypoint CLI (dipanggil melalui ~/.local/bin/wattku)
├── server.py        # HTTP server lokal (127.0.0.1:8765) + background sampler & API
├── gui.py           # Aplikasi desktop native GTK3 (opsional, butuh PyGObject)
├── power_core.py    # Pembaca sensor daya, kalkulator tarif PLN, config, SQLite DB
├── install.sh       # Skrip instalasi & uninstall otomatis
├── wattku.svg       # Ikon aplikasi
├── static/
│   └── index.html   # Antarmuka Web Dashboard
└── README.md
```

### Lokasi Data, Config, & Integrasi Sistem

| Komponen | Path |
| --- | --- |
| Konfigurasi | `~/.config/wattku/config.json` |
| Database SQLite | `~/.local/share/wattku/wattku.db` |
| Lock Logger | `~/.local/share/wattku/logger.lock` |
| CLI Wrapper | `~/.local/bin/wattku` |
| Unit Systemd User | `~/.config/systemd/user/wattku-web.service` |
| Shortcut Aplikasi | `~/.local/share/applications/wattku.desktop` |
| Ikon | `~/.local/share/icons/hicolor/scalable/apps/wattku.svg` |

---

## Pengelolaan Service (systemd --user)

Service `wattku-web.service` dapat dikonfigurasi sebagai unit permanen (`WantedBy=default.target`, `Restart=on-failure`, `RestartSec=5s`) dan otomatis aktif saat boot/login jika `Linger=yes` diaktifkan (`loginctl enable-linger $USER`).

```bash
systemctl --user status wattku-web.service    # cek status
systemctl --user restart wattku-web.service   # restart
systemctl --user stop wattku-web.service      # hentikan sementara
systemctl --user start wattku-web.service     # jalankan kembali
journalctl --user -u wattku-web.service -f    # pantau log live
systemctl --user disable wattku-web.service   # matikan auto-start
systemctl --user enable --now wattku-web.service  # aktifkan & jalankan auto-start
```

Setelah mengedit file unit `~/.config/systemd/user/wattku-web.service`:

```bash
systemctl --user daemon-reload
systemd-analyze --user verify ~/.config/systemd/user/wattku-web.service
systemctl --user restart wattku-web.service
```

Isi unit `~/.config/systemd/user/wattku-web.service`:

```ini
[Unit]
Description=WattKu Web Dashboard & Power Logger (127.0.0.1:8765)

[Service]
Type=simple
WorkingDirectory=/path/to/wattku
ExecStart=/usr/bin/env python3 "/path/to/wattku/cli.py" web --no-open --port 8765
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
```

---

## Penggunaan CLI (`wattku`)

Wrapper `~/.local/bin/wattku` memanggil `python3 "/path/to/wattku/cli.py" "$@"`.

```bash
# Pembacaan daya saat ini (default jika tanpa subcommand)
wattku status

# Pantau daya live di terminal
wattku watch
wattku watch -i 2.0 --log         # interval 2 detik + simpan ke SQLite

# Kalkulator biaya listrik PLN manual
wattku calc -w 25 -H 8            # 25 W, 8 jam/hari, 30 hari/bulan
wattku calc -w 25 -H 8 -d 30 -t 1444.70 --loss   # termasuk rugi adaptor AC->DC

# Ringkasan riwayat harian dari SQLite
wattku history
wattku history -d 7               # 7 hari terakhir

# Ekspor riwayat ke CSV
wattku export -d 90               # cetak ke stdout
wattku export wattku-history.csv -d 90

# Jalankan logger SQLite standalone (gagal jika logger lain sudah aktif)
wattku log
wattku log -i 5.0

# Jalankan Web Dashboard manual
wattku web --host 127.0.0.1 --port 8765
wattku web --no-open              # tanpa membuka browser otomatis

# Buka jendela desktop native GTK3
wattku gui
```

---

## Konfigurasi (`~/.config/wattku/config.json`)

Nilai default dari `power_core.py`:

```json
{
  "tariff_id": "r1_1300",
  "tariff_rp_per_kwh": 1444.7,
  "adapter_efficiency": 0.85,
  "baseline_w": 4.0,
  "display_min_w": 0.8,
  "display_max_w": 4.5,
  "log_interval_sec": 5.0,
  "retention_days": 90,
  "co2_kg_per_kwh": 0.85,
  "timezone": "Asia/Jakarta",
  "utc_offset_minutes": 420
}
```

Preset tarif PLN bawaan (`tariff_id`): `r1_450`, `r1_900_sub`, `r1_900_rtm`, `r1_1300`, `r1_2200`, `r2_3500`, `r3_6600`, dan `custom`.

Preset zona waktu (`timezone`): `Asia/Jakarta` (WIB, UTC+07:00), `Asia/Makassar` (WITA, UTC+08:00), `Asia/Jayapura` (WIT, UTC+09:00), `UTC` (UTC+00:00), `system` (ikuti zona waktu sistem), dan `custom` (gunakan `utc_offset_minutes`, rentang `-720` s.d. `+840` menit).

- `retention_days` mengatur masa simpan sampel SQLite (default `90`, rentang `7–3650` hari). Data yang lebih tua dibersihkan otomatis setiap jam.
- `timezone` / `utc_offset_minutes` menentukan batas pergantian hari (`00:00–23:59`) untuk perhitungan **Hari Ini**, **Kemarin**, **Riwayat Harian**, dan ekspor CSV sehingga data kemarin tidak bercampur dengan hari ini.

> Perubahan konfigurasi juga bisa dilakukan langsung dari Web Dashboard (disimpan melalui `POST /api/config`).

---

## API Lokal

Server hanya mendengarkan di `127.0.0.1:8765`.

### `GET`

| Endpoint | Keterangan |
| --- | --- |
| `/` | Web Dashboard (`static/index.html`) |
| `/api/bootstrap` | Data awal lengkap (info sistem, tarif, zona waktu, preset, config, `time_info`, sampel, riwayat sesuai `retention_days`, status logger) |
| `/api/live` | Sampel daya real-time terbaru beserta `totals` (termasuk Hari Ini & Kemarin) dan `time_info` |
| `/api/history?days=90` | Ringkasan harian & total termasuk rincian AC vs Baterai (`days`: 1–3650, default mengikuti `retention_days`) |
| `/api/hourly?date=YYYY-MM-DD` | Rincian per jam untuk satu tanggal (AC Idle, Charging, Baterai, energi Wh, biaya Rp, dan ringkasan hari) |
| `/api/samples?limit=120` | Daftar sampel terbaru dari SQLite (`limit`: 1–1000) |
| `/api/config` | Konfigurasi aktif, daftar preset tarif PLN, preset zona waktu, dan `time_info` |
| `/api/export.csv?days=90` | Unduh riwayat sebagai CSV (`days`: 1–3650, default mengikuti `retention_days`) |

### `POST`

| Endpoint | Body JSON | Keterangan |
| --- | --- | --- |
| `/api/calculate` | `watts`, `hours_per_day`, `days_per_month`, `tariff_rp_per_kwh`, `include_adapter_loss`, `adapter_efficiency` | Hitung estimasi kWh, biaya, dan CO2 |
| `/api/config` | Field config yang ingin diperbarui | Simpan konfigurasi ke `config.json` |
| `/api/logger/toggle` | `{"enabled": true/false}` (opsional) | Aktifkan/matikan logging SQLite |
| `/api/history/clear` | `{"confirm": true}` | Hapus seluruh riwayat sampel di SQLite |

---

## Catatan & Troubleshooting

- **Pencegahan duplikasi logger:** `LoggerLock` (`~/.local/share/wattku/logger.lock`) memastikan hanya satu proses yang menulis ke `wattku.db` pada satu waktu. Jika `wattku-web.service` aktif, menjalankan `wattku log` akan keluar dengan error dan `wattku watch --log` otomatis beralih ke mode baca saja.
- **Cek port 8765 & respons HTTP:**
  ```bash
  ss -tlnp | grep 8765
  curl -sS -o /dev/null -w "HTTP %{http_code}\n" http://127.0.0.1:8765/
  curl -sS http://127.0.0.1:8765/api/live
  ```
- **Uji `HEAD` mengembalikan `501`:** `WattKuHandler` hanya mengimplementasikan `GET` dan `POST`, jadi gunakan `curl` biasa (bukan `curl -I`) saat mengecek status server.
- **CPU Package terbaca `0.00 W`:**
  - Pada kernel Linux 5.10+, `/sys/class/powercap/*/energy_uj` default-nya hanya bisa dibaca `root` (mitigasi PLATYPUS). Jalankan `./install.sh --rapl` untuk memasang aturan `udev` agar user biasa bisa membacanya.
  - Pada perangkat tanpa RAPL (seperti Raspberry Pi / ARM SBC atau VM), `CPU Package` memang bernilai `0.00 W`. Anda dapat menyesuaikan nilai `baseline_w` di `~/.config/wattku/config.json` (atau lewat Web Dashboard) sesuai konsumsi rata-rata perangkat (misalnya `3.0–5.0 W` untuk Raspberry Pi, atau `15.0–45.0 W` untuk PC Desktop/laptop gaming).
- **Mode PC / Raspberry Pi / Headless:** Jika perangkat tidak memiliki baterai maupun `/sys/class/backlight`, WattKu otomatis berjalan dalam mode `Listrik AC (PC / SBC)` dengan estimasi layar `0.00 W`, dan `wattku web` tidak akan memaksa membuka browser saat tidak ada `DISPLAY`/`WAYLAND_DISPLAY`.
- **Pembacaan sensor `psys`:** Jika nilai Intel RAPL `psys` tidak mencerminkan daya sistem penuh, WattKu otomatis mengabaikannya dan menghitung daya AC dari `CPU Package + Layar + Baseline + Rugi Adaptor`.
