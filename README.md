# romstab — AI-First Stability Tester untuk Custom ROM Android

`romstab` adalah tool all-in-one berbasis **Python + `adb`** (tanpa dependency eksternal) untuk menguji stabilitas custom ROM Android secara otomatis dari PC (Windows, Linux, macOS).

Tool ini dirancang khusus agar **dioperasikan langsung oleh AI agent** (Antigravity, Claude Code, Codex, Gemini CLI, Cursor, dll.):
- Semua perintah **non-interaktif** dan memiliki output `--json`.
- Dilengkapi instruksi operator AI bawaan di [AGENTS.md](AGENTS.md), [CLAUDE.md](CLAUDE.md), dan auto-discovered skill di [.agents/skills/romstab/SKILL.md](.agents/skills/romstab/SKILL.md) beserta panduan pemetaan bug ROM ([rom_triage_guide.md](.agents/skills/romstab/references/rom_triage_guide.md)).
- Menyertakan checklist lengkap validasi manual & rilis ROM di [docs/ROM_STABILITY_CHECKLIST.md](docs/ROM_STABILITY_CHECKLIST.md).

---

## Cara Pakai Bersama AI (Tanpa Ribet Manual)

1. Clone repo ini dan buka foldernya sebagai workspace di AI agent kamu:
   ```bash
   git clone https://github.com/eiarf/romstab.git
   cd romstab
   ```
2. Colok HP Android via kabel USB (USB debugging aktif, **matikan PIN/pola lockscreen sementara**).
3. Cukup beri perintah natural ke AI kamu, misalnya:
   - *"Cek apakah HP siap dites, lalu jalankan suite quick dan analisis hasilnya."*
   - *"Jalankan stress test CPU + 3DMark Wild Life Stress Test, lalu cek apakah ada throttling parah atau crash."*
   - *"Bandingkan hasil run custom ROM hari ini dengan folder run stock ROM kemarin."*

AI akan otomatis menjalankan `doctor --json` → `run` di background → memantau `status --json` → mengkalibrasi tombol benchmark bila perlu (`ui dump`/`ui tap`) → mendiagnosis akar masalah ROM lewat `triage --json`.

---

## 15 Modul Tes Otomatis

| Tes | Yang Diuji |
|---|---|
| `sanity` | SELinux Enforcing, `release-keys` vs `test-keys`, init service restart-loop, `sys.boot.reason`, sisa `/data`, riwayat dropbox |
| `launch` | Waktu cold & hot start aplikasi sistem (`am start -W`) |
| `ui_render` | Rendering UI: scroll Settings, buka-tutup notification shade/QS, recents & app drawer → jank %, p50/p90/p95/p99 (`gfxinfo`) |
| `screen` | Siklus layar mati/nyala berulang (uji jalur display/HWC/touch resume) |
| `rotation` | Rotasi layar 0°/90°/270° berulang |
| `toggles` | Wi-Fi, Bluetooth, mobile data, airplane mode, & NFC on/off berulang + verifikasi reconnect, ping internet, & sinyal seluler kembali |
| `camera` | Buka/tutup kamera berulang, foto & rekam video, deteksi crash/restart `cameraserver` & HAL camera provider |
| `video` | Hardware encoder (`screenrecord` bitrate tinggi) + MediaStore scan + playback video lokal/sample/YouTube + deteksi codec error |
| `memory` | Buka banyak aplikasi berurutan → retensi multitasking, LMKD kill, & apakah launcher ikut ter-kill |
| `io` | Sequential write/read, 2000 small files, dan **verifikasi hash integritas data** (`sha256sum`/`md5sum` + `drop_caches`) |
| `cpu` | All-core CPU load → analisis frekuensi awal vs akhir per cluster (`sustained_pct`), suhu puncak, & thermal throttling |
| `bench` | Otomasi aplikasi benchmark pihak ketiga lewat UI flow JSON: **3DMark Wild Life Stress Test**, **3DMark Wild Life**, **Geekbench 6**, **AnTuTu**, atau flow buatan sendiri |
| `monkey` | Stress input acak pada daftar aplikasi sistem yang aman (tanpa menyentuh data pribadi) |
| `sleep` | Layar mati + Doze (`force-idle deep`) atau `unplugged=true` (cabut USB untuk uji deep sleep kernel asli, drain `%/jam`, `suspend_stats`, & top wakeup sources) |
| `reboot` | Reboot loop otomatis → deteksi bootloop, durasi boot, `boot_id` baru, `sys.boot.reason`, & service yang gagal naik |

