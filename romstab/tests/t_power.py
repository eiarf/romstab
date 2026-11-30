"""Power tests: suspend/Doze/idle drain and reboot loop."""
from __future__ import annotations

import re
import time

from ..adb import AdbError
from ..context import poll
from .t_system import BAD_BOOT


def _suspend_stats(ctx):
    out = ctx.sh("cat /sys/power/suspend_stats/success /sys/power/suspend_stats/fail 2>/dev/null")
    vals = [int(x) for x in out.split() if x.isdigit()]
    if len(vals) >= 2:
        return {"success": vals[0], "fail": vals[1]}
    if ctx.adb.has_root:
        out = ctx.sh("cat /sys/kernel/debug/suspend_stats 2>/dev/null || cat /d/suspend_stats 2>/dev/null", root=True)
        m1 = re.search(r"^success:\s*(\d+)", out, re.M)
        m2 = re.search(r"^fail:\s*(\d+)", out, re.M)
        if m1:
            return {"success": int(m1.group(1)), "fail": int(m2.group(1)) if m2 else 0}
    return None


def _wakeups(ctx):
    out = ctx.sh('for w in /sys/class/wakeup/wakeup*; do echo "$(cat $w/name 2>/dev/null)|'
                 '$(cat $w/active_count 2>/dev/null)|$(cat $w/total_time_ms 2>/dev/null)"; done', timeout=90)
    d = {}
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] and parts[1].isdigit():
            d[parts[0]] = (int(parts[1]), int(parts[2]) if parts[2].isdigit() else 0)
    if not d and ctx.adb.has_root:
        out = ctx.sh("cat /sys/kernel/debug/wakeup_sources 2>/dev/null", root=True, timeout=60)
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 7 and parts[1].isdigit() and parts[6].isdigit():
                d[parts[0]] = (int(parts[1]), int(parts[6]))
    return d


def _battery(ctx):
    out = ctx.sh("dumpsys battery")
    lv = re.search(r"^\s*level:\s*(\d+)", out, re.M)
    cc = re.search(r"Charge counter:\s*(\d+)", out)
    return {"level": int(lv.group(1)) if lv else None, "counter_uah": int(cc.group(1)) if cc else None}


def display_state(ctx):
    """Unified display ON/OFF detection across Android 8..17+ (`dumpsys display` + `dumpsys power`).

    Returns (is_on: bool | None, detail: str).
    """
    disp = ctx.sh("dumpsys display 2>/dev/null | grep -m4 -E 'mScreenState=|DisplayState=|Display State=|Display Power: state='",
                  timeout=20)
    m = re.search(r"(?:mScreenState|DisplayState|Display State|Display Power: state)\s*=\s*(\w+)", disp, re.I)
    if m:
        st = m.group(1).upper()
        if st == "ON":
            return True, "display=" + st
        if st in ("OFF", "DOZE", "DOZE_SUSPEND"):
            return False, "display=" + st

    pwr = ctx.sh("dumpsys power 2>/dev/null | grep -m4 -E 'Display Power: state=|mWakefulness='", timeout=20)
    mp = re.search(r"Display Power: state=(\w+)", pwr, re.I)
    if mp:
        st = mp.group(1).upper()
        if st == "ON":
            return True, "power_display=" + st
        if st in ("OFF", "DOZE", "DOZE_SUSPEND"):
            return False, "power_display=" + st
    mw = re.search(r"mWakefulness=(\w+)", pwr)
    if mw:
        wk = mw.group(1)
        if wk == "Awake":
            return True, "wakefulness=" + wk
        if wk in ("Asleep", "Dozing"):
            return False, "wakefulness=" + wk
    return None, "unknown"


def _display_on(ctx):
    on, _ = display_state(ctx)
    return bool(on)


