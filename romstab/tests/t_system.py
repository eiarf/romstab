"""System-level tests: sanity, app launch, UI rendering/jank, screen on/off, rotation."""
from __future__ import annotations

import re
import statistics
import time

from ..adb import AdbError

BAD_BOOT = re.compile(r"panic|watchdog|wdog|wdt|hw_reset|thermal|oops|bark|bite|abnormal|crash|ramdump|hard,|"
                      r"rescue|longkey|longpress|ota_failed|security", re.I)

LAUNCH_CANDIDATES = [
    "com.android.settings", "com.android.calculator2", "com.google.android.calculator", "com.android.deskclock",
    "com.google.android.deskclock", "com.android.contacts", "com.google.android.contacts",
    "com.android.documentsui", "com.google.android.documentsui", "com.android.dialer", "com.google.android.dialer",
    "com.android.messaging", "com.google.android.apps.messaging", "org.lineageos.jelly", "com.android.chrome",
    "org.lineageos.glimpse", "com.android.gallery3d", "com.google.android.apps.photos",
]


def _med(xs):
    return int(statistics.median(xs)) if xs else None


def _battery(ctx):
    out = ctx.sh("dumpsys battery")
    d = {}
    for k, key in (("level", "level"), ("health", "health"), ("temperature", "temp")):
        m = re.search(r"^\s*%s:\s*(-?\d+)" % k, out, re.M)
        if m:
            d[key] = int(m.group(1)) / (10.0 if key == "temp" else 1)
    return d


# ===================================================================== sanity
def sanity(ctx, res, p):
    props = ctx.adb.getprop()
    keys = ["ro.product.manufacturer", "ro.product.model", "ro.product.device", "ro.build.fingerprint",
            "ro.build.version.release", "ro.build.version.sdk", "ro.build.version.security_patch",
            "ro.vendor.build.security_patch", "ro.build.type", "ro.build.tags", "ro.build.date",
            "ro.boot.verifiedbootstate", "ro.boot.flash.locked", "ro.modversion", "ro.lineage.version",
            "ro.board.platform", "ro.soc.model", "gsm.version.baseband", "ro.hardware.vulkan", "ro.hardware.egl",
            "ro.crypto.type", "ro.crypto.state", "sys.boot.reason", "ro.boot.bootreason", "ro.treble.enabled",
            "ro.product.first_api_level", "ro.vndk.version", "ro.kernel.version"]
    res.metrics["props"] = {k: props[k] for k in keys if props.get(k)}
    sel = ctx.sh("getenforce").strip()
    res.metrics["selinux"] = sel
    if sel.lower() != "enforcing":
        res.fail("SELinux = %s (harus Enforcing)" % (sel or "?"))
    tags = props.get("ro.build.tags", "")
    if "test-keys" in tags:
        res.warn("Build ditandatangani test-keys (bukan release-keys)")
    restarting = sorted(k[len("init.svc."):] for k, v in props.items() if k.startswith("init.svc.") and v == "restarting")
    res.metrics["services_restarting"] = restarting
    if restarting:
        res.fail("Service dalam restart loop: " + ", ".join(restarting))
    br = props.get("sys.boot.reason", "")
    if br and BAD_BOOT.search(br):
        res.warn("Boot terakhir abnormal: sys.boot.reason=" + br)
    hist = [h.strip() for h in ctx.sh("getprop persist.sys.boot.reason.history").splitlines() if h.strip()]
    res.metrics["boot_history"] = hist[:10]
    bad = [h for h in hist if BAD_BOOT.search(h.rsplit(",", 1)[0])]
    if bad:
        res.info("Riwayat boot abnormal (bisa dari build sebelumnya): " + "; ".join(bad[:5]))
    res.metrics["kernel"] = ctx.sh("uname -a").strip()
    res.metrics["kernel_tainted"] = ctx.sh("cat /proc/sys/kernel/tainted 2>/dev/null").strip()
    df = ctx.sh("df -k /data 2>/dev/null | tail -n 1").split()
    try:
        free_gb = int(df[3]) / 1048576.0
        res.metrics["data_free_gb"] = round(free_gb, 1)
        if free_gb < 3:
            res.warn("Sisa storage /data hanya %.1f GB" % free_gb)
    except (IndexError, ValueError):
        pass
    res.metrics["battery"] = _battery(ctx)
    res.metrics["gles"] = ctx.sh("dumpsys SurfaceFlinger 2>/dev/null | grep -m1 GLES").strip()
    lock = ctx.sh("cmd lock_settings verify 2>&1").strip()
    res.metrics["secure_lock"] = "verified successfully" not in lock
    if res.metrics["secure_lock"]:
        res.info("Screen lock aman (PIN/pola) aktif. Matikan supaya tes UI otomatis tetap jalan setelah reboot.")
    db = ctx.dropbox_snapshot()
    hist_tags = {}
    for k, n in db.items():
        tag = k.split("|", 1)[1]
        if re.search(r"crash|anr|tombstone|watchdog|RESTART|KMSG", tag, re.I):
            hist_tags[tag] = hist_tags.get(tag, 0) + n
    res.metrics["dropbox_history"] = hist_tags
    res.metrics["root"] = ctx.adb.root_kind or "none"
    res.metrics["cpu_topology"] = ctx.topology
    res.metrics["summary"] = "SELinux %s | %s | %s | restart-loop: %d | root: %s" % (
        sel, tags or "?", props.get("ro.build.type", "?"), len(restarting), ctx.adb.root_kind or "none")