### Monitoring Latar Belakang (Aktif di Semua Tes)
Selama tes apa pun berjalan, `romstab` terus memantau `logcat -b all`, `dmesg -w` (jika `adb root` / `su` tersedia), `ps` PID proses inti (`system_server`, `surfaceflinger`, `com.android.systemui`, HAL), `dumpsys dropbox`, dan telemetri tiap 5 detik. Crash proses inti, kernel panic, watchdog, soft reboot, atau korupsi filesystem langsung menaikkan status menjadi **FAIL**.

---

## Suite Bawaan

| Suite | Estimasi | Isi |
|---|---|---|
| `quick` | ~35–45 menit | Sapuan cepat seluruh 14 subsistem + reboot |
| `standard` | ~2.5–3.5 jam | Validasi rilis lengkap (termasuk `3dmark_wildlife_stress` bila 3DMark terpasang) |
| `soak` | `--hours` (default 8 jam) | Loop ketahanan berjam-jam lintas semua beban, ditutup reboot ×3 |
| `thermal` | ~45 menit | Stress CPU 20 menit + 3DMark Wild Life Stress + cek jank UI saat panas |
| `bench` | Bervariasi | Menjalankan seluruh flow benchmark pihak ketiga yang aplikasinya terpasang |

---

## Perintah CLI Manual

Tanpa perlu `pip install` (cukup Python 3.8+ dan `adb` di `PATH` / `ANDROID_HOME`):

```bash
# Uji seluruh komponen secara offline tanpa HP (untuk verifikasi instalasi / CI)
python -m romstab selftest

# Cek kesiapan adb, root, SELinux, thermal, lockscreen, & aplikasi benchmark
python -m romstab doctor

# Lihat semua tes, parameter default, suite, dan flow benchmark
python -m romstab list

# Jalankan suite atau tes spesifik
python -m romstab run --suite quick
python -m romstab run --suite standard
python -m romstab run --tests cpu,bench --flows 3dmark_wildlife_stress
python -m romstab run --tests video --set video.video_dir=D:/samples_4k --set video.player=org.videolan.vlc
python -m romstab run --tests sleep --set sleep.unplugged=true --set sleep.minutes=60

# Pantau progres run yang sedang jalan
python -m romstab status --json

# Ringkasan diagnostik padat (P0 blocker, P1 warning, konteks log, & saran perbaikan ROM)
python -m romstab triage
python -m romstab triage --json

# Bandingkan Stock ROM vs Custom ROM (atau Build N-1 vs Build N)
python -m romstab compare runs/20261129_stock runs/20261130_custom

# Cari logcat/dmesg lintas platform tanpa pusing quoting shell
python -m romstab logs --grep "avc:|CANNOT LINK|Fatal signal" --context 4
```

Di Windows bisa juga memanggil `.\romstab.cmd ...`, dan di Linux/macOS `./romstab.sh ...`.

---

## Output Run (`runs/<timestamp>_<codename>/`)

- `report.html` — laporan visual mandiri dengan grafik SVG (suhu, frekuensi CPU per cluster, GPU, baterai, `MemAvailable`, RSS proses inti) berlatar warna tiap fase tes.
- `report.md` — ringkasan Markdown siap baca / lampirkan ke catatan rilis.
- `results.json` & `events_summary.json` — data terstruktur lengkap untuk analisis AI/otomasi.
- `logcat.txt` & `dmesg.txt` — rekaman log utuh lintas reboot.
- `dropbox/` — dump tombstone, ANR, dan `SYSTEM_LAST_KMSG` baru yang muncul selama tes.
- `shots/` — tangkapan layar skor benchmark atau tangkapan layar + dump UI saat sebuah step flow gagal.

## Lisensi

MIT — lihat [LICENSE](LICENSE).
