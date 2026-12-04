# romstab

[![CI](https://github.com/eiarf/romstab/actions/workflows/ci.yml/badge.svg)](https://github.com/eiarf/romstab/actions/workflows/ci.yml)

**`romstab`** is a zero-dependency **Python + `adb`** stability test harness for custom Android ROMs (LineageOS, crDroid, Evolution X, PixelOS, AOSP). It runs on Windows, Linux, and macOS using only the Python 3.8+ standard library and `adb`.

It is built specifically to be **operated autonomously by AI coding/testing agents** (Antigravity, Claude Code, Codex, Gemini CLI, Cursor, OpenCode):
- Every subcommand is non-interactive and supports machine-readable `--json` output on `stdout`.
- Ships with agent instructions in [AGENTS.md](AGENTS.md), [CLAUDE.md](CLAUDE.md), and an auto-discovered workspace skill in [.agents/skills/romstab/SKILL.md](.agents/skills/romstab/SKILL.md) paired with an Android ROM source-tree root-cause guide ([rom_triage_guide.md](.agents/skills/romstab/references/rom_triage_guide.md)).
- Includes a comprehensive manual + automated release validation checklist in [docs/ROM_STABILITY_CHECKLIST.md](docs/ROM_STABILITY_CHECKLIST.md).

---

## Quickstart with an AI Agent

1. Clone the repository and open it as your workspace in your AI agent:
   ```bash
   git clone https://github.com/eiarf/romstab.git
   cd romstab
   ```
2. Plug in your Android test device over **USB**, enable **USB debugging**, and temporarily set **Screen Lock to None/Swipe** so post-reboot and UI tests can run unattended.
3. Ask your AI agent in plain language:
   - *"Check if my phone is ready, run the quick stability suite, and diagnose any issues."*
   - *"Run a 20-minute CPU stress test and 3DMark Wild Life Stress Test, then check for thermal throttling or crashes."*
   - *"Compare today's custom ROM run against yesterday's stock ROM baseline."*

The agent will automatically run `doctor --json` → launch `run` in the background → monitor `status --json` → calibrate benchmark UI buttons if needed (`ui dump` / `ui shot` / `ui tap`) → diagnose root causes via `triage --json`.

---

## 17 Built-in Test Modules

| Module | What It Tests |
|---|---|
| `sanity` | SELinux `Enforcing`, `release-keys` vs `test-keys`, `init.svc.*` restart loops, `sys.boot.reason`, `/data` free space, historical `dropbox` crashes |
| `hardware` | **All physical & fusion sensors** (`sensorservice` feature-to-chip check, live advancing event timestamps, & accelerometer gravity/barometer/ALS sanity), **live Bluetooth turn-on + over-the-air discovery, SDP, & RFCOMM connection with the host laptop/PC** (`[ACL BR/EDR:Y]` verified on both sides), Wi-Fi RSSI/DNS/LAN ping, GNSS/GPS provider + `gpsd` HAL crash check, 48 kHz PCM Audio DAC pump + mic routing, Vibrator pulse, Backlight brightness ramp + camera flash unit, Multitouch digitizer, NFC + Consumer IR, and Fingerprint HAL + Widevine DRM + Keystore/TEE hardware check |
| `launch` | Cold and hot launch latency of core system apps (`am start -W`) |
| `ui_render` | System UI rendering smoothness: Settings scrolling, notification shade / Quick Settings expansion, Recents & app drawer → jank %, p50/p90/p95/p99 frame times (`dumpsys gfxinfo`) |
| `screen` | Repeated display sleep/wake cycles (HWC, panel resume, wake latency) |
| `rotation` | Repeated 0° / 90° / 270° display rotation stress |
| `toggles` | Wi-Fi, Bluetooth, mobile data, airplane mode, and NFC on/off loops + automatic Wi-Fi reconnect, internet ping, and cellular service recovery |
| `camera` | Repeated camera open/close loops, photo capture & video recording, `cameraserver` and camera HAL provider PID crash detection |
| `video` | High-bitrate hardware video encode (`screenrecord`) + Android MediaStore scan + local/sample/YouTube video playback + Codec2/OMX error tracking |
| `memory` | Sequential multi-app launch pressure → background process retention %, `lmkd` / `am_kill` counts, and home launcher survival |
| `io` | Sequential write/read throughput, 2,000 small-file ops, and **end-to-end `sha256sum`/`md5sum` data integrity verification** (with `drop_caches` when root is available) |
| `thermal_loop` | **3DMark/PCMark-style multi-loop realistic thermal test**: repeated short ~1-min loops of simultaneous UI rendering + HW video encode + HW video decode + short compute bursts → measures **Loop Stability %** with thermal/battery early-stop guard |
| `cpu` | Stepped all-core bursts (`5m` in `standard`, `3m` in `quick`) with 20s progress heartbeats and thermal/battery early-stop guard → per-cluster sustained frequency % |
| `bench` | Automated 3rd-party benchmark execution via JSON UI flows (auto-installed at setup; falls back automatically from absent Play-Store-only benchmarks like `3dmark` to official `antutu` + RAM/GLES/Vulkan-matched `antutu_3d` / `antutu_3d_lite`): **3DMark Wild Life Stress Test**, **3DMark Wild Life**, **PCMark Work 3.0**, **Geekbench 6**, **AndroBench**, **CPU Throttling Test**, **AnTuTu**, or custom flows |
| `monkey` | Seeded `monkey` input stress restricted to safe system utility apps (never touches personal messaging/banking apps) |
| `sleep` | Screen-off forced deep Doze over USB (`deviceidle force-idle deep`) or `sleep.unplugged=true` (physical USB unplug for true kernel suspend, `%/h` battery drain, `suspend_stats`, and top wakeup sources) |
| `reboot` | Automated reboot loops → bootloop detection, boot duration, new kernel `boot_id` verification, `sys.boot.reason`, and post-boot service health |

### Continuous Background Monitoring (Active Across All Tests)
Throughout every run (and across reboots), `romstab` streams `logcat -b all` and `dmesg -w` (when `adb root` or `su` is available), tracks core/HAL PIDs (`system_server`, `surfaceflinger`, `com.android.systemui`, vendor HALs), diffs `dumpsys dropbox`, and samples device telemetry every 5 seconds. Core process crashes, kernel panics, watchdogs, unexpected reboots, or filesystem errors automatically fail the active test.

---

## Test Suites

| Suite | Typical Duration | Contents |
|---|---|---|
| `quick` | ~35–45 min | Fast full-subsystem sweep (includes `hardware` sensors + host Bluetooth link) + 1 reboot |
| `standard` | ~2.5–3.5 hr | Full release validation (includes `hardware` + `3dmark_wildlife_stress` / `antutu` fallback) |
| `soak` | `--hours` (default `8`) | Multi-hour endurance loop across UI, radios, camera, video, RAM, CPU, monkey, I/O, and sleep, ending with 3 reboots |
| `thermal` | ~35–50 min | 10-loop realistic `thermal_loop` + short stepped `cpu` + 3DMark/CPU Throttling/AnTuTu + post-heat UI jank check (with active thermal cutoff & USB charging pause) |
| `bench` | Varies | Runs all installed / cached 3rd-party benchmark flows (`3dmark_wildlife`, `3dmark_wildlife_stress`, `pcmark_work`, `geekbench6_cpu`, `androbench`, `cpu_throttling_test`, `antutu`) |

---

## CLI Usage

No `pip install` required—just Python 3.8+ and `adb` in `PATH` (or `ANDROID_HOME` / `ANDROID_SDK_ROOT`):

```bash
# Offline self-test (no Android device required; validates all 15 modules, triage, and compare)
python -m romstab selftest

# Check adb connection, root access, SELinux, thermal sysfs, lockscreen, and benchmark/APK cache readiness
python -m romstab doctor

# Manage benchmark & companion APKs (auto-installed on clean-flashed / Vanilla ROMs!)
python -m romstab apks status                        # see device + ./apks cache status & official URLs
python -m romstab apks fetch --preset essential      # download official VLC, mpv, GPSTest (SHA-256 verified)
python -m romstab apks fetch --preset heavy          # download official AnTuTu v12 + 3D plugin (~1.6 GB)
python -m romstab apks backup                        # pull installed split APKs from a reference phone into ./apks
python -m romstab apks play-install                  # install Play Store benchmarks on GApps ROM + backup to ./apks
python -m romstab apks install                       # install all cached .apk / split / .apks / .xapk / .apkm to phone

# List all tests, default parameters, suites, and UI flows
python -m romstab list

# Run suites or specific tests (automatically installs needed APKs cached in ./apks)
python -m romstab run --suite quick
python -m romstab run --suite standard
python -m romstab run --suite standard --max-th-status 6 --max-cpu-temp 94  # for SoCs where EMERGENCY (5) triggers early at ~80°C
python -m romstab run --suite bench --auto-fetch
python -m romstab run --suite soak --hours 12
python -m romstab run --tests cpu,bench --flows 3dmark_wildlife_stress
python -m romstab run --tests video --set video.video_dir=D:/samples_4k --set video.player=org.videolan.vlc
python -m romstab run --tests sleep --set sleep.unplugged=true --set sleep.minutes=60

# Check live progress of an active or completed run
python -m romstab status --json

# Token-efficient diagnostic summary for AI agents (P0 blockers, P1 warnings, log context, ROM fix hints)
python -m romstab triage
python -m romstab triage --json

# Compare Stock ROM vs Custom ROM (or Build N-1 vs Build N)
python -m romstab compare runs/20261129_stock runs/20261130_custom

# Cross-platform regex/category search across logcat, dmesg, and events
python -m romstab logs --grep "avc:|CANNOT LINK|Fatal signal" --context 4
```

Wrapper scripts are also provided for convenience: `.\romstab.cmd ...` on Windows and `./romstab.sh ...` on Linux/macOS/WSL.

### Exit Codes (`run`)
- `0` — `PASS` (or all selected tests skipped)
- `1` — `WARN` (SELinux denials, non-core app crashes, thermal/jank warnings)
- `2` — `FAIL` (release blocker: permissive SELinux, init restart loop, core/HAL crash, kernel panic, watchdog, unexpected reboot, bootloop, storage corruption, broken wake/Wi-Fi/camera)
- `3` — `ERROR` / aborted
- `4` — device offline, unauthorized, or run directory not found
- `5` — invalid CLI arguments

---

## Controlling & Calibrating Benchmark UIs (`ui` & `flows/`)

Built-in benchmark UI flow templates live in [`romstab/flows/`](romstab/flows/) (`3dmark_wildlife_stress.json`, `3dmark_wildlife.json`, `geekbench6_cpu.json`, `antutu.json`). You or your AI agent can also place custom flows in `./flows/<name>.json`.

If an app update changes button labels, `romstab` saves `<flow>_fail_stepN.png` and `<flow>_fail_stepN_ui.json` under `runs/<run>/shots/` and provides direct UI subcommands for live inspection and calibration:

```bash
python -m romstab ui dump --json               # active activity, screen [W, H], and clickable/text nodes
python -m romstab ui shot now.png --json       # PNG screenshot + screen dimensions
python -m romstab ui tap --any "(?i)wild life" # tap node matching text or content-desc regex
python -m romstab ui tap --xy 0.5,0.82         # tap normalized (0..1) or raw pixel coordinates
python -m romstab ui wait --any "(?i)stability" --timeout 1800
python -m romstab ui flow 3dmark_wildlife_stress
```

---

## Run Output (`runs/<timestamp>_<device>/`)

| File / Folder | Description |
|---|---|
| `report.html` | Self-contained HTML report with inline SVG charts (temperatures, per-cluster CPU MHz, GPU, battery %, `MemAvailable`, core process VmRSS) shaded by test phase |
| `report.md` | GitHub-flavored Markdown report ready to paste into PRs or release notes |
| `results.json` | Full structured per-test metrics and notes |
| `events_summary.json` | De-duplicated critical/error/warn/avc events with occurrence counts per test and sample lines |
| `logcat.txt`, `dmesg.txt` | Complete raw device logs captured across the entire run (including across reboots) |
| `samples.jsonl` | Raw 5-second telemetry time series |
| `dropbox/` | Tombstones, ANR traces, and `SYSTEM_LAST_KMSG` entries generated during the run |
| `shots/` | Benchmark result screenshots and failure UI dumps |

---

## Scope & Limitations

- **No companion APK required**: GPU 3D stress relies on installed benchmarks (e.g., 3DMark / AnTuTu) and system UI rendering (`gfxinfo`); video playback uses an installed player (`VLC`, `mpv`, `Glimpse`, `Gallery`, etc.).
- **USB vs. Unplugged Sleep**: Forced Doze over USB validates framework idle behavior and screen resume; true kernel suspend (`deep sleep`) and accurate idle battery drain require `--set sleep.unplugged=true`.
- **Hardware & subjective checks**: In-call audio quality, live VoLTE/IMS calls, multi-lens photo quality, fingerprint/FOD ergonomics, live road GPS, banking Play Integrity, and Google CTS Verifier still require human verification—see [docs/ROM_STABILITY_CHECKLIST.md](docs/ROM_STABILITY_CHECKLIST.md).

## License

MIT — see [LICENSE](LICENSE).