# ===================================================================== launch
def _am_start_w(ctx, comp):
    out = ctx.sh("am start -W -n %s" % comp, timeout=60)
    if re.search(r"^Error", out, re.M):
        return None
    m = re.search(r"TotalTime:\s*(\d+)", out)
    return int(m.group(1)) if m else None


def launch(ctx, res, p):
    apps = p.get("apps") or []
    if isinstance(apps, str):
        apps = [a for a in apps.split(",") if a]
    if not apps:
        ctx.refresh_installed()
        apps = [a for a in LAUNCH_CANDIDATES if a in ctx.installed][: int(p["max_apps"])]
    out = {}
    for pkg in apps:
        comp = ctx.resolve_launcher(pkg)
        if not comp:
            continue
        cold, hot, errs = [], [], 0
        for _ in range(int(p["rounds"])):
            ctx.sh("am force-stop %s" % pkg)
            time.sleep(1)
            t = _am_start_w(ctx, comp)
            if t is None:
                errs += 1
            else:
                cold.append(t)
            time.sleep(1.5)
            ctx.home()
            time.sleep(1)
            t = _am_start_w(ctx, comp)
            if t is not None:
                hot.append(t)
            time.sleep(1)
            ctx.home()
            time.sleep(0.8)
        out[pkg] = {"cold_ms": _med(cold), "hot_ms": _med(hot), "cold_all": cold, "errors": errs}
        if errs:
            res.warn("%s: %d kali gagal launch" % (pkg, errs))
        if cold and _med(cold) > int(p["cold_warn_ms"]):
            res.warn("%s: cold start lambat (median %d ms)" % (pkg, _med(cold)))
    if not out:
        res.skip("Tidak ada aplikasi yang bisa diluncurkan")
    res.metrics["apps"] = out
    res.metrics["summary"] = ", ".join("%s cold %s/hot %s ms" % (k.split(".")[-1], v["cold_ms"], v["hot_ms"])
                                       for k, v in out.items())


# ================================================================== ui_render
def _gfx_reset(ctx, pkg):
    ctx.sh("dumpsys gfxinfo %s reset >/dev/null 2>&1" % pkg, timeout=30)