def sleep(ctx, res, p):
    mins = float(p["minutes"])
    unplugged = bool(p["unplugged"])
    b0, s0, w0 = _battery(ctx), _suspend_stats(ctx), _wakeups(ctx)
    t0 = time.time()
    elapsed = None
    ctx.pause_monitors()
    try:
        if not unplugged:
            ctx.sh("dumpsys battery unplug")
            ctx.key("SLEEP")
            time.sleep(3)
            out = ctx.sh("dumpsys deviceidle force-idle deep 2>&1 || dumpsys deviceidle force-idle 2>&1")
            idle = ctx.sh("dumpsys deviceidle get deep").strip()
            res.metrics["doze_start"] = idle
            if idle != "IDLE":
                res.warn("Doze tidak masuk IDLE (state=%s): %s" % (idle, out.strip()[:120]))
            ctx.log("  layar mati + Doze dipaksa; menunggu %.1f menit tanpa trafik adb..." % mins)
            time.sleep(mins * 60)
            res.metrics["doze_end"] = ctx.sh("dumpsys deviceidle get deep").strip()
        else:
            ctx.key("SLEEP")
            ctx.log("  >>> CABUT KABEL USB SEKARANG (menunggu maks 180 detik)")
            if not poll(lambda: not ctx.adb.online(), 180, 2)[0]:
                res.error("Device tidak dicabut dalam 180 detik")
                return
            t_un = time.time()
            ctx.log("  tercabut. Biarkan minimal %.0f menit, lalu colok lagi (menunggu maks %.0f menit)"
                    % (mins, mins + 120))
            if not poll(ctx.adb.online, mins * 60 + 7200, 5)[0]:
                res.error("Device tidak dicolok kembali")
                return
            elapsed = time.time() - t_un
            time.sleep(3)
    finally:
        t1 = time.time()
        try:
            if ctx.adb.online():
                t = time.time()
                ctx.key("WAKEUP")
                ok, lat = poll(lambda: _display_on(ctx), 8, 0.3)
                res.metrics["wake_latency_s"] = round(lat, 2)
                if not ok:
                    res.fail("Layar tidak menyala setelah sleep - masalah resume (display/kernel)")
                ctx.sh("dumpsys deviceidle unforce; dumpsys battery reset")
                ctx.wake_unlock()
        except AdbError:
            pass
        ctx.resume_monitors()
    hours = (elapsed or (t1 - t0)) / 3600.0
    b1, s1, w1 = _battery(ctx), _suspend_stats(ctx), _wakeups(ctx)
    m = {"mode": "unplugged" if unplugged else "usb (Doze dipaksa)", "hours": round(hours, 2)}
    if b0["level"] is not None and b1["level"] is not None:
        m["battery_drop_pct"] = b0["level"] - b1["level"]
        m["drain_pct_per_h"] = round((b0["level"] - b1["level"]) / hours, 2) if hours > 0 else None
    if b0["counter_uah"] and b1["counter_uah"]:
        m["drain_mah"] = round((b0["counter_uah"] - b1["counter_uah"]) / 1000.0, 1)
        m["drain_ma_avg"] = round(m["drain_mah"] / hours, 1) if hours > 0 else None
    if s0 and s1:
        m["suspend_success"] = s1["success"] - s0["success"]
        m["suspend_fail"] = s1["fail"] - s0["fail"]
    if w0 and w1:
        delta = []
        for name, (cnt, tot) in w1.items():
            c0, t0w = w0.get(name, (0, 0))
            if tot - t0w > 0 or cnt - c0 > 0:
                delta.append((name, cnt - c0, tot - t0w))
        delta.sort(key=lambda x: -x[2])
        m["top_wakeups"] = [{"name": n, "count": c, "ms": t} for n, c, t in delta[:10]]
    res.metrics.update(m)
    if unplugged:
        rate = m.get("drain_pct_per_h")
        if rate is not None and rate > float(p["drain_warn_pct_h"]):
            res.warn("Idle drain %.2f%%/jam (> %s%%/jam)" % (rate, p["drain_warn_pct_h"]))
        if m.get("suspend_success") == 0:
            res.warn("Tidak pernah suspend (deep sleep) selama dicabut - cek wakelock di top_wakeups")
    else:
        if m.get("suspend_success") == 0:
            res.info("0 suspend saat USB tercolok (wajar di banyak device). Untuk tes deep sleep asli pakai sleep.unplugged=true")
    if m.get("suspend_fail", 0) > max(5, m.get("suspend_success", 0)):
        res.warn("Suspend gagal %d kali (lebih banyak dari sukses)" % m["suspend_fail"])
    if s0 is None:
        res.info("suspend_stats tidak bisa dibaca (perlu root/debugfs)")
    drop_str = ("%s%%" % m["battery_drop_pct"]) if m.get("battery_drop_pct") is not None else "n/a"
    res.metrics["summary"] = "%s, %.2f jam, drop %s, suspend ok %s / gagal %s" % (
        m["mode"], hours, drop_str, m.get("suspend_success"), m.get("suspend_fail"))


