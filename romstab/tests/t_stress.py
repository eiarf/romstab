"""Stress tests: CPU/thermal, storage I/O + integrity, memory pressure, monkey."""
from __future__ import annotations

import re
import subprocess
import threading
import time

from ..adb import AdbError


# ======================================================================== cpu
def cpu(ctx, res, p):
    dur = int(float(p["minutes"]) * 60)
    step_s = min(30, max(3, dur))
    rest_s = int(p.get("rest_s", 4)) if dur >= 45 else 0
    n = sum(len(c["cpus"]) for c in ctx.topology.values()) or int(ctx.sh("nproc").strip() or 8)
    tool = ctx.sh("for t in sha256sum md5sum; do command -v $t >/dev/null 2>&1 && echo $t && break; done").strip()
    worker = ("%s /dev/zero >/dev/null 2>&1 &" % tool) if tool else "while :; do :; done &"
    cleanup = ("pkill -f '%s /dev/zero'" % tool) if tool else "true"
    ctx.log("  %d thread stepped stress (%s) total %ds (burst %ds + jeda %ds)" % (n, tool or "busy-loop", dur, step_s, rest_s))
    t0 = time.time()
    last_hb = t0
    worked = 0.0
    cutoff_msg = ""
    guard_state = {}
    with ctx.stress_power_guard():
        while worked < dur and not ctx.device_lost:
            burst = min(step_s, max(1, int(dur - worked)))
            script = ("pids=''; i=0; while [ $i -lt %d ]; do %s pids=\"$pids $!\"; i=$((i+1)); done; "
                      "sleep %d; kill $pids 2>/dev/null; wait 2>/dev/null; echo DONE" % (n, worker, burst))
            tb = time.time()
            proc = subprocess.Popen(ctx.adb.base() + ["shell", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                while proc.poll() is None:
                    hot, reason = ctx.check_safety_guard(guard_state)
                    if hot:
                        cutoff_msg = reason
                        break
                    now = time.time()
                    if now - last_hb >= 20.0:
                        last_hb = now
                        ctx.heartbeat("cpu", now - t0, dur)
                    if now - tb > burst + 30 or ctx.device_lost:
                        break
                    time.sleep(2.5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    ctx.sh(cleanup + " 2>/dev/null", timeout=15)
                except AdbError:
                    pass
            worked += time.time() - tb
            if cutoff_msg:
                ctx.log("  [SAFETY GUARD] menghentikan cpu stress lebih awal: %s" % cutoff_msg)
                break
            if rest_s and worked < dur:
                time.sleep(rest_s)
    t1 = time.time()
    if cutoff_msg:
        res.warn("Dihentikan lebih awal oleh safety guard (%s)" % cutoff_msg)
    elif worked < dur * 0.8:
        res.fail("Stress berhenti lebih awal (%.0fs dari %ds) - device hilang/reboot?" % (worked, dur))
    samples = ctx.samples_between(t0, t1)
    freq = ctx.freq_analysis(samples)
    th = ctx.thermal_summary(samples)
    res.metrics.update({"threads": n, "worker": tool or "busy-loop", "freq": freq, "thermal": th,
                        "safety_cutoff": cutoff_msg or None,
                        "min_online_cpus": min((sum(1 for v in s.get("online", {}).values() if v)
                                                for s in samples if not s.get("offline")), default=None)})
    for name, f in freq.items():
        if f.get("sustained_pct") is not None and f["sustained_pct"] < float(p["sustain_warn_pct"]):
            res.warn("%s: sustained hanya %.0f%% dari max (%d->%d MHz) - throttling berat"
                     % (name, f["sustained_pct"], f["first_mhz"], f["last_mhz"]))
    if not freq:
        res.info("Frekuensi CPU tidak terbaca (cpufreq tidak bisa diakses shell)")
    res.metrics["summary"] = "; ".join("%s %s%%" % (k.split("@")[0], v.get("sustained_pct")) for k, v in freq.items()) + \
        (" | max cpu %s°C, bat %s°C" % (th.get("max_cpu_c", "?"), th.get("max_battery_c", "?")))


# =============================================================== thermal_loop
def _burst_score(ctx, tool, mb=192, workers=4):
    """Run a short fixed-work hash burst and return aggregate MB/s throughput."""
    cmd = ("pids=''; i=0; while [ $i -lt %d ]; do dd if=/dev/zero bs=1048576 count=%d 2>/dev/null | %s >/dev/null 2>&1 & "
           "pids=\"$pids $!\"; i=$((i+1)); done; wait $pids" % (workers, mb, tool))
    rc, sec = _timed(ctx, cmd, timeout=90)
    if rc == 0 and sec and sec > 0:
        return round((workers * mb) / sec, 1)
    return None


def thermal_loop(ctx, res, p):
    """3DMark/PCMark-style multi-loop realistic thermal test: UI render + HW video encode + video decode + short burst."""
    from .t_media import _media_uri, _pick_player
    from .t_system import _gfx, _gfx_reset

    loops = int(p["loops"])
    enc_s = int(p["encode_s"])
    play_s = int(p["play_s"])
    cool_s = float(p["cooldown_s"])
    mb = int(p["burst_mb"])
    tool = "sha256sum" if ctx.sh("command -v sha256sum").strip() else "md5sum"
    d = "/sdcard/Movies/romstab"
    ctx.sh("mkdir -p %s" % d)
    player = _pick_player(ctx, "")
    if player:
        for perm in ("READ_MEDIA_VIDEO", "READ_EXTERNAL_STORAGE", "POST_NOTIFICATIONS"):
            ctx.sh("pm grant %s android.permission.%s 2>/dev/null" % (player, perm))

    loop_rows = []
    cutoff_msg = ""
    guard_state = {}
    t0 = time.time()
    last_hb = t0
    with ctx.stress_power_guard():
        for idx in range(1, loops + 1):
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                break
            lt0 = time.time()
            clip = "%s/tloop_%d.mp4" % (d, idx % 2)
            # Phase A: UI scroll/shade rendering + simultaneous hardware video encode
            ctx.sh("am start -a android.settings.SETTINGS >/dev/null 2>&1")
            time.sleep(1.0)
            _gfx_reset(ctx, "com.android.settings")
            rec_cmd = "screenrecord --bit-rate 16000000 --time-limit %d --size 1280x720 %s" % (enc_s, clip)
            proc = subprocess.Popen(ctx.adb.base() + ["shell", rec_cmd],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            te = time.time()
            while proc.poll() is None and time.time() - te < enc_s + 15:
                hot, reason = ctx.check_safety_guard(guard_state)
                if hot:
                    cutoff_msg = reason
                    proc.kill()
                    try:
                        ctx.sh("pkill -INT screenrecord 2>/dev/null", timeout=10)
                    except AdbError:
                        pass
                    break
                now = time.time()
                if now - last_hb >= 20.0:
                    last_hb = now
                    ctx.heartbeat("thermal_loop", now - t0)
                try:
                    ctx.swipe_dir("up", 200)
                    ctx.swipe_dir("down", 200)
                except AdbError:
                    pass
                time.sleep(0.25)
            if proc.poll() is None:
                proc.kill()
            gfx = _gfx(ctx, "com.android.settings")
            if cutoff_msg:
                break

            # Phase B: Video decode playback (if player available) + short fixed compute burst
            if player and play_s > 0:
                uri = _media_uri(ctx, clip)
                ctx.sh("am start -a android.intent.action.VIEW --grant-read-uri-permission -d '%s' -t video/mp4 -p %s "
                       ">/dev/null 2>&1" % (uri, player))
                time.sleep(min(2.0, play_s * 0.3))
            tput = _burst_score(ctx, tool, mb=mb, workers=4)
            if player and play_s > 3:
                time.sleep(max(0.5, play_s - 4.0))
                ctx.sh("am force-stop %s 2>/dev/null" % player)
            ctx.home()

            snap = ctx.latest_sample() or {}
            temps = snap.get("temps") or {}
            row = {
                "loop": idx,
                "sec": round(time.time() - lt0, 1),
                "throughput_mb_s": tput,
                "jank_pct": gfx.get("jank_pct"),
                "p90_ms": gfx.get("p90_ms"),
                "cpu_c": temps.get("cpu"),
                "bat_c": temps.get("battery"),
            }
            loop_rows.append(row)
            ctx.log("  loop %d/%d: %s MB/s | jank %s%% | cpu %s°C bat %s°C" % (
                idx, loops, tput or "?", row["jank_pct"] if row["jank_pct"] is not None else "?",
                row["cpu_c"] or "?", row["bat_c"] or "?"))
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                break
            if idx < loops and cool_s > 0:
                time.sleep(cool_s)

    try:
        ctx.sh("rm -f %s/tloop_*.mp4" % d, timeout=20)
    except AdbError:
        pass
    t1 = time.time()
    tputs = [r["throughput_mb_s"] for r in loop_rows if r.get("throughput_mb_s")]
    best = max(tputs) if tputs else None
    tail = (sum(tputs[-2:]) / len(tputs[-2:])) if len(tputs) >= 2 else (tputs[-1] if tputs else None)
    stab_pct = round(100.0 * tail / best, 1) if (best and tail) else None
    th = ctx.thermal_summary(ctx.samples_between(t0, t1))
    res.metrics.update({
        "loops_requested": loops, "loops_completed": len(loop_rows), "player": player or None,
        "best_mb_s": best, "last_mb_s": round(tail, 1) if tail else None, "stability_pct": stab_pct,
        "safety_cutoff": cutoff_msg or None, "thermal": th, "loops": loop_rows,
    })
    if cutoff_msg:
        ctx.log("  [SAFETY GUARD] menghentikan thermal_loop lebih awal: %s" % cutoff_msg)
        res.warn("Thermal loop dihentikan lebih awal oleh safety guard (%s) pada loop %d/%d"
                 % (cutoff_msg, len(loop_rows), loops))
    elif stab_pct is not None and stab_pct < float(p["stability_warn_pct"]):
        res.warn("Loop stability rendah: %.1f%% (< %s%%) — performa turun tajam saat hangat"
                 % (stab_pct, p["stability_warn_pct"]))
    res.metrics["summary"] = "%d/%d loop | stability %s%% | max cpu %s°C, bat %s°C" % (
        len(loop_rows), loops, stab_pct if stab_pct is not None else "n/a",
        th.get("max_cpu_c", "?"), th.get("max_battery_c", "?"))


# ========================================================================= io
def _timed(ctx, cmd, timeout):
    """Run `cmd` on device and measure wall time via /proc/uptime in Python (avoids 32-bit mksh overflow)."""
    out = ctx.sh(
        'u0=$(cut -d" " -f1 /proc/uptime 2>/dev/null || date +%%s); '
        '%s >/dev/null 2>&1; rc=$?; sync; '
        'u1=$(cut -d" " -f1 /proc/uptime 2>/dev/null || date +%%s); '
        'echo "@RC $rc @U0 $u0 @U1 $u1"' % cmd,
        timeout=timeout,
    )
    m = re.search(r"@RC (\d+) @U0 ([\d.]+) @U1 ([\d.]+)", out)
    if m:
        return int(m.group(1)), max(0.01, float(m.group(3)) - float(m.group(2)))
    m2 = re.search(r"@RC (\d+) @NS (\d+)", out)
    if m2:
        return int(m2.group(1)), max(0.01, int(m2.group(2)) / 1e9)
    return None, None


def _hash(ctx, path, tool, root):
    out = ctx.sh("%s %s 2>/dev/null" % (tool, path), timeout=600, root=root).split()
    return out[0] if out else ""


def io(ctx, res, p):
    d = "/data/local/tmp/romstab_io"
    size = int(p["size_mb"])
    root = ctx.adb.has_root
    df = ctx.sh("df -k /data/local/tmp 2>/dev/null | tail -n 1").split()
    try:
        avail_mb = int(df[3]) // 1024
        if avail_mb < size * 3 + 512:
            size = max(64, (avail_mb - 512) // 3)
            res.info("Storage terbatas, ukuran file diturunkan ke %d MB" % size)
    except (IndexError, ValueError):
        pass
    tool = "sha256sum" if ctx.sh("command -v sha256sum").strip() else "md5sum"
    drop = "echo 3 > /proc/sys/vm/drop_caches"
    ctx.sh("rm -rf %s; mkdir -p %s" % (d, d))
    m = {"size_mb": size}
    try:
        rc, sec = _timed(ctx, "dd if=/dev/zero of=%s/w.bin bs=1048576 count=%d" % (d, size), size // 5 + 300)
        if rc == 0 and sec:
            m["seq_write_mb_s"] = round(size / sec, 1)
        else:
            res.fail("Tulis sequential gagal (rc=%s)" % rc)
        if root:
            ctx.sh(drop, root=True)
        rc, sec = _timed(ctx, "dd if=%s/w.bin of=/dev/null bs=1048576" % d, size // 5 + 300)
        if rc == 0 and sec:
            m["seq_read_mb_s"] = round(size / sec, 1)
            m["read_cached"] = not root
        rc, sec = _timed(ctx, "cd %s && i=0; while [ $i -lt 2000 ]; do echo $i > f$i; i=$((i+1)); done; rm -f f*" % d, 300)
        if sec:
            m["small_files_2000_s"] = round(sec, 2)
        mism = 0
        for c in range(int(p["cycles"])):
            ctx.sh("dd if=/dev/urandom of=%s/a.bin bs=1048576 count=%d 2>/dev/null; cp %s/a.bin %s/b.bin; sync"
                   % (d, min(size, 512), d, d), timeout=900)
            if root:
                ctx.sh(drop, root=True)
            ha, hb = _hash(ctx, d + "/a.bin", tool, False), _hash(ctx, d + "/b.bin", tool, False)
            if not ha or ha != hb:
                mism += 1
                res.fail("Integritas data GAGAL pada siklus %d (%s beda: %s vs %s)" % (c + 1, tool, ha[:12], hb[:12]))
            ctx.sh("rm -f %s/a.bin %s/b.bin" % (d, d))
        m["integrity_cycles"] = int(p["cycles"])
        m["integrity_mismatch"] = mism
    finally:
        try:
            ctx.sh("rm -rf %s" % d, timeout=120)
        except AdbError:
            pass
    res.metrics.update(m)
    res.metrics["summary"] = "write %s MB/s, read %s MB/s%s, integrity %d/%d OK" % (
        m.get("seq_write_mb_s"), m.get("seq_read_mb_s"), " (cached)" if m.get("read_cached") else "",
        m.get("integrity_cycles", 0) - m.get("integrity_mismatch", 0), m.get("integrity_cycles", 0))


# ===================================================================== memory
SKIP_LAUNCH = re.compile(r"setupwizard|\.stk|provision|packageinstaller|camera|aperture|snapcam|gcam|"
                         r"\.dialer|telecom|emergency|romstab", re.I)


def _launcher_comps(ctx):
    out = ctx.sh("cmd package query-activities --brief -a android.intent.action.MAIN "
                 "-c android.intent.category.LAUNCHER", timeout=60)
    seen, comps = set(), []
    for line in out.splitlines():
        s = line.strip()
        if re.match(r"^[\w.]+/[\w.$]+$", s):
            pkg = s.split("/")[0]
            if pkg not in seen:
                seen.add(pkg)
                comps.append(s)
    return comps


def memory(ctx, res, p):
    hp = ctx.home_package()
    comps = [c for c in _launcher_comps(ctx) if not SKIP_LAUNCH.search(c) and c.split("/")[0] != hp]
    comps = sorted(comps)[: int(p["apps"])]
    if len(comps) < 3:
        res.skip("Aplikasi launcher terlalu sedikit (%d)" % len(comps))
    pkgs = [c.split("/")[0] for c in comps]
    home_pid0 = ctx.pidof(hp) if hp else ""
    t0 = time.time()
    for c in comps:
        ctx.sh("am start -n %s" % c, timeout=30)
        time.sleep(float(p["dwell_s"]))
        ctx.home()
        time.sleep(0.8)
    time.sleep(2)
    alive = [k for k in pkgs if ctx.pidof(k)]
    states = {}
    for c in comps:
        out = ctx.sh("am start -W -n %s" % c, timeout=60)
        m = re.search(r"LaunchState:\s*(\w+)", out)
        states[c.split("/")[0]] = m.group(1) if m else "?"
        time.sleep(1.2)
        ctx.home()
        time.sleep(0.5)
    home_pid1 = ctx.pidof(hp) if hp else ""
    for k in pkgs:
        ctx.sh("am force-stop %s" % k)
    samples = ctx.samples_between(t0, time.time())
    avail = [s["mem"].get("MemAvailable") for s in samples if not s.get("offline") and s.get("mem")]
    ev = ctx.events.summary_for(res.name)["by_cat"]
    retention = len(alive) / float(len(pkgs))
    res.metrics.update({"apps": pkgs, "alive_after_round": alive, "retention_pct": round(100 * retention),
                        "relaunch_state": states, "min_mem_available_mb": (min(avail) // 1024) if avail else None,
                        "lmk_kills": ev.get("info:lmk_kill", 0), "am_kills": ev.get("info:am_kill", 0)})
    if hp and home_pid0 and home_pid1 and home_pid0 != home_pid1:
        res.warn("Launcher (%s) ter-kill/restart saat tekanan memori - LMK terlalu agresif?" % hp)
    if retention < float(p["retention_warn"]):
        res.warn("Hanya %d/%d app tetap di memori (multitasking lemah)" % (len(alive), len(pkgs)))
    res.metrics["summary"] = "retensi %d/%d app, LMK kill %d, MemAvailable min %s MB" % (
        len(alive), len(pkgs), res.metrics["lmk_kills"], res.metrics["min_mem_available_mb"])


# ===================================================================== monkey
MONKEY_SAFE = ["com.android.calculator2", "com.google.android.calculator", "com.android.deskclock",
               "com.google.android.deskclock", "com.android.calendar", "org.lineageos.etar",
               "com.google.android.calendar", "org.lineageos.jelly", "com.android.chrome", "org.lineageos.recorder",
               "com.android.soundrecorder"]


def monkey(ctx, res, p):
    pkgs = p.get("packages") or []
    if isinstance(pkgs, str):
        pkgs = [x for x in pkgs.split(",") if x]
    if not pkgs:
        ctx.refresh_installed()
        pkgs = [x for x in MONKEY_SAFE if x in ctx.installed]
        hp = ctx.home_package()
        if hp:
            pkgs.append(hp)
    if not pkgs:
        res.skip("Tidak ada paket aman untuk monkey; set monkey.packages=")
    if ctx.adb.is_tcp():
        res.info("Terhubung via adb Wi-Fi: monkey bisa mematikan Wi-Fi lewat Quick Settings dan memutus koneksi")
    events, thr = int(p["events"]), int(p["throttle_ms"])
    cmd = ("monkey %s -s %d --throttle %d --pct-syskeys 0 --pct-anyevent 0 --ignore-crashes --ignore-timeouts "
           "--ignore-security-exceptions --ignore-native-crashes --monitor-native-crashes -v %d 2>&1"
           % (" ".join("-p " + x for x in pkgs), int(p["seed"]), thr, events))
    est_total = max(10, int(events * (thr / 1000.0 + 0.01)))
    timeout = int(events * (thr / 1000.0 + 0.05)) + 600
    ctx.ensure_awake()

    chunks = []
    proc = subprocess.Popen(ctx.adb.base() + ["shell", cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def _reader():
        try:
            for raw in iter(proc.stdout.readline, b""):
                chunks.append(raw.decode("utf-8", "replace"))
        except Exception:
            pass

    rt = threading.Thread(target=_reader, daemon=True)
    rt.start()
    t0 = time.time()
    last_hb = t0
    cutoff_msg = ""
    guard_state = {}
    try:
        while proc.poll() is None:
            now = time.time()
            hot, reason = ctx.check_safety_guard(guard_state)
            if hot:
                cutoff_msg = reason
                break
            if now - last_hb >= 20.0:
                last_hb = now
                ctx.heartbeat("monkey", now - t0, est_total)
                ctx.ensure_awake()
            if now - t0 > timeout or ctx.device_lost:
                break
            time.sleep(2.5)
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                ctx.sh("pkill -f com.android.commands.monkey 2>/dev/null", timeout=15)
            except AdbError:
                pass
        rt.join(timeout=5.0)
    out = "".join(chunks)
    injected = re.search(r"Events injected:\s*(\d+)", out)
    crashes = re.findall(r"// CRASH: (\S+)", out)
    anrs = re.findall(r"// NOT RESPONDING: (\S+)", out)
    aborted = "Monkey aborted" in out
    ctx.home()
    for x in pkgs:
        ctx.sh("am force-stop %s" % x)
    ctx.guard.restore(final=False)
    ctx.guard.prepare()
    ctx.sh("settings put system accelerometer_rotation 0; settings put system user_rotation 0")
    res.metrics.update({"packages": pkgs, "events_requested": events,
                        "events_injected": int(injected.group(1)) if injected else None,
                        "crashes": crashes, "anrs": anrs, "aborted": aborted,
                        "safety_cutoff": cutoff_msg or None})
    if cutoff_msg:
        ctx.log("  [SAFETY GUARD] monkey dihentikan lebih awal: %s" % cutoff_msg)
        res.warn("Monkey dihentikan lebih awal oleh safety guard (%s)" % cutoff_msg)
    if crashes:
        res.warn("Monkey: crash di %s" % ", ".join(sorted(set(crashes))))
    if anrs:
        res.warn("Monkey: ANR di %s" % ", ".join(sorted(set(anrs))))
    if aborted and not injected and not cutoff_msg:
        res.error("Monkey abort sebelum selesai")
    res.metrics["summary"] = "%s/%d event, crash %d, ANR %d" % (
        res.metrics["events_injected"], events, len(crashes), len(anrs))


TESTS = {
    "cpu": {"func": cpu, "ui": False, "defaults": {"minutes": 4, "rest_s": 4, "sustain_warn_pct": 35},
            "desc": "Stepped burst CPU semua core + rem darurat suhu + pause USB charging"},
    "thermal_loop": {"func": thermal_loop,
                     "defaults": {"loops": 8, "encode_s": 20, "play_s": 12, "burst_mb": 160, "cooldown_s": 5,
                                  "stability_warn_pct": 60},
                     "desc": "Multi-loop realistis ala 3DMark/PCMark (render UI + encode/decode video + burst) + rem darurat suhu"},
    "io": {"func": io, "ui": False, "defaults": {"size_mb": 512, "cycles": 2},
           "desc": "Storage: tulis/baca sequential, small files, cek integritas data (hash)"},
    "memory": {"func": memory, "defaults": {"apps": 15, "dwell_s": 4, "retention_warn": 0.25},
               "desc": "Tekanan RAM: buka banyak app, cek retensi multitasking & LMK kill"},
    "monkey": {"func": monkey, "defaults": {"events": 20000, "throttle_ms": 60, "seed": 1337, "packages": ""},
               "desc": "Monkey random input pada aplikasi aman (crash/ANR hunting)"},
}