def _gfx(ctx, pkg):
    out = ctx.sh("dumpsys gfxinfo %s" % pkg, timeout=30)
    d = {}
    m = re.search(r"Total frames rendered:\s*(\d+)", out)
    if m:
        d["frames"] = int(m.group(1))
    m = re.search(r"Janky frames:\s*(\d+)\s*\(([\d.]+)%\)", out)
    if m:
        d["janky"], d["jank_pct"] = int(m.group(1)), float(m.group(2))
    for pct in (50, 90, 95, 99):
        m = re.search(r"%dth percentile:\s*(\d+)ms" % pct, out)
        if m:
            d["p%d_ms" % pct] = int(m.group(1))
    return d


def ui_render(ctx, res, p):
    rounds = int(p["rounds"])
    w, h = ctx.screen
    scen = {}
    # 1. Settings scrolling
    ctx.sh("am start -a android.settings.SETTINGS")
    time.sleep(2.5)
    _gfx_reset(ctx, "com.android.settings")
    for _ in range(rounds):
        ctx.swipe_dir("up", 180)
        ctx.swipe_dir("up", 180)
        ctx.swipe_dir("down", 180)
        ctx.swipe_dir("down", 180)
    scen["settings_scroll"] = _gfx(ctx, "com.android.settings")
    ctx.home()
    time.sleep(1)
    # 2. Notification shade & quick settings
    _gfx_reset(ctx, "com.android.systemui")
    for _ in range(rounds):
        ctx.sh("cmd statusbar expand-notifications")
        time.sleep(0.8)
        ctx.sh("cmd statusbar expand-settings")
        time.sleep(0.8)
        ctx.sh("cmd statusbar collapse")
        time.sleep(0.8)
    scen["systemui_shade"] = _gfx(ctx, "com.android.systemui")
    # 3. Launcher: recents + app drawer
    hp = ctx.home_package()
    if hp:
        _gfx_reset(ctx, hp)
        for _ in range(rounds):
            ctx.key("APP_SWITCH")
            time.sleep(1.3)
            ctx.home()
            time.sleep(1)
            ctx.swipe(w // 2, int(h * 0.92), w // 2, int(h * 0.35), 250)
            time.sleep(1.2)
            ctx.home()
            time.sleep(1)
        scen["launcher_" + hp] = _gfx(ctx, hp)
    res.metrics["scenarios"] = scen
    parts = []
    for name, d in scen.items():
        if not d.get("frames"):
            res.info("%s: tidak ada data frame (gfxinfo kosong)" % name)
            continue
        parts.append("%s jank %.1f%% p90 %sms" % (name, d.get("jank_pct", 0), d.get("p90_ms", "?")))
        if d["frames"] >= 30 and d.get("jank_pct", 0) > float(p["jank_warn_pct"]):
            res.warn("%s: jank %.1f%% (> %s%%)" % (name, d["jank_pct"], p["jank_warn_pct"]))
        if d.get("p99_ms", 0) >= int(p["p99_warn_ms"]):
            res.warn("%s: p99 frame time %d ms (stutter berat)" % (name, d["p99_ms"]))
    res.metrics["summary"] = "; ".join(parts)


# ===================================================================== screen
def _power_state(ctx):
    out = ctx.sh("{ dumpsys power; dumpsys display; } 2>/dev/null | "
                 "grep -E 'mWakefulness=|Display Power: state=|mScreenState=|Display State='", timeout=20)
    w = re.search(r"mWakefulness=(\w+)", out)
    d = re.search(r"(?:Display Power: state=|mScreenState=|Display State=)(\w+)", out)
    wv = w.group(1) if w else "?"
    dv = d.group(1).upper() if d else ("ON" if wv == "Awake" else ("OFF" if wv in ("Asleep", "Dozing") else "?"))
    return wv, dv


def screen(ctx, res, p):
    n = int(p["cycles"])
    off_fail = on_fail = 0
    lat = []
    for i in range(n):
        ctx.key("SLEEP")
        time.sleep(float(p["off_s"]))
        w, d = _power_state(ctx)
        if w == "Awake" and d == "ON":
            off_fail += 1
        t = time.time()
        ctx.key("WAKEUP")
        ok = False
        while time.time() - t < 6:
            w, d = _power_state(ctx)
            if w == "Awake" and d == "ON":
                ok = True
                break
            time.sleep(0.3)
        if ok:
            lat.append(time.time() - t)
        else:
            on_fail += 1
            ctx.log("  siklus %d: layar TIDAK menyala (wakefulness=%s display=%s)" % (i + 1, w, d))
            ctx.key("WAKEUP")
        time.sleep(float(p["on_s"]))
        if ctx.device_lost:
            break
    ctx.wake_unlock()
    res.metrics.update({"cycles": n, "wake_fail": on_fail, "sleep_fail": off_fail,
                        "wake_detect_median_s": round(statistics.median(lat), 2) if lat else None})
    if on_fail:
        res.fail("Layar gagal menyala %d/%d kali" % (on_fail, n))
    if off_fail:
        res.warn("Layar gagal mati %d/%d kali" % (off_fail, n))
    res.metrics["summary"] = "%d siklus, gagal nyala %d, gagal mati %d" % (n, on_fail, off_fail)


# =================================================================== rotation
def _rotation(ctx):
    out = ctx.sh("dumpsys display | grep -m1 mOverrideDisplayInfo", timeout=20)
    m = re.search(r"rotation (\d)", out)
    if not m:
        out = ctx.sh("dumpsys input | grep -m1 -E 'SurfaceOrientation|orientation='", timeout=20)
        m = re.search(r"(?:SurfaceOrientation|orientation)[:=]\s*(\d)", out)
    return int(m.group(1)) if m else None


def rotation(ctx, res, p):
    ctx.sh("am start -a android.settings.SETTINGS")
    time.sleep(2)
    ctx.sh("settings put system accelerometer_rotation 0")
    seq = [1, 0, 3, 0]
    mism = unknown = total = 0
    for _ in range(int(p["cycles"])):
        for r in seq:
            ctx.sh("settings put system user_rotation %d" % r)
            time.sleep(float(p["settle_s"]))
            cur = _rotation(ctx)
            total += 1
            if cur is None:
                unknown += 1
            elif cur != r:
                mism += 1
        if ctx.device_lost:
            break
    ctx.sh("settings put system user_rotation 0")
    time.sleep(1)
    ctx.home()
    res.metrics.update({"rotations": total, "mismatch": mism, "unknown": unknown})
    if unknown == total:
        res.info("Tidak bisa membaca rotasi dari dumpsys; hanya stress (cek crash/jank di events)")
    elif mism:
        res.warn("Rotasi tidak sesuai %d/%d kali" % (mism, total))
    res.metrics["summary"] = "%d rotasi, mismatch %d" % (total, mism)


TESTS = {
    "sanity": {"func": sanity, "ui": False, "defaults": {},
               "desc": "Cek dasar: SELinux, release-keys, service restart-loop, boot reason, storage, info build"},
    "launch": {"func": launch, "defaults": {"rounds": 3, "max_apps": 6, "apps": "", "cold_warn_ms": 3000},
               "desc": "Waktu cold/hot start aplikasi sistem (am start -W)"},
    "ui_render": {"func": ui_render, "defaults": {"rounds": 8, "jank_warn_pct": 30, "p99_warn_ms": 150},
                  "desc": "Rendering UI: scroll Settings, notification shade, recents/app drawer (gfxinfo jank)"},
    "screen": {"func": screen, "defaults": {"cycles": 50, "off_s": 1.5, "on_s": 1.0},
               "desc": "Siklus layar mati/nyala berulang (display/touch/resume path)"},
    "rotation": {"func": rotation, "defaults": {"cycles": 10, "settle_s": 1.5},
                 "desc": "Rotasi layar berulang 0/90/270"},
}
