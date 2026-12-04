"""APK manager: official first-party downloader, local cache (.apk/split/.apks/.xapk/.apkm) installer,
device split-APK backup, and optional on-device Google Play Store UI installer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
import zipfile

from . import ui
from .adb import AdbError

UA = "Mozilla/5.0 (compatible; romstab/0.2)"

# Catalog of benchmark & companion apps.
# `official_direct` apps are fetched straight from the vendor's own HTTPS server / official GitHub Releases.
# `play_or_cache` apps are proprietary Play Store apps: install via Play Store (`play-install`), pull once via
# `apks backup`, or drop a signature-verified .apk/.apks/.xapk/.apkm into `./apks/`.
CATALOG = {
    "vlc": {
        "package": "org.videolan.vlc",
        "title": "VLC for Android",
        "role": "Video playback test player (hardware/software decode)",
        "source": "official_direct",
        "preset": "essential",
        "official_page": "https://get.videolan.org/vlc-android/last/",
    },
    "mpv": {
        "package": "is.xyz.mpv",
        "title": "mpv-android",
        "role": "Lightweight open-source video player",
        "source": "official_direct",
        "preset": "essential",
        "gh_repo": "mpv-android/mpv-android",
        "official_page": "https://github.com/mpv-android/mpv-android/releases/latest",
    },
    "gpstest": {
        "package": "com.android.gpstest.osmdroid",
        "alt_packages": ["com.android.gpstest", "dev.barbeau.gpstest"],
        "title": "GPSTest (OSMDroid, no GApps required)",
        "role": "GNSS / GPS multi-constellation & TTFF tester",
        "source": "official_direct",
        "preset": "essential",
        "gh_repo": "barbeau/gpstest",
        "asset_rx": r"osmdroidRelease-.*\.apk$",
        "official_page": "https://github.com/barbeau/gpstest/releases/latest",
    },
    "antutu": {
        "package": "com.antutu.ABenchMark",
        "companion": ["antutu_3d"],
        "title": "AnTuTu Benchmark",
        "role": "Full CPU / GPU / MEM / UX benchmark (~270 MB)",
        "source": "official_direct",
        "preset": "heavy",
        "antutu_rx": r"https?://file\.antutu\.com/[^\s\"'<>\\]*antutu-benchmark-v\d+\.apk",
        "official_page": "https://www.antutu.com/download",
    },
    "antutu_3d": {
        "package": "com.antutu.benchmark.full",
        "title": "AnTuTu 3D Benchmark Plugin",
        "role": "3D GPU scene plugin for AnTuTu (~1.35 GB)",
        "source": "official_direct",
        "preset": "heavy",
        "antutu_rx": r"https?://file\.antutu\.com/[^\s\"'<>\\]*antutu_benchmark_v\d+_3d\.apk",
        "official_page": "https://www.antutu.com/download",
    },
    "antutu_3d_lite": {
        "package": "com.antutu.benchmark.full.lite",
        "title": "AnTuTu 3D Lite Plugin",
        "role": "Lighter 3D GPU plugin for entry-level devices (~550 MB)",
        "source": "official_direct",
        "preset": "optional",
        "antutu_rx": r"https?://file\.antutu\.com/[^\s\"'<>\\]*antutu_benchmark_v\d+_3d_lite\.apk",
        "official_page": "https://www.antutu.com/download",
    },
    "3dmark": {
        "package": "com.futuremark.dmandroid.application",
        "title": "3DMark — The Gamer's Benchmark",
        "role": "Wild Life & Wild Life Stress Test (20 loops GPU stability)",
        "source": "play_or_cache",
        "play_url": "https://play.google.com/store/apps/details?id=com.futuremark.dmandroid.application",
        "verified_mirror": "https://www.apkmirror.com/apk/ul-llc/3dmark-the-gamers-benchmark/",
    },
    "pcmark": {
        "package": "com.futuremark.pcmark.android.benchmark",
        "title": "PCMark for Android Benchmark",
        "role": "Work 3.0 real-world productivity & battery benchmark",
        "source": "play_or_cache",
        "play_url": "https://play.google.com/store/apps/details?id=com.futuremark.pcmark.android.benchmark",
        "verified_mirror": "https://www.apkmirror.com/apk/ul-llc/pcmark-for-android-benchmark/",
    },
    "geekbench6": {
        "package": "com.primatelabs.geekbench6",
        "title": "Geekbench 6",
        "role": "Single-core & Multi-core CPU + GPU compute benchmark",
        "source": "play_or_cache",
        "play_url": "https://play.google.com/store/apps/details?id=com.primatelabs.geekbench6",
        "verified_mirror": "https://www.apkmirror.com/apk/primate-labs-inc/geekbench-6/",
    },
    "androbench": {
        "package": "com.andromeda.androbench2",
        "title": "AndroBench (Storage Benchmark)",
        "role": "UFS/eMMC sequential & random read/write storage benchmark",
        "source": "play_or_cache",
        "play_url": "https://play.google.com/store/apps/details?id=com.andromeda.androbench2",
        "verified_mirror": "https://www.apkmirror.com/?post_type=app_release&searchtype=apk&s=com.andromeda.androbench2",
    },
    "cpu_throttling": {
        "package": "skynet.cputhrottlingtest",
        "title": "CPU Throttling Test",
        "role": "Sustained multi-thread GIPS graph & throttling %",
        "source": "play_or_cache",
        "play_url": "https://play.google.com/store/apps/details?id=skynet.cputhrottlingtest",
        "verified_mirror": "https://www.apkmirror.com/?post_type=app_release&searchtype=apk&s=skynet.cputhrottlingtest",
    },
}

PKG_TO_KEY = {}
for _k, _v in CATALOG.items():
    PKG_TO_KEY[_v["package"]] = _k
    for _alt in _v.get("alt_packages", ()):
        PKG_TO_KEY[_alt] = _k

BUNDLE_EXTS = (".apk", ".apks", ".xapk", ".apkm")


def _http_text(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _download(url, dest, expected_sha256=None, log=None):
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    t0 = time.time()
    last_log = 0.0
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            buf = r.read(1048576)
            if not buf:
                break
            out.write(buf)
            got += len(buf)
            now = time.time()
            if log and now - last_log >= 4.0:
                last_log = now
                if total > 0:
                    log("    %.1f / %.1f MB (%d%%)" % (got / 1048576, total / 1048576, 100 * got // total))
                else:
                    log("    %.1f MB..." % (got / 1048576))
    with open(tmp, "rb") as chk:
        magic = chk.read(4)
    if magic != b"PK\x03\x04":
        os.remove(tmp)
        raise RuntimeError("File yang terunduh bukan APK valid (magic=%r) dari %s" % (magic, url))
    digest = _sha256(tmp)
    if expected_sha256 and digest != expected_sha256.lower():
        os.remove(tmp)
        raise RuntimeError("SHA-256 tidak cocok! dapat=%s ekspektasi=%s" % (digest, expected_sha256))
    os.replace(tmp, dest)
    return {"path": os.path.abspath(dest), "bytes": os.path.getsize(dest), "sha256": digest,
            "sec": round(time.time() - t0, 1)}


# ============================================================ official resolvers
def _resolve_vlc(abi="arm64-v8a"):
    base = "https://get.videolan.org/vlc-android/last/"
    origin = "https://download.videolan.org/pub/videolan/vlc-android/last/"
    body = _http_text(base)
    cands = sorted(set(re.findall(r"VLC-Android-[^\s\"'<>]+-%s\.apk" % re.escape(abi), body)))
    if not cands:
        cands = sorted(set(re.findall(r"VLC-Android-[^\s\"'<>]+\.apk", body)))
    if not cands:
        raise RuntimeError("Tidak menemukan APK VLC di " + base)
    fname = cands[-1]
    sha = None
    try:
        sha_txt = _http_text(origin + fname + ".sha256")
        m = re.search(r"^([0-9a-fA-F]{64})\s+\*?" + re.escape(fname), sha_txt.strip())
        if m:
            sha = m.group(1).lower()
    except Exception:
        pass
    mirror_html = _http_text(base + fname)
    mirrors = re.findall(r"https://[^\s\"'<>]+" + re.escape(fname), mirror_html)
    dl_url = mirrors[0] if mirrors else (origin + fname)
    return dl_url, fname, sha


def _resolve_github(repo, abi="arm64-v8a", asset_rx=None):
    data = json.loads(_http_text("https://api.github.com/repos/%s/releases/latest" % repo))
    assets = [a for a in data.get("assets", []) if a.get("name", "").endswith(".apk")]
    chosen = None
    if asset_rx:
        rx = re.compile(asset_rx)
        chosen = next((a for a in assets if rx.search(a["name"])), None)
    if not chosen:
        chosen = next((a for a in assets if abi in a["name"] and "debug" not in a["name"]), None)
    if not chosen:
        chosen = next((a for a in assets if "universal" in a["name"] and "debug" not in a["name"]), None)
    if not chosen and assets:
        chosen = assets[0]
    if not chosen:
        raise RuntimeError("Tidak ada asset .apk di GitHub release %s" % repo)
    sha = None
    dg = chosen.get("digest") or ""
    if dg.startswith("sha256:"):
        sha = dg.split(":", 1)[1].strip().lower()
    return chosen["browser_download_url"], chosen["name"], sha


def _resolve_antutu(pattern):
    body = _http_text("https://www.antutu.com/download")
    hits = re.findall(pattern, body)
    if not hits:
        raise RuntimeError("Link download AnTuTu tidak ditemukan di antutu.com/download")
    url = hits[0].rstrip("\\")
    return url, os.path.basename(url), None


def resolve_official(key, abi="arm64-v8a"):
    spec = CATALOG[key]
    if spec.get("source") != "official_direct":
        raise ValueError("%s hanya tersedia lewat Google Play / cache lokal" % key)
    if key == "vlc":
        return _resolve_vlc(abi)
    if "gh_repo" in spec:
        return _resolve_github(spec["gh_repo"], abi, spec.get("asset_rx"))
    if "antutu_rx" in spec:
        return _resolve_antutu(spec["antutu_rx"])
    raise ValueError("Tidak ada resolver untuk " + key)


# ============================================================ local cache lookup
def find_cached(apks_dir, key_or_pkg):
    """Return a dict describing cached files for `key_or_pkg` in `apks_dir`, or None."""
    if not os.path.isdir(apks_dir):
        return None
    key = PKG_TO_KEY.get(key_or_pkg, key_or_pkg)
    spec = CATALOG.get(key, {})
    pkg = spec.get("package", key_or_pkg)
    names = {key.lower(), pkg.lower()}
    for alt in spec.get("alt_packages", ()):
        names.add(alt.lower())

    # 1. Dedicated subdirectory: apks/<key>/ or apks/<package>/
    for sub in os.listdir(apks_dir):
        sub_p = os.path.join(apks_dir, sub)
        if os.path.isdir(sub_p) and sub.lower() in names:
            bundles = [os.path.join(sub_p, f) for f in sorted(os.listdir(sub_p))
                       if f.lower().endswith((".apks", ".xapk", ".apkm"))]
            if bundles:
                return {"kind": "bundle", "path": bundles[-1]}
            apks = [os.path.join(sub_p, f) for f in sorted(os.listdir(sub_p)) if f.lower().endswith(".apk")]
            if apks:
                return {"kind": "apks", "paths": apks}

    # 2. Loose file in apks/: e.g. apks/3dmark.xapk or apks/com.primatelabs.geekbench6.apkm
    for f in sorted(os.listdir(apks_dir)):
        fl = f.lower()
        fp = os.path.join(apks_dir, f)
        if os.path.isfile(fp) and fl.endswith(BUNDLE_EXTS):
            stem = os.path.splitext(fl)[0]
            if any(n in stem for n in names):
                if fl.endswith(".apk"):
                    return {"kind": "apks", "paths": [fp]}
                return {"kind": "bundle", "path": fp}
    return None


def cache_status(apks_dir, installed=()):
    installed = set(installed or ())
    out = {}
    for k, spec in CATALOG.items():
        pkgs = [spec["package"]] + list(spec.get("alt_packages", ()))
        on_dev = any(p in installed for p in pkgs)
        cached = find_cached(apks_dir, k)
        out[k] = {
            "package": spec["package"],
            "title": spec["title"],
            "role": spec["role"],
            "source": spec["source"],
            "preset": spec.get("preset"),
            "installed_on_device": on_dev,
            "cached_locally": bool(cached),
            "cache_detail": (cached.get("path") or cached.get("paths")) if cached else None,
            "official_page": spec.get("official_page") or spec.get("play_url"),
            "verified_mirror": spec.get("verified_mirror"),
        }
    return out


# ======================================================== fetch / install / backup
def fetch(apks_dir, keys=None, preset="essential", abi="arm64-v8a", force=False, log=print):
    if keys:
        targets = [PKG_TO_KEY.get(k, k) for k in keys]
    elif preset == "all":
        targets = [k for k, v in CATALOG.items() if v["source"] == "official_direct" and v.get("preset") != "optional"]
    else:
        targets = [k for k, v in CATALOG.items() if v["source"] == "official_direct" and v.get("preset") == preset]
    results = {}
    for k in targets:
        if k not in CATALOG:
            results[k] = {"ok": False, "error": "app tidak dikenal"}
            continue
        spec = CATALOG[k]
        if spec["source"] != "official_direct":
            results[k] = {"ok": False, "skipped": True,
                          "reason": "Hanya tersedia via Google Play (`romstab apks play-install`) atau cache lokal",
                          "play_url": spec.get("play_url"), "verified_mirror": spec.get("verified_mirror")}
            continue
        existing = find_cached(apks_dir, k)
        if existing and not force:
            if log:
                log("[skip] %s sudah ada di cache lokal" % k)
            results[k] = {"ok": True, "cached": True, "detail": existing}
            continue
        try:
            url, fname, sha = resolve_official(k, abi=abi)
            dest = os.path.join(apks_dir, k, fname)
            if log:
                log("[download] %s <- %s%s" % (k, url, " (SHA-256 verified)" if sha else ""))
            info = _download(url, dest, expected_sha256=sha, log=log)
            info["ok"] = True
            info["url"] = url
            info["sha256_verified"] = bool(sha)
            results[k] = info
        except Exception as e:
            results[k] = {"ok": False, "error": str(e)}
            if log:
                log("[FAIL] %s: %s" % (k, e))
    return results


def _install_apk_list(adb, paths, timeout=600):
    if len(paths) == 1:
        rc, out, err = adb.run(["install", "-r", "-g", paths[0]], timeout=timeout)
    else:
        rc, out, err = adb.run(["install-multiple", "-r", "-g"] + list(paths), timeout=timeout)
    ok = rc == 0 and "Success" in out
    return ok, (out + " " + err).strip()[:300]


def install_cached(adb, apks_dir, key_or_pkg, log=None):
    """Install `key_or_pkg` onto `adb` from `apks_dir` (handles .apk, split APKs, .apks, .xapk, .apkm + OBBs)."""
    c = find_cached(apks_dir, key_or_pkg)
    if not c:
        return {"ok": False, "error": "tidak ditemukan di %s" % apks_dir}
    if c["kind"] == "apks":
        if log:
            log("  [apk] meng-install %s (%d file APK)..." % (key_or_pkg, len(c["paths"])))
        ok, msg = _install_apk_list(adb, c["paths"])
        return {"ok": ok, "files": len(c["paths"]), "detail": msg}

    # Bundle (.apks / .xapk / .apkm): standard ZIP archive containing *.apk and optional *.obb
    bpath = c["path"]
    if not zipfile.is_zipfile(bpath):
        return {"ok": False, "error": "%s bukan arsip ZIP standar (jika .apkm terenkripsi, ekstrak/pakai .xapk/.apks)" % bpath}
    tmp = tempfile.mkdtemp(prefix="romstab_bundle_")
    try:
        apk_files, obb_files = [], []
        with zipfile.ZipFile(bpath) as zf:
            for member in zf.namelist():
                low = member.lower()
                if low.endswith(".apk") and not os.path.basename(member).startswith("."):
                    target = os.path.join(tmp, os.path.basename(member))
                    with zf.open(member) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    apk_files.append(target)
                elif low.endswith(".obb"):
                    target = os.path.join(tmp, member.replace("\\", "/").lstrip("/"))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(member) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    obb_files.append((member.replace("\\", "/").lstrip("/"), target))
        if not apk_files:
            return {"ok": False, "error": "tidak ada file .apk di dalam " + bpath}
        if log:
            log("  [apk] meng-install bundle %s (%d split APK, %d OBB)..."
                % (os.path.basename(bpath), len(apk_files), len(obb_files)))
        ok, msg = _install_apk_list(adb, apk_files)
        if ok and obb_files:
            for rel, local_obb in obb_files:
                remote = "/sdcard/" + (rel if rel.lower().startswith("android/obb/") else
                                       "Android/obb/%s/%s" % (key_or_pkg, os.path.basename(rel)))
                adb.shell("mkdir -p " + os.path.dirname(remote))
                adb.push(local_obb, remote, timeout=1200)
        return {"ok": ok, "files": len(apk_files), "obbs": len(obb_files), "detail": msg}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def device_abi(adb):
    abi = adb.getprop("ro.product.cpu.abi") or "arm64-v8a"
    return abi if abi in ("arm64-v8a", "armeabi-v7a", "x86_64", "x86") else "arm64-v8a"


def is_pkg_installed(adb, key_or_pkg, installed=None):
    key = PKG_TO_KEY.get(key_or_pkg, key_or_pkg)
    spec = CATALOG.get(key)
    pkgs = ([spec["package"]] + list(spec.get("alt_packages", ()))) if spec else [key_or_pkg]
    if installed is not None:
        for p in pkgs:
            if p in installed:
                return p
        return None
    for p in pkgs:
        if adb.shell("pm path %s 2>/dev/null" % p, timeout=15).strip().startswith("package:"):
            return p
    return None


def backup_from_device(adb, apks_dir, keys=None, log=print):
    """Pull installed benchmark/companion APKs (including split APKs!) from a reference phone into `apks_dir`."""
    targets = [PKG_TO_KEY.get(k, k) for k in keys] if keys else list(CATALOG.keys())
    out = {}
    for k in targets:
        pkg = is_pkg_installed(adb, k)
        if not pkg and k not in CATALOG and adb.shell("pm path %s 2>/dev/null" % k).strip().startswith("package:"):
            pkg = k
        if not pkg:
            out[k] = {"ok": False, "skipped": True, "reason": "belum terinstall di device"}
            continue
        lines = adb.shell("pm path %s" % pkg, timeout=20).splitlines()
        remote_apks = [l.split(":", 1)[1].strip() for l in lines if l.startswith("package:")]
        dest_dir = os.path.join(apks_dir, k)
        os.makedirs(dest_dir, exist_ok=True)
        for old in os.listdir(dest_dir):
            if old.endswith(".apk"):
                os.remove(os.path.join(dest_dir, old))
        pulled = []
        for idx, rp in enumerate(remote_apks):
            name = os.path.basename(rp)
            if name in pulled:
                name = "%d_%s" % (idx, name)
            lp = os.path.join(dest_dir, name)
            if adb.pull(rp, lp, timeout=600):
                pulled.append(name)
        ok = len(pulled) == len(remote_apks) and len(pulled) > 0
        if log:
            log("[%s] backup %s (%s): %d file -> %s" % ("OK" if ok else "FAIL", k, pkg, len(pulled), dest_dir))
        out[k] = {"ok": ok, "package": pkg, "files": pulled, "dir": os.path.abspath(dest_dir)}
    return out


def play_install(adb, apks_dir, keys, timeout_per_app=600, backup_after=True, log=print):
    """Install apps via the official Google Play Store UI on a GApps device, then back them up to `apks_dir`."""
    if not adb.shell("pm path com.android.vending 2>/dev/null").strip().startswith("package:"):
        return {"ok": False, "error": "Google Play Store (com.android.vending) tidak ada di ROM ini"}
    targets = [PKG_TO_KEY.get(k, k) for k in (keys or [])]
    if not targets:
        targets = [k for k, v in CATALOG.items() if v["source"] == "play_or_cache"]
    results = {}
    adb.shell("input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard", timeout=15)
    for k in targets:
        spec = CATALOG.get(k, {"package": k})
        pkg = spec["package"]
        if is_pkg_installed(adb, k):
            if backup_after and not find_cached(apks_dir, k):
                backup_from_device(adb, apks_dir, [k], log=log)
            results[k] = {"ok": True, "already_installed": True}
            continue
        if log:
            log("[play] membuka Play Store untuk %s (%s)..." % (k, pkg))
        adb.shell("am start -a android.intent.action.VIEW -d 'market://details?id=%s' -p com.android.vending" % pkg)
        time.sleep(4)
        tapped = False
        for _ in range(8):
            nodes = ui.dump(adb, retries=1)
            btn = ui.find(nodes, "any", r"(?i)^(install|instal|pasang)$") if nodes else None
            if btn:
                ui.tap_xy(adb, *btn["center"])
                tapped = True
                break
            if nodes and ui.find(nodes, "any", r"(?i)^(sign in|masuk)$"):
                results[k] = {"ok": False, "error": "Google Play Store belum login akun Google"}
                return {"ok": False, "results": results, "error": "Play Store belum login"}
            time.sleep(2)
        if not tapped:
            results[k] = {"ok": False, "error": "Tombol Install tidak ditemukan di Play Store"}
            continue
        if log:
            log("  menunggu download & install %s dari Play Store..." % k)
        t0 = time.time()
        installed_pkg = None
        while time.time() - t0 < timeout_per_app:
            installed_pkg = is_pkg_installed(adb, k)
            if installed_pkg:
                break
            time.sleep(4)
        if not installed_pkg:
            results[k] = {"ok": False, "error": "timeout %ds menunggu instalasi Play Store" % timeout_per_app}
            continue
        bk = backup_from_device(adb, apks_dir, [k], log=log) if backup_after else {}
        results[k] = {"ok": True, "package": installed_pkg, "backed_up": bk.get(k, {}).get("ok", False)}
    adb.shell("input keyevent KEYCODE_HOME")
    return {"ok": all(v.get("ok") for v in results.values()), "results": results}


def select_antutu_companion(adb):
    """Select `antutu_3d_lite` vs `antutu_3d` based on device RAM, OpenGL ES version, and Vulkan support.

    Uses `antutu_3d_lite` if RAM <= 3.5 GB OR OpenGL ES < 3.2 OR device lacks Vulkan hardware support
    (e.g., Samsung SM-G920F / zeroflte: ~3 GB RAM, Mali-T760 OpenGL ES 3.1, no Vulkan).
    """
    m = re.search(r"MemTotal:\s*(\d+)", adb.shell("grep -m1 MemTotal /proc/meminfo 2>/dev/null", timeout=10))
    mem_kb = int(m.group(1)) if m else 8000000
    low_ram = mem_kb <= int(3.5 * 1024 * 1024)

    gles_prop = adb.getprop("ro.opengles.version")
    gles_lt_32 = False
    if gles_prop.isdigit():
        # Packed (major << 16) | minor: 0x00030002 == 196610 is OpenGL ES 3.2
        gles_lt_32 = int(gles_prop) < 196610
    else:
        sf = adb.shell("dumpsys SurfaceFlinger 2>/dev/null | grep -m1 GLES", timeout=15)
        mg = re.search(r"OpenGL ES (\d+)\.(\d+)", sf)
        if mg:
            gles_lt_32 = (int(mg.group(1)), int(mg.group(2))) < (3, 2)

    vk_prop = adb.getprop("ro.hardware.vulkan")
    feats = adb.shell("pm list features 2>/dev/null | grep -i vulkan", timeout=15)
    has_vulkan = bool(vk_prop) or ("android.hardware.vulkan.version" in feats) or ("android.hardware.vulkan.level" in feats)

    if low_ram or gles_lt_32 or not has_vulkan:
        return "antutu_3d_lite"
    return "antutu_3d"


def _companions_for(adb, key, spec, apks_dir):
    if key == "antutu":
        return [select_antutu_companion(adb)]
    return list(spec.get("companion", ()))


def ensure_package(ctx, pkg, apks_dir="apks", auto_install=True, auto_fetch=True, allow_play=True):
    """Ensure `pkg` (and any companion plugin) is installed on `ctx.adb`. Updates `ctx.installed`."""
    key = PKG_TO_KEY.get(pkg, pkg)
    spec = CATALOG.get(key, {})
    comps = _companions_for(ctx.adb, key, spec, apks_dir)

    found = is_pkg_installed(ctx.adb, pkg, ctx.installed if ctx.installed else None)
    if found:
        if auto_install:
            for comp in comps:
                if not is_pkg_installed(ctx.adb, comp, ctx.installed):
                    if find_cached(apks_dir, comp):
                        install_cached(ctx.adb, apks_dir, comp, log=ctx.log)
                        ctx.refresh_installed()
                    elif auto_fetch and CATALOG.get(comp, {}).get("source") == "official_direct":
                        fetch(apks_dir, keys=[comp], abi=device_abi(ctx.adb), log=ctx.log)
                        if find_cached(apks_dir, comp):
                            install_cached(ctx.adb, apks_dir, comp, log=ctx.log)
                            ctx.refresh_installed()
        return found
    if not auto_install:
        return None

    # 1. Local cache (`./apks/`)
    if find_cached(apks_dir, key):
        r = install_cached(ctx.adb, apks_dir, key, log=ctx.log)
        if r.get("ok"):
            for comp in comps:
                if not is_pkg_installed(ctx.adb, comp):
                    if find_cached(apks_dir, comp):
                        install_cached(ctx.adb, apks_dir, comp, log=ctx.log)
                    elif auto_fetch and CATALOG.get(comp, {}).get("source") == "official_direct":
                        fetch(apks_dir, keys=[comp], abi=device_abi(ctx.adb), log=ctx.log)
                        if find_cached(apks_dir, comp):
                            install_cached(ctx.adb, apks_dir, comp, log=ctx.log)
            ctx.refresh_installed()
            return is_pkg_installed(ctx.adb, pkg, ctx.installed)
        ctx.log("  [warn] gagal auto-install %s dari cache: %s" % (key, r.get("error") or r.get("detail")))

    # 2. Official first-party direct fetch
    if auto_fetch and spec.get("source") == "official_direct":
        abi = device_abi(ctx.adb)
        to_get = [key] + [c for c in comps if CATALOG.get(c, {}).get("source") == "official_direct"]
        fetch(apks_dir, keys=to_get, abi=abi, log=ctx.log)
        if find_cached(apks_dir, key):
            r = install_cached(ctx.adb, apks_dir, key, log=ctx.log)
            for comp in comps:
                if find_cached(apks_dir, comp):
                    install_cached(ctx.adb, apks_dir, comp, log=ctx.log)
            if r.get("ok"):
                ctx.refresh_installed()
                return is_pkg_installed(ctx.adb, pkg, ctx.installed)

    # 3. Official Play Store UI install (if Play Store is present & signed in)
    if allow_play and spec.get("source") == "play_or_cache":
        if is_pkg_installed(ctx.adb, "com.android.vending", ctx.installed):
            pr = play_install(ctx.adb, apks_dir, [key], log=ctx.log)
            if pr.get("results", {}).get(key, {}).get("ok"):
                ctx.refresh_installed()
                return is_pkg_installed(ctx.adb, pkg, ctx.installed)

    return None


def provision_for_plan(ctx, plan_items):
    """Upfront APK provisioning at the start of `romstab run` so missing benchmark/player apps are installed early."""
    if ctx.install_apks == "off":
        return
    if ctx.install_apks == "all":
        for key in CATALOG:
            if find_cached(ctx.apks_dir, key):
                ensure_package(ctx, key, apks_dir=ctx.apks_dir, auto_install=True,
                               auto_fetch=False, allow_play=False)

    need_player = False
    need_gps = False
    bench_flows = []
    for tname, params in plan_items:
        if tname in ("video", "thermal_loop", "hardware"):
            need_player = True
        if tname == "hardware":
            need_gps = True
        if tname == "bench":
            fl = params.get("flows") or "3dmark_wildlife_stress,pcmark_work,geekbench6_cpu,androbench,antutu"
            if isinstance(fl, str):
                bench_flows.extend(x.strip() for x in fl.split(",") if x.strip())
            else:
                bench_flows.extend(fl)

    if need_player and not any(p in ctx.installed for p in ("org.videolan.vlc", "is.xyz.mpv")):
        ctx.log("=== setup: menyiapkan aplikasi video player ===")
        ensure_package(ctx, "vlc", apks_dir=ctx.apks_dir, auto_install=True,
                       auto_fetch=ctx.auto_fetch, allow_play=False)

    if need_gps and "com.android.gpstest.osmdroid" not in ctx.installed:
        ensure_package(ctx, "gpstest", apks_dir=ctx.apks_dir, auto_install=True,
                       auto_fetch=ctx.auto_fetch, allow_play=False)

    if bench_flows:
        ctx.log("=== setup: menyiapkan aplikasi benchmark (%s) ===" % ", ".join(dict.fromkeys(bench_flows)))
        has_vending = "com.android.vending" in ctx.installed
        play_usable = ctx.play_install and has_vending
        if not has_vending:
            ctx.log("  [info] Google Play Store tidak ada di ROM ini (Vanilla): memakai cache ./apks & unduhan resmi langsung")
        seen_pkgs = set()
        any_ready = False
        had_play_only_miss = False
        for fname in dict.fromkeys(bench_flows):
            try:
                flow = ui.load_flow(fname)
            except FileNotFoundError:
                continue
            pkg = flow.get("package")
            if not pkg or pkg in seen_pkgs:
                continue
            seen_pkgs.add(pkg)
            got = ensure_package(ctx, pkg, apks_dir=ctx.apks_dir, auto_install=True,
                                 auto_fetch=ctx.auto_fetch, allow_play=play_usable)
            if got:
                any_ready = True
            else:
                key = PKG_TO_KEY.get(pkg, pkg)
                if CATALOG.get(key, {}).get("source") == "play_or_cache":
                    had_play_only_miss = True
                if play_usable:
                    play_usable = False
        if not any_ready and had_play_only_miss and ctx.auto_fetch:
            ctx.log("  [fallback] app play_or_cache belum tersedia -> menyiapkan fallback resmi: antutu")
            ensure_package(ctx, "com.antutu.ABenchMark", apks_dir=ctx.apks_dir,
                           auto_install=True, auto_fetch=True, allow_play=False)
