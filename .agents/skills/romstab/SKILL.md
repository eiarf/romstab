---
name: romstab
description: >-
  Run automated custom Android ROM stability, stress, rendering, media, connectivity, power, and 3DMark/AnTuTu/Geekbench benchmark tests over adb using romstab, calibrate benchmark UI flows, triage crashes/SELinux denials/throttling, and compare ROM builds. Activate whenever the user asks to test a connected Android device/ROM, run stability or benchmark suites, inspect test runs, or diagnose ROM stability issues in this workspace.
---

# `romstab` Autonomous ROM Testing Skill

Use this skill to execute, monitor, calibrate, and diagnose custom Android ROM stability tests without manual user effort.

## Step-by-Step Workflow

### 1. Pre-Flight Check (Mandatory)
Run from the repository root:
```bash
python -m romstab doctor --json
```
- **`ok: false`**: Stop immediately and tell the user what to fix (plug USB cable, accept *Allow USB debugging* dialog on phone, or specify `-s <serial>` if multiple phones are attached).
- **`screen_lock: warn`**: Warn the user to set Screen Lock to *None / Swipe* before running `reboot` or unattended UI tests.
- **`transport: warn` (adb over Wi-Fi)**: `toggles` automatically skips Wi-Fi/airplane; also pass `--skip monkey` so random taps cannot toggle Wi-Fi off.
- **Benchmark checks (`flow:*`)**: `doctor` shows whether each of the 7 benchmark flows (`3dmark_wildlife`, `3dmark_wildlife_stress`, `pcmark_work`, `geekbench6_cpu`, `androbench`, `cpu_throttling_test`, `antutu`) is already on-device or cached in `./apks/` for automatic installation.
  - Missing official-direct apps (`vlc`, `mpv`, `gpstest`, `antutu`, `antutu_3d`): run `python -m romstab apks fetch --preset essential` (or `--apps antutu,antutu_3d`) or pass `--auto-fetch` to `run`.
  - Missing Play-Store-only apps (`3dmark`, `pcmark`, `geekbench6`, `androbench`, `cpu_throttling`): if Google Play is signed in on the phone, run `python -m romstab apks play-install` (which installs and backs up split APKs to `./apks/`); otherwise point the user to `apks/README.md` or pull once from a reference phone via `python -m romstab apks backup`.

