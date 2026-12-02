# AGENTS.md — AI Operator Runbook for `romstab`

This repository contains **`romstab`**, a zero-dependency Python + `adb` harness designed to be **operated autonomously by an AI agent** to validate custom Android ROM stability (rendering/jank, CPU/GPU/I/O/RAM stress, 3DMark/AnTuTu/Geekbench UI flows, camera/video encode-decode, radio reconnects, Doze/deep sleep, reboot loops, and continuous `logcat` + `dmesg` + telemetry monitoring).

> **Language rule**: Always reply to the user in the language they used (e.g., Bahasa Indonesia if the user writes in Indonesian).

---

## 1. Non-Negotiable Operating Rules for AI Agents

1. **Zero interactive prompts**: Every `romstab` command is non-interactive and supports `--json` (accepted either before or after the subcommand, e.g. `python -m romstab doctor --json`). Always pass `--json` when parsing output programmatically.
2. **Always run `doctor --json` first** before starting any device test:
   - If `ok == false` (no device, `offline`, `unauthorized`, or multiple devices without `--serial`), **stop and report** the exact blocker to the user.
   - If `screen_lock` is `warn` (PIN/pattern/password enabled) and the planned run includes `reboot` or UI tests, warn the user to disable screen lock temporarily so post-reboot UI tests are not stuck on the keyguard.
   - If `transport` is `warn` (wireless `adb` over TCP/Wi-Fi), note that `toggles` automatically skips Wi-Fi/airplane toggles, and skip `monkey` (`--skip monkey`) unless connected via USB.
3. **Run suites asynchronously in the background**:
   - Suites take minutes to hours (`quick` ~35–45m, `standard` ~2.5–3.5h, `soak` N hours). Launch `run` as a background task, wait for completion notifications or check progress periodically via `python -m romstab status --json`. **Never** poll in a tight shell `sleep` loop.
4. **Human-in-the-loop test (`sleep.unplugged=true`)**:
   - Default `sleep` tests forced Doze over USB cleanly without human action.
   - Only pass `--set sleep.unplugged=true` (true hardware suspend / unplugged idle drain) when the user explicitly agrees and is physically next to the cable to unplug within 180s and replug afterward.
5. **Diagnose with `triage --json`, NOT by reading raw `logcat.txt`**:
   - Raw `logcat.txt` can exceed 50–200 MB. Always run `python -m romstab triage --json` first (~3–8 KB output with P0 blockers, P1 warnings, surrounding log context, and root-cause hints), then drill down with `python -m romstab logs --grep "<regex>" --context 4 --json` only when needed.
6. **Protect user data**: Never run `fastboot erase`, `recovery --wipe_data`, or `pm clear` on user apps. Default `monkey` only targets safe system utility packages.

---

## 2. Command Reference (Cross-Platform)

Run from repository root using `python -m romstab` (Windows/Linux/macOS), `.\romstab.cmd` (Windows), or `./romstab.sh` (Linux/macOS):

| Goal | Command |
|---|---|
| Offline self-check (no phone needed) | `python -m romstab selftest --json` |
| Pre-flight device & app readiness | `python -m romstab doctor --json` |
| List all 15 tests, 5 suites, & 7 flows | `python -m romstab list --json` |
| Check local `./apks` cache & sources | `python -m romstab apks status --json` |
| Auto-download official APKs (VLC/mpv/GPSTest/AnTuTu) | `python -m romstab apks fetch --preset essential --json` |
| Backup installed benchmark split APKs from phone | `python -m romstab apks backup --json` |
| Install Play Store benchmarks on GApps ROM + backup | `python -m romstab apks play-install --json` |
| Install cached `.apk`/split/`.apks`/`.xapk`/`.apkm` | `python -m romstab apks install --json` |
| Quick full-subsystem sweep (~40m) | `python -m romstab run --suite quick` |
| Release validation (~3h + 3DMark) | `python -m romstab run --suite standard` |
| Run all cached/installed benchmarks | `python -m romstab run --suite bench --auto-fetch` |
| Overnight endurance soak (e.g. 8h) | `python -m romstab run --suite soak --hours 8` |
| Specific tests + parameter override | `python -m romstab run --tests cpu,camera,video --set cpu.minutes=10 --set camera.cycles=30` |
| Run 3DMark / Geekbench / AnTuTu | `python -m romstab run --tests bench --flows 3dmark_wildlife_stress` |
| Live progress of running/latest run | `python -m romstab status --json` |
| **Compact AI root-cause diagnosis** | `python -m romstab triage [run_dir] --json` |
| **Compare Stock vs Custom / N-1 vs N** | `python -m romstab compare <baseline_dir> [candidate_dir] --json` |
| Targeted regex/category log search | `python -m romstab logs [run_dir] --grep "avc:\|CamX\|Fatal" --context 4 --json` |
| Regenerate `report.md` & `report.html` | `python -m romstab report [run_dir] --json` |

### Exit Codes (`run`)
- `0` = `PASS` (or all selected tests `SKIP`)
- `1` = `WARN` (minor/major warnings, SELinux denials, app crashes, thermal/jank warnings)
- `2` = `FAIL` (P0 blocker: SELinux permissive, init restart loop, core/HAL crash, kernel panic, watchdog, unexpected reboot, bootloop, storage mismatch, broken wake/Wi-Fi/camera)
- `3` = `ERROR` / aborted
- `4` = device offline / unauthorized / missing run directory
- `5` = invalid CLI arguments

---

## 3. Driving & Calibrating 3rd-Party Benchmark Apps (`apks`, `ui`, & `flows/`)

