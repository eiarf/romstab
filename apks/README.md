# Local APK Cache (`apks/`)

Place benchmark and companion apps in this directory so `romstab` can **automatically install** them onto freshly wiped / clean-flashed custom ROMs (even Vanilla builds with no GApps or Play Store).

All binary files in `apks/` are git-ignored; only this `README.md` is tracked.

---

## Supported Formats

`romstab` automatically detects and installs any of the following layouts:
- **Subfolder of split or single APKs**: `apks/<key_or_package>/*.apk` (installed via `adb install-multiple -r -g`)
- **Single APK**: `apks/<key_or_package>.apk`
- **ZIP-based app bundles** (`.apks`, `.xapk`, unencrypted `.apkm`): `apks/<key_or_package>.xapk` — `romstab` extracts all split `*.apk` files, runs `adb install-multiple -r -g`, and pushes any bundled `*.obb` files to `/sdcard/Android/obb/<package>/`.

---

## 3 Safe Ways to Populate `apks/`

### 1. Direct Official First-Party Auto-Download (`fetch`)
Downloads official vendor/open-source builds over HTTPS and verifies SHA-256 checksums where published:
```bash
# Essential (~65 MB total): VLC (VideoLAN SHA-256), mpv-android (GitHub SHA-256), GPSTest (GitHub SHA-256)
python -m romstab apks fetch --preset essential

# AnTuTu v12 + AnTuTu 3D from official antutu.com CDN (~1.6 GB total)
python -m romstab apks fetch --preset heavy
```

### 2. Pull Once from Any Reference Phone (`backup`)
Install the Play Store benchmarks once on **any** phone (e.g. Stock ROM or a GApps build), then pull the genuine Play-Store-signed base + split APKs to your PC:
```bash
python -m romstab apks backup
```
Or, on a phone that already has Google Play Store signed in, let `romstab` install them from Play Store and back them up automatically:
```bash
python -m romstab apks play-install
```

### 3. Official & Signature-Verified Manual Download Links
If you prefer downloading Play-Store-only bundles manually on your PC, **only** use Google Play or **APKMirror** (which cryptographically verifies original developer signatures against Google Play):

| Key | Package ID | Official Source | Signature-Verified Archive |
|---|---|---|---|
| `3dmark` | `com.futuremark.dmandroid.application` | [Google Play](https://play.google.com/store/apps/details?id=com.futuremark.dmandroid.application) | [APKMirror (UL LLC)](https://www.apkmirror.com/apk/ul-llc/3dmark-the-gamers-benchmark/) |
| `pcmark` | `com.futuremark.pcmark.android.benchmark` | [Google Play](https://play.google.com/store/apps/details?id=com.futuremark.pcmark.android.benchmark) | [APKMirror (UL LLC)](https://www.apkmirror.com/apk/ul-llc/pcmark-for-android-benchmark/) |
| `geekbench6` | `com.primatelabs.geekbench6` | [Google Play](https://play.google.com/store/apps/details?id=com.primatelabs.geekbench6) | [APKMirror (Primate Labs)](https://www.apkmirror.com/apk/primate-labs-inc/geekbench-6/) |
| `androbench` | `com.andromeda.androbench2` | [Google Play](https://play.google.com/store/apps/details?id=com.andromeda.androbench2) | [APKMirror Search](https://www.apkmirror.com/?post_type=app_release&searchtype=apk&s=com.andromeda.androbench2) |
| `cpu_throttling` | `skynet.cputhrottlingtest` | [Google Play](https://play.google.com/store/apps/details?id=skynet.cputhrottlingtest) | [APKMirror Search](https://www.apkmirror.com/?post_type=app_release&searchtype=apk&s=skynet.cputhrottlingtest) |
| `antutu` / `antutu_3d` | `com.antutu.ABenchMark` | [antutu.com/download](https://www.antutu.com/download) (`apks fetch --preset heavy`) | — |
| `vlc` | `org.videolan.vlc` | [get.videolan.org](https://get.videolan.org/vlc-android/last/) (`apks fetch`) | — |
| `mpv` | `is.xyz.mpv` | [GitHub Releases](https://github.com/mpv-android/mpv-android/releases/latest) (`apks fetch`) | — |
| `gpstest` | `com.android.gpstest.osmdroid` | [GitHub Releases](https://github.com/barbeau/gpstest/releases/latest) (`apks fetch`) | — |

Check what is currently cached at any time with:
```bash
python -m romstab apks status
```