### 2. Choose & Launch the Test Run (Background)
Select the lightest command that satisfies the user's goal:
- **Fast full health check (~35–45 min)**: `python -m romstab run --suite quick`
- **Full release gate (~2.5–3.5 hr)**: `python -m romstab run --suite standard`
- **Overnight endurance soak**: `python -m romstab run --suite soak --hours 8`
- **Targeted subsystem**: `python -m romstab run --tests <t1,t2> --set <test.param=val>`
  - Available tests (`17`): `sanity`, `hardware`, `launch`, `ui_render`, `screen`, `rotation`, `toggles`, `camera`, `video`, `memory`, `io`, `thermal_loop`, `cpu`, `bench`, `monkey`, `sleep`, `reboot`.
  - **`hardware` (included automatically in `quick` and `standard`)**: Verifies all declared sensors & live sensor event streams, turns Bluetooth on at both phone and host laptop/PC to perform over-the-air discovery + SDP + live RFCOMM socket connection (`[ACL BR/EDR:Y]`), and checks Wi-Fi/DNS/LAN, GNSS/GPS (`gpsd`), 48 kHz PCM Audio DAC & mic routing, vibrator, brightness ramp, flash unit, multitouch, NFC, IR, fingerprint HAL, Widevine DRM, and Keystore/TEE.
  - **Automatic APK provisioning & benchmark fallback**: `romstab run` provisions needed APKs upfront (from `./apks/`, official HTTPS download, or signed-in Google Play Store). When a requested `play_or_cache` flow (e.g., `3dmark_wildlife_stress` in `standard`) is absent and `auto_fetch` is active, `bench` automatically falls back to `antutu` (pairing `antutu_3d_lite` on `RAM <= 3.5 GB` / `OpenGL ES < 3.2` / non-Vulkan devices, or `antutu_3d` otherwise).
  - **Thermal, battery, & stay-awake defaults**:
    - USB charging remains **enabled** by default (`pause_charging=False`) so VBUS supports power draw and `svc power stayon usb` keeps the screen awake (pass `--pause-charging` only to opt in).
    - `check_safety_guard` aborts heavy/media tests (`cpu`, `thermal_loop`, `bench`, `monkey`, `camera`, `video`) cleanly (`WARN`) before shutdown when `th_status >= 5` (`--max-th-status`, default `5=EMERGENCY`), `temps.cpu >= 98.0°C` sustained `> 30s` (`--max-cpu-temp`; immediate ceiling `min(103.0, max_cpu_temp + 5.0)`), `temps.battery >= 46.0°C` (`--max-bat-temp`), `temps.skin >= 48.0°C`, or `bat.level < 20%`.
    - **Devices with aggressive `EMERGENCY` (`th_status=5`) around `80°C`** (e.g., older Exynos like `zeroflte` whose `SHUTDOWN` is `105°C`): if the user wants heavy tests to run full duration without stopping at `80°C`, pass `--max-th-status 6 --max-cpu-temp 94` (stops sustained `> 30s` at `94°C`, instant at `99°C`, or at `th_status=6`, while keeping battery & cooldown guards active).
    - `cooldown_if_hot` automatically waits between heavy tests (`cpu`, `thermal_loop`, `bench`, `monkey`, `camera`, `video`) until `temps.cpu < 65.0°C` (`--cooldown-cpu`, max `120s`).
    - **Automatic `adb` transport recovery**: If a transient USB gadget reset (e.g., `dwc3`) drops `adb` mid-test, `romstab` automatically runs Stage 1 (`adb reconnect`) and Stage 2 (`adb kill-server` + `adb start-server`), logging `WARN` (`usb_disconnect`) and continuing the suite rather than skipping remaining tests.
- **True unplugged deep-sleep test**: Only use `--tests sleep --set sleep.unplugged=true --set sleep.minutes=60` if the user explicitly confirms they are ready to unplug USB now and replug later.

Launch `run` as a background command with a completion notification / timer, and check progress when needed via:
```bash
python -m romstab status --json
```

### 3. Calibrate Benchmark UI Flows If Needed
If `bench` warns that a flow failed at step `N`:
1. Inspect `runs/<run>/shots/<flow>_fail_stepN.png` and `<flow>_fail_stepN_ui.json`.
2. Inspect and interact with the live screen:
   ```bash
   python -m romstab ui dump --json
   python -m romstab ui shot runs/cal.png --json
   python -m romstab ui tap --any "(?i)wild life" --json
   python -m romstab ui tap --xy 0.5,0.82 --json
   ```
3. Edit `romstab/flows/<flow>.json` (or write `flows/<custom>.json`), verify with `python -m romstab ui flow <flow> --json`, then re-run `python -m romstab run --tests bench --flows <flow>`.

### 4. Post-Run Triage & Root-Cause Mapping
1. Run the token-efficient diagnostic summary (do **not** read raw `logcat.txt` directly):
   ```bash
   python -m romstab triage --json
   ```
2. If comparing against Stock ROM or a previous build:
   ```bash
   python -m romstab compare <baseline_run_dir> <candidate_run_dir> --json
   ```
3. If deeper log lines are needed around a specific failure:
   ```bash
   python -m romstab logs --grep "<regex>" --context 5 --limit 30 --json
   ```
4. Map findings to concrete Android ROM source tree fixes using [rom_triage_guide.md](./references/rom_triage_guide.md) and report the verdict (`PASS` / `WARN` / `FAIL`), P0 blockers, P1 warnings, and links to `report.html` and `report.md`.