Built-in flow templates live in `romstab/flows/`:
- `3dmark_wildlife_stress` (`com.futuremark.dmandroid.application`)
- `3dmark_wildlife` (`com.futuremark.dmandroid.application`)
- `pcmark_work` (`com.futuremark.pcmark.android.benchmark`)
- `geekbench6_cpu` (`com.primatelabs.geekbench6`)
- `androbench` (`com.andromeda.androbench2`)
- `cpu_throttling_test` (`skynet.cputhrottlingtest`)
- `antutu` (`com.antutu.ABenchMark` + `com.antutu.benchmark.full`)

### Automatic Upfront APK Provisioning, Fallback, & Thermal/Battery Guards
- **Upfront APK setup & fallback (enabled by default)**: At the start of `romstab run` (and inside `bench`), `romstab` automatically installs cached APKs from `./apks/`, downloads official-direct apps (`vlc`, `mpv`, `antutu`), and selects `antutu_3d_lite` vs `antutu_3d` based on device RAM (`<= 3.5 GB`), OpenGL ES (`< 3.2`), and Vulkan support. If a requested `play_or_cache` flow (e.g. `3dmark_wildlife_stress` in `standard`) is unavailable and `auto_fetch` is active, `bench` automatically falls back to `antutu` instead of skipping.
- **Multi-Stage `adb` Auto-Recovery**: Transient USB gadget resets (e.g. `dwc3` glitches under camera/CPU load) are automatically healed via Stage 1 (`adb reconnect offline` / `adb reconnect`) and Stage 2 (`adb kill-server` + `adb start-server`) inside `ctx.sh()`, background telemetry sampling, and pre-test `ensure_online()`—recording a `WARN` (`usb_disconnect`) instead of prematurely declaring `device_lost` and skipping the rest of the suite.
- **Thermal & Battery Early-Stop Guard + Cooldown**: Heavy/media tests (`cpu`, `thermal_loop`, `bench`, `monkey`, `camera`, `video`) emit progress + thermal heartbeats every `20s`, enforce `svc power stayon usb`, abort cleanly (`WARN`) before OS thermal shutdown (`--max-th-status 5` default `EMERGENCY`, `--max-cpu-temp 98` sustained `> 30s` + instant `min(103, max_cpu_temp+5)`, `--max-bat-temp 46`, `skin >= 48°C`, or `bat.level < 20%`), and run an inter-test cooldown (`--cooldown-cpu 65`, max `120s`). On older SoCs whose ROM maps `th_status=5` aggressively around `80°C` (well below `105°C` shutdown), pass `--max-th-status 6 --max-cpu-temp 94` when full-length stress/benchmark runs are desired.

Because benchmark apps change button labels across updates, **if `bench` reports `flow gagal di step N`**:

1. Inspect the failure artifacts saved automatically in `runs/<run>/shots/`:
   - `<flow>_fail_stepN.png` (visual screenshot at failure)
   - `<flow>_fail_stepN_ui.json` (compact UI node list at failure)
2. Drive the live screen directly to calibrate or complete setup (e.g. EULA / DLC test download):
   ```bash
   python -m romstab ui launch com.futuremark.dmandroid.application
   python -m romstab ui dump --json              # returns {"top": ..., "screen": [W, H], "nodes": [...]}
   python -m romstab ui shot shots/live.png --json
   python -m romstab ui tap --any "(?i)wild life"
   python -m romstab ui tap --xy 0.5,0.82 --json # supports 0..1 normalized coords OR pixel X,Y
   python -m romstab ui swipe up
   python -m romstab ui key BACK
   python -m romstab ui wait --any "(?i)stability|score" --timeout 1800 --json
   ```
3. Update the flow JSON (or create `./flows/<custom>.json`), test the flow standalone with `python -m romstab ui flow <name> --json`, then re-run under full telemetry/crash monitoring via `python -m romstab run --tests bench --flows <name>`.

### Flow Step Schema (`romstab/flows/*.json`)
- `{"action": "launch", "package": "..."}` / `{"action": "stop"}`
- `{"action": "sleep", "sec": 5}`
- `{"action": "tap", "any"|"text"|"desc"|"id": "<regex>", "timeout": 20, "scroll": true, "nth": 0, "optional": true}`
- `{"action": "tap_xy", "x": 0.5, "y": 0.85}` (`0..1` relative to screen size, or raw pixels)
- `{"action": "swipe", "dir": "up"|"down"|"left"|"right", "ms": 300}` / `{"action": "key", "key": "BACK"}` / `{"action": "text", "value": "..."}`
- `{"action": "wait", "any": "<regex>", "timeout": 300, "poll": 5, "gone": false}`
- `{"action": "monitor_until", "any": "<regex>", "timeout": 2700, "poll": 30}` — waits through 3D rendering (where `uiautomator dump` may return `None`) AND fails immediately with `crashed: true` if the app PID dies or exits back to the home launcher 3 polls in a row.
- `{"action": "screenshot", "name": "result"}`
- `{"action": "extract", "fields": {"metric_name": "<regex with capture group 1>"}}`

---

## 4. Reporting Results to the User

After any run finishes:
1. Run `python -m romstab triage --json`.
2. Present a clear verdict (`PASS` / `WARN` / `FAIL`, and whether `release_ready` is true), list **P0 blockers** and **P1 warnings** with concrete ROM-tree causes (e.g. missing vendor blob, sepolicy denial, HAL restart, thermal config), and link to `report.html` and `report.md`.
3. For manual items that cannot be automated over `adb` alone (call audio quality, VoLTE call placement, cellular mobility, fingerprint FOD optics, GPS road test, CTS Verifier), point the user to [docs/ROM_STABILITY_CHECKLIST.md](docs/ROM_STABILITY_CHECKLIST.md).
