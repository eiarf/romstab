"""Environment / device readiness checks."""
from __future__ import annotations

import re

from . import ui
from .adb import Adb, AdbError
from .apks import find_cached
from .ui import list_flows


def doctor(serial=None, root_mode="auto", apks_dir="apks"):
    checks = []

    def add(name, status, detail=""):
        checks.append({"name": name, "status": status, "detail": detail})

    adb = Adb(serial, root_mode)
    try:
        rc, out, _ = adb.run(["version"], timeout=15)
        add("adb", "ok", "%s | %s" % (adb.path, out.splitlines()[0] if out else "?"))
    except AdbError as e:
        add("adb", "fail", str(e))
        return {"ok": False, "checks": checks}
    try:
        devs = adb.devices()
    except AdbError as e:
        add("devices", "fail", str(e))
        return {"ok": False, "checks": checks}
    add("devices", "ok" if devs else "fail", ", ".join("%s(%s)" % (d["serial"], d["state"]) for d in devs) or "tidak ada")
    for d in devs:
        if d["state"] == "unauthorized":
            add("authorize", "fail", "%s belum di-authorize: terima dialog 'Allow USB debugging' di HP" % d["serial"])
    try:
        adb.resolve_serial()
    except AdbError as e:
        add("device", "fail", str(e))
        return {"ok": False, "checks": checks}
    p = adb.getprop()
    info = {k: p.get(k, "") for k in ("ro.product.model", "ro.product.device", "ro.build.version.release",
                                      "ro.build.type", "ro.build.tags", "ro.build.fingerprint")}
    add("device", "ok", "%s %s Android %s (%s/%s)" % (adb.serial, info["ro.product.model"],
                                                      info["ro.build.version.release"], info["ro.build.type"],
                                                      info["ro.build.tags"]))
    add("transport", "warn" if adb.is_tcp() else "ok",
        "adb Wi-Fi: tes toggle Wi-Fi/airplane dilewati, monkey bisa memutus koneksi" if adb.is_tcp() else "USB")
    rk = adb.detect_root()
    add("root", "ok" if rk else "info", rk or "tidak ada root: dmesg, drop_caches, wakeup_sources & suspend_stats "
                                          "mungkin tidak terbaca (tes tetap jalan)")
    sel = adb.shell("getenforce").strip()
    add("selinux", "ok" if sel == "Enforcing" else "warn", sel)
    cpu = adb.shell("cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq 2>/dev/null").strip()
    add("cpufreq", "ok" if cpu.isdigit() else "warn", ("cpu0 %s kHz" % cpu) if cpu.isdigit() else "tidak terbaca")
    th = adb.shell("dumpsys thermalservice 2>/dev/null | grep -c 'Temperature{'").strip()
    tz = adb.shell("cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null").strip()
    add("thermal", "ok" if (th.isdigit() and int(th) > 0) or tz else "warn",
        "HAL temps: %s, thermal_zone0: %s" % (th, tz or "-"))
    gpu = adb.shell("for f in /sys/class/kgsl/kgsl-3d0/gpu_busy_percentage /sys/kernel/gpu/gpu_busy "
                    "/sys/class/misc/mali0/device/utilization; do [ -r $f ] && echo $f && break; done").strip()
    add("gpu_nodes", "ok" if gpu else "info", gpu or "GPU busy/clock tidak terbaca (grafik GPU kosong)")
    ss = adb.shell("cat /sys/power/suspend_stats/success 2>/dev/null").strip()
    add("suspend_stats", "ok" if ss.isdigit() else "info", ("success=" + ss) if ss.isdigit() else "tidak terbaca tanpa root")
    nodes = ui.dump(adb, retries=2)
    add("uiautomator", "ok" if nodes is not None else "warn",
        ("%d node" % len(nodes)) if nodes is not None else "uiautomator dump gagal (layar terkunci?)")
    lock = adb.shell("cmd lock_settings verify 2>&1").strip()
    secure = "verified successfully" not in lock
    add("screen_lock", "warn" if secure else "ok",
        "PIN/pola aktif: matikan agar tes UI & pasca-reboot otomatis" if secure else "tidak ada kunci aman")
    bat = adb.shell("dumpsys battery | grep -m1 ' level:'")
    m = re.search(r"(\d+)", bat)
    lvl = int(m.group(1)) if m else None
    add("battery", "warn" if lvl is not None and lvl < 40 else "ok",
        "%s%%%s" % (lvl, " (charge dulu untuk run panjang)" if lvl is not None and lvl < 40 else ""))
    df = adb.shell("df -k /data 2>/dev/null | tail -n 1").split()
    try:
        gb = int(df[3]) / 1048576.0
        add("storage", "ok" if gb > 4 else "warn", "%.1f GB bebas di /data" % gb)
    except (IndexError, ValueError):
        add("storage", "info", "tidak terbaca")
    pk = adb.shell("pm list packages", timeout=60)
    installed = {l.split(":", 1)[1].strip() for l in pk.splitlines() if l.startswith("package:")}
    flows = list_flows()
    for name, f in flows.items():
        pkg = f.get("package")
        if pkg:
            if pkg in installed:
                add("flow:" + name, "ok", "terinstall di device (%s)" % pkg)
            elif find_cached(apks_dir, pkg):
                add("flow:" + name, "ok", "siap auto-install dari cache %s (%s)" % (apks_dir, pkg))
            else:
                add("flow:" + name, "info", "belum ada (%s) -> `romstab apks status`" % pkg)
    ok = not any(c["status"] == "fail" for c in checks)
    return {"ok": ok, "device": info, "serial": adb.serial, "checks": checks}