def reboot(ctx, res, p):
    n = int(p["cycles"])
    runs = []
    for i in range(n):
        bid0 = ctx.adb.boot_id()
        ctx.log("  reboot %d/%d" % (i + 1, n))
        with ctx.expect_reboot():
            t0 = time.time()
            ctx.adb.reboot()
            poll(lambda: not ctx.adb.online() or ctx.adb.boot_id() not in ("", bid0), 120, 1)
            el = ctx.adb.wait_boot(timeout=int(p["boot_timeout"]), old_boot_id=bid0)
            if el is None:
                res.fail("Tidak selesai boot dalam %ss pada siklus %d (bootloop/hang)" % (p["boot_timeout"], i + 1))
                break
            total = time.time() - t0
            ctx.adb.after_reboot()
        bid1 = ctx.adb.boot_id()
        reason = ctx.adb.getprop("sys.boot.reason")
        ev = ctx.sh("logcat -b events -d 2>/dev/null | grep boot_progress_enable_screen | tail -n 1")
        m = re.search(r"boot_progress_enable_screen\s*:?\s*\[?(\d+)", ev)
        time.sleep(float(p["settle_s"]))
        props = ctx.adb.getprop()
        restarting = sorted(k[9:] for k, v in props.items() if k.startswith("init.svc.") and v == "restarting")
        runs.append({"boot_s": round(total, 1), "reason": reason, "enable_screen_ms": int(m.group(1)) if m else None,
                     "restarting": restarting, "boot_id_changed": bid1 != bid0})
        if bid1 == bid0:
            res.warn("boot_id tidak berubah - reboot tidak terjadi?")
        if restarting:
            res.fail("Setelah boot, service restart-loop: %s" % ", ".join(restarting))
        if reason and BAD_BOOT.search(reason):
            res.warn("sys.boot.reason abnormal setelah reboot: %s" % reason)
        if total > float(p["slow_boot_s"]):
            res.warn("Boot lambat: %.0fs" % total)
        ctx.guard.prepare()
        ctx.wake_unlock()
    res.metrics["runs"] = runs
    times = [r["boot_s"] for r in runs]
    res.metrics["summary"] = "%d/%d boot OK, waktu boot %s" % (
        len(runs), n, ("%.0f-%.0fs" % (min(times), max(times))) if times else "-")


TESTS = {
    "sleep": {"func": sleep, "ui": False,
              "defaults": {"minutes": 15, "unplugged": False, "drain_warn_pct_h": 1.5},
              "desc": "Layar mati + Doze/suspend, cek resume, drain & wakeup source (mode unplugged untuk deep sleep asli)"},
    "reboot": {"func": reboot, "ui": False, "reboot": True,
               "defaults": {"cycles": 3, "boot_timeout": 300, "settle_s": 25, "slow_boot_s": 120},
               "desc": "Reboot berulang: deteksi bootloop, waktu boot, boot reason, service restart"},
}
