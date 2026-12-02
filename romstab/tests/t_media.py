"""Media tests: camera open/capture loops, video encode (screenrecord) and playback."""
from __future__ import annotations

import os
import re
import subprocess
import time

from ..adb import AdbError
from ..apks import ensure_package

MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm",
        ".3gp": "video/3gpp", ".mov": "video/quicktime", ".ts": "video/mp2t"}
KNOWN_PLAYERS = [
    "org.videolan.vlc", "is.xyz.mpv", "com.mxtech.videoplayer.ad", "com.mxtech.videoplayer.pro",
    "org.lineageos.glimpse", "com.android.gallery3d", "com.google.android.apps.photos",
    "com.google.android.apps.nbu.files", "com.miui.videoplayer",
]


# ===================================================================== camera
def _camera_open(ctx):
    out = ctx.sh("dumpsys media.camera 2>/dev/null", timeout=40)
    i = out.find("Active Camera Clients")
    if i < 0:
        return None
    seg = out[i:i + 2000]
    j = seg.find("]")
    seg = seg[:j] if j > 0 else seg
    return bool(re.search(r"Camera ID:|CameraId|Client Package Name|PID:", seg))


def _camera_hal_pids(ctx):
    out = ctx.sh("ps -A -o PID,NAME | grep -iE 'cameraserver|camera\\.provider|camerahal|camera-provider'", timeout=20)
    d = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            d.setdefault(parts[1].strip(), []).append(parts[0])
    return d


def camera(ctx, res, p):
    comp = ctx.resolve_action("android.media.action.STILL_IMAGE_CAMERA")
    if not comp or "Resolver" in comp:
        res.skip("Tidak ada app kamera default (STILL_IMAGE_CAMERA tidak ter-resolve)")
    pkg = comp.split("/")[0]
    for perm in ("CAMERA", "RECORD_AUDIO", "ACCESS_FINE_LOCATION", "WRITE_EXTERNAL_STORAGE",
                 "READ_MEDIA_IMAGES", "READ_MEDIA_VIDEO", "POST_NOTIFICATIONS"):
        ctx.sh("pm grant %s android.permission.%s 2>/dev/null" % (pkg, perm))
    count_cmd = "find /sdcard/DCIM /sdcard/Pictures -maxdepth 2 -type f 2>/dev/null | wc -l"
    photos0 = int(ctx.sh(count_cmd).strip() or 0)
    hal0 = _camera_hal_pids(ctx)
    n = int(p["cycles"])
    opened = unknown = ran_cycles = 0
    cutoff_msg = ""
    guard_state = {}
    t0 = time.time()
    last_hb = t0
    for i in range(n):
        hot, reason = ctx.check_safety_guard(guard_state)
        if hot:
            cutoff_msg = reason
            break
        now = time.time()
        if now - last_hb >= 20.0:
            last_hb = now
            ctx.heartbeat("camera", now - t0)
        ran_cycles += 1
        ctx.sh("am start -a android.media.action.STILL_IMAGE_CAMERA")
        time.sleep(float(p["open_s"]))
        st = _camera_open(ctx)
        if st is None:
            unknown += 1
        elif st:
            opened += 1
        else:
            ctx.log("  siklus %d: kamera tidak terdeteksi aktif" % (i + 1))
        if p["shutter"]:
            ctx.key("CAMERA")
            time.sleep(2)
        ve = int(p["video_every"])
        if ve and (i + 1) % ve == 0:
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                ctx.sh("am force-stop %s" % pkg)
                break
            ctx.sh("am start -a android.media.action.VIDEO_CAMERA")
            time.sleep(3)
            ctx.key("CAMERA")
            time.sleep(float(p["video_s"]))
            ctx.key("CAMERA")
            time.sleep(2)
        ctx.sh("am force-stop %s" % pkg)
        time.sleep(1.5)
        if ctx.device_lost:
            break
    ctx.sh("am force-stop %s 2>/dev/null" % pkg)
    photos1 = int(ctx.sh(count_cmd).strip() or 0)
    hal1 = _camera_hal_pids(ctx)
    changed = [k for k in hal0 if k in hal1 and sorted(hal0[k]) != sorted(hal1[k])]
    res.metrics.update({"camera_app": pkg, "cycles": n, "cycles_ran": ran_cycles, "opened": opened,
                        "open_unknown": unknown, "new_files": photos1 - photos0,
                        "hal_restarted": changed, "safety_cutoff": cutoff_msg or None})
    if cutoff_msg:
        ctx.log("  [SAFETY GUARD] camera dihentikan lebih awal pada siklus %d/%d: %s" % (ran_cycles, n, cutoff_msg))
        res.warn("Camera dihentikan lebih awal oleh safety guard (%s)" % cutoff_msg)
    if changed:
        res.fail("Proses kamera restart (crash): %s" % ", ".join(changed))
    checked = ran_cycles - unknown
    if checked > 0 and opened == 0:
        res.fail("Kamera tidak pernah terdeteksi terbuka (%d percobaan) - HAL/kamera gagal open" % checked)
    elif checked > 0 and opened < checked:
        res.warn("Kamera hanya terbuka %d/%d kali" % (opened, checked))
    if p["shutter"] and ran_cycles > 0 and not cutoff_msg and photos1 <= photos0:
        res.info("Tidak ada file baru di DCIM/Camera - app kamera mungkin tidak mendukung KEYCODE_CAMERA sebagai shutter")
    res.metrics["summary"] = "%s: open %d/%d (ran %d/%d), file baru %d%s" % (
        pkg, opened, checked, ran_cycles, n, photos1 - photos0,
        " [EARLY-STOP]" if cutoff_msg else "")


# ====================================================================== video
def _record(ctx, path, secs, bitrate, size=None, guard_state=None):
    cmd = "screenrecord --bit-rate %d --time-limit %d %s %s" % (int(bitrate), secs, "--size " + size if size else "", path)
    proc = subprocess.Popen(ctx.adb.base() + ["shell", cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    t0 = time.time()
    cutoff = ""
    while proc.poll() is None and time.time() - t0 < secs + 30:
        if guard_state is not None:
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff = reason
                proc.kill()
                try:
                    ctx.sh("pkill -INT screenrecord 2>/dev/null", timeout=10)
                except AdbError:
                    pass
                break
        try:
            ctx.swipe_dir("up", 300)
            ctx.swipe_dir("down", 300)
        except AdbError:
            pass
        time.sleep(0.3)
    if proc.poll() is None:
        proc.kill()
    out = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
    sz = ctx.sh("stat -c %%s %s 2>/dev/null" % path).strip()
    ok = (not cutoff) and proc.returncode == 0 and sz.isdigit() and int(sz) > 100 * 1024
    return ok, out.strip()[-300:], (int(sz) if sz.isdigit() else 0), cutoff


def _media_uri(ctx, path):
    name = os.path.basename(path)
    real = path.replace("/sdcard/", "/storage/emulated/0/", 1) if path.startswith("/sdcard/") else path
    ctx.sh("content call --uri content://media --method scan_file --arg '%s' >/dev/null 2>&1; "
           "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d 'file://%s' >/dev/null 2>&1"
           % (real, path))
    for _ in range(8):
        out = ctx.sh("content query --uri content://media/external/video/media --projection _id:_display_name 2>/dev/null",
                     timeout=30)
        for m in re.finditer(r"_id=(\d+), _display_name=(.+)$", out, re.M):
            if m.group(2).strip() == name:
                return "content://media/external/video/media/" + m.group(1)
        time.sleep(1)
    return "file://" + path


def _pick_player(ctx, configured):
    if configured:
        if not ctx.is_installed(configured):
            ensure_package(ctx, configured, apks_dir=ctx.apks_dir,
                           auto_install=(ctx.install_apks != "off"),
                           auto_fetch=ctx.auto_fetch, allow_play=ctx.play_install)
        return configured
    ctx.refresh_installed()
    for pkg in ("org.videolan.vlc", "is.xyz.mpv"):
        if pkg in ctx.installed:
            return pkg
    comp = ctx.resolve_action("android.intent.action.VIEW", "-d content://media/external/video/media/1 -t video/mp4")
    if comp and "Resolver" not in comp and "Chooser" not in comp and not comp.startswith("android/"):
        return comp.split("/")[0]
    for pkg in KNOWN_PLAYERS:
        if pkg in ctx.installed:
            return pkg
    # Auto-install VLC or mpv from local ./apks/ cache (or fetch if --auto-fetch is enabled)
    for cand in ("vlc", "mpv"):
        ensured = ensure_package(ctx, cand, apks_dir=ctx.apks_dir,
                                 auto_install=(ctx.install_apks != "off"),
                                 auto_fetch=ctx.auto_fetch, allow_play=False)
        if ensured:
            return ensured
    return ""


def _play(ctx, res, uri, mime, secs, player, label, guard_state=None):
    player = _pick_player(ctx, player)
    if player:
        for perm in ("READ_MEDIA_VIDEO", "READ_EXTERNAL_STORAGE", "POST_NOTIFICATIONS"):
            ctx.sh("pm grant %s android.permission.%s 2>/dev/null" % (player, perm))
    cmd = "am start -W -a android.intent.action.VIEW --grant-read-uri-permission -d '%s' -t %s" % (uri, mime)
    if player:
        cmd += " -p %s" % player
    ctx.sh(cmd, timeout=60)
    time.sleep(4)
    top = ctx.top_activity()
    if "Resolver" in top or "Chooser" in top:
        ctx.key("BACK")
        res.warn("Muncul pemilih aplikasi; set video.player=<package> (mis. org.videolan.vlc) lalu ulangi")
        return None, ""
    pkg = top.split("/")[0] if top else ""
    if not pkg or pkg in ("com.android.systemui",) or pkg == ctx.home_package():
        res.warn("%s: player tidak terbuka (top=%s)" % (label, top or "?"))
        return None, ""
    t0 = time.time()
    t_end = t0 + secs
    last_hb = t0
    died = False
    cutoff = ""
    while time.time() < t_end:
        if guard_state is not None:
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff = reason
                break
        now = time.time()
        if now - last_hb >= 20.0:
            last_hb = now
            ctx.heartbeat("video", now - t0, secs)
            ctx.ensure_awake()
        time.sleep(min(3.0, max(0.5, t_end - time.time())))
        if not ctx.pidof(pkg):
            died = True
            break
    if died and not cutoff:
        res.warn("%s: proses player %s mati saat memutar" % (label, pkg))
    ctx.sh("am force-stop %s" % pkg)
    return {"player": pkg, "uri": uri, "died": died, "safety_cutoff": cutoff or None}, cutoff


def video(ctx, res, p):
    d = "/sdcard/Movies/romstab"
    ctx.sh("mkdir -p %s" % d)
    files, recs = [], []
    guard_state = {}
    cutoff_msg = ""
    rc = int(p["record_count"])
    if rc > 0:
        ctx.sh("am start -a android.settings.SETTINGS")
        time.sleep(2)
        fails = 0
        for i in range(rc):
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                break
            path = "%s/rec_%d.mp4" % (d, i)
            ok, out, sz, cutoff = _record(ctx, path, int(p["record_s"]), p["bitrate"], guard_state=guard_state)
            used = "native"
            if cutoff:
                cutoff_msg = cutoff
                break
            if not ok:
                ok, out, sz, cutoff = _record(ctx, path, int(p["record_s"]), p["bitrate"], "1280x720",
                                              guard_state=guard_state)
                used = "1280x720"
                if cutoff:
                    cutoff_msg = cutoff
                    break
            recs.append({"file": path, "ok": ok, "bytes": sz, "size": used, "out": out if not ok else ""})
            if ok:
                files.append(path)
            else:
                fails += 1
        ctx.home()
        if recs and fails == len(recs) and not cutoff_msg:
            res.fail("screenrecord (hardware encoder) gagal di semua percobaan")
        elif fails and not cutoff_msg:
            res.warn("screenrecord gagal %d/%d" % (fails, len(recs)))
        if any(r["size"] == "1280x720" and r["ok"] for r in recs):
            res.info("screenrecord resolusi native gagal, berhasil di 1280x720")
    local = p.get("video_dir") or ""
    if not cutoff_msg and local and os.path.isdir(local):
        for name in sorted(os.listdir(local)):
            if os.path.splitext(name)[1].lower() in MIME:
                remote = "%s/%s" % (d, name.replace(" ", "_"))
                ctx.log("  push %s" % name)
                ctx.adb.push(os.path.join(local, name), remote, timeout=1800)
                files.append(remote)
    elif local and not cutoff_msg:
        res.warn("video_dir tidak ditemukan: %s" % local)
    plays = []
    player = p.get("player") or ""
    if not cutoff_msg:
        for f in files[: int(p["max_files"])]:
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                break
            uri = _media_uri(ctx, f)
            mime = MIME.get(os.path.splitext(f)[1].lower(), "video/*")
            ctx.log("  putar %s (%ss)" % (os.path.basename(f), p["play_s"]))
            r, cutoff = _play(ctx, res, uri, mime, int(p["play_s"]), player, os.path.basename(f),
                              guard_state=guard_state)
            if r:
                plays.append(r)
            if cutoff:
                cutoff_msg = cutoff
                break
            if r is None and "Resolver" in ctx.top_activity():
                break
    if not cutoff_msg and p.get("youtube"):
        ctx.sh("am start -a android.intent.action.VIEW -d '%s'" % p["youtube"])
        time.sleep(6)
        top = ctx.top_activity()
        pkg = top.split("/")[0] if top else ""
        if pkg:
            ctx.log("  streaming via %s (%ss)" % (pkg, p["play_s"]))
            t_end = time.time() + int(p["play_s"])
            while time.time() < t_end:
                hot, reason = ctx.check_safety_guard(guard_state)
                if hot:
                    cutoff_msg = reason
                    break
                time.sleep(min(5.0, max(0.5, t_end - time.time())))
                if not ctx.pidof(pkg):
                    res.warn("Streaming: %s mati" % pkg)
                    break
            ctx.sh("am force-stop %s" % pkg)
            plays.append({"player": pkg, "uri": p["youtube"]})
    if p.get("cleanup", True):
        ctx.sh("rm -f %s/rec_*.mp4" % d)
    if cutoff_msg:
        ctx.log("  [SAFETY GUARD] video dihentikan lebih awal: %s" % cutoff_msg)
        res.warn("Video dihentikan lebih awal oleh safety guard (%s)" % cutoff_msg)
    ev = ctx.events.summary_for(res.name)["by_cat"]
    media_err = sum(v for k, v in ev.items() if k.endswith(":media_error"))
    res.metrics.update({"recordings": recs, "playback": plays, "media_error_lines": media_err,
                        "safety_cutoff": cutoff_msg or None})
    if not recs and not plays and not cutoff_msg:
        res.skip("Tidak ada yang dites (record_count=0 dan tidak ada video)")
    res.metrics["summary"] = "record %d/%d OK, playback %d file, media error log %d%s" % (
        sum(1 for r in recs if r["ok"]), len(recs), len(plays), media_err,
        " [EARLY-STOP]" if cutoff_msg else "")


TESTS = {
    "camera": {"func": camera, "defaults": {"cycles": 20, "open_s": 4, "shutter": True, "video_every": 5, "video_s": 8},
               "desc": "Buka/tutup kamera berulang, jepret foto & rekam video, deteksi crash HAL/cameraserver"},
    "video": {"func": video, "defaults": {"record_count": 2, "record_s": 45, "bitrate": 20000000, "play_s": 90,
                                          "max_files": 4, "video_dir": "", "player": "", "youtube": "", "cleanup": True},
              "desc": "Encoder (screenrecord) + decoder/playback video lokal/YouTube, deteksi error codec"},
}
