"""Background monitors: logcat/dmesg streams and the periodic device sampler."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict

from .adb import AdbError
from .detect import KTS_RE, LINE_RE, SEV_RANK


# =============================================================================== events
class EventLog:
    """Thread-safe store of classified events, de-duplicated by key and attributed to tests."""

    MAX_UNIQ = 6000

    def __init__(self, run_dir):
        self.lock = threading.Lock()
        self.current_test = "setup"
        self.uniq = {}
        self.by_test = defaultdict(Counter)
        self.frames = Counter()
        self.fh = open(os.path.join(run_dir, "events.jsonl"), "a", encoding="utf-8")

    def add(self, e, test=None):
        with self.lock:
            e.setdefault("t", time.time())
            test = test or e.get("test") or self.current_test
            e["test"] = test
            sev, cat = e["sev"], e["cat"]
            key = e.get("key") or e.get("msg", "")[:120]
            if cat == "frame_skip":
                self.frames[test] += int(e.get("frames", 0))
            uk = "%s|%s|%s" % (sev, cat, key)
            u = self.uniq.get(uk)
            if u is None:
                if len(self.uniq) >= self.MAX_UNIQ and SEV_RANK[sev] == 0:
                    uk = "%s|%s|(other)" % (sev, cat)
                    u = self.uniq.get(uk)
                    key = "(other)"
                if u is None:
                    u = self.uniq[uk] = {"sev": sev, "cat": cat, "key": key, "proc": e.get("proc"), "count": 0,
                                         "first": e["t"], "last": e["t"], "tests": Counter(), "examples": []}
            u["count"] += 1
            u["last"] = e["t"]
            u["tests"][test] += 1
            if len(u["examples"]) < 3:
                u["examples"].append(e.get("msg", "")[:500])
            self.by_test[test][sev + ":" + cat] += 1
            if SEV_RANK[sev] >= 1 and u["count"] <= 20:
                self.fh.write(json.dumps(e, ensure_ascii=False) + "\n")
                self.fh.flush()

    def summary_for(self, test, limit=40):
        with self.lock:
            by_cat = dict(self.by_test.get(test, {}))
            by_sev = Counter()
            for k, v in by_cat.items():
                by_sev[k.split(":")[0]] += v
            uniq = [{"sev": u["sev"], "cat": u["cat"], "key": u["key"], "proc": u["proc"],
                     "count": u["tests"][test], "example": u["examples"][0] if u["examples"] else ""}
                    for u in self.uniq.values() if u["tests"].get(test)]
        uniq.sort(key=lambda x: (-SEV_RANK[x["sev"]], -x["count"]))
        return {"by_sev": dict(by_sev), "by_cat": by_cat, "unique": uniq[:limit],
                "frames_skipped": self.frames.get(test, 0)}

    def totals(self):
        with self.lock:
            c = Counter()
            for u in self.uniq.values():
                c[u["sev"]] += u["count"]
            return dict(c)

    def dump(self, path):
        with self.lock:
            data = []
            for u in self.uniq.values():
                d = dict(u)
                d["tests"] = dict(u["tests"])
                data.append(d)
        data.sort(key=lambda x: (-SEV_RANK[x["sev"]], -x["count"]))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


# ========================================================================= log streams
class LogStream(threading.Thread):
    """Streams `logcat -b all` (or root `dmesg -w`) into a file and the scanner.

    Survives disconnects and reboots: on reconnect within the same boot it resumes
    from the last timestamp; after a reboot it reads the whole new-boot buffer.
    """

    def __init__(self, ctx, kind, path):
        super().__init__(daemon=True, name="romstab-" + kind)
        self.ctx = ctx
        self.adb = ctx.adb
        self.kind = kind
        self.fh = open(path, "a", encoding="utf-8", errors="replace")
        self._stop = threading.Event()
        self._pause = threading.Event()
        self.proc = None
        self.boot_id = None
        self.last_ts = None
        self.last_kts = -1.0
        self.backlog_until = None
        self.lines = 0

    def _cmd(self, same_boot, first):
        if self.kind == "logcat":
            c = "logcat -b all -v threadtime"
            if first:
                c += " -T 1"
            elif same_boot and self.last_ts:
                c += " -T '%s'" % self.last_ts
            return c
        return self.adb._wrap("dmesg -w", root=True)

    def run(self):
        quick_fails = 0
        while not self._stop.is_set():
            if self._pause.is_set() or not self.adb.online():
                time.sleep(1)
                continue
            bid = self.adb.boot_id()
            if not bid:
                time.sleep(1)
                continue
            first = self.boot_id is None
            same = bid == self.boot_id
            if not first and not same:
                self.last_ts, self.last_kts = None, -1.0
                quick_fails = 0
                self.fh.write("\n======== new boot %s ========\n" % bid)
            if first and self.kind == "dmesg":
                try:
                    self.backlog_until = float(self.adb.shell("cut -d' ' -f1 /proc/uptime", timeout=10).strip())
                except (AdbError, ValueError):
                    self.backlog_until = None
            self.boot_id = bid
            t_spawn = time.time()
            lines_before = self.lines
            try:
                self.proc = subprocess.Popen(self.adb.base() + ["shell", self._cmd(same, first)],
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                time.sleep(2)
                continue
            try:
                for raw in iter(self.proc.stdout.readline, b""):
                    if self._stop.is_set() or self._pause.is_set():
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line:
                        self._handle(line)
            except Exception:
                pass
            self._kill()
            if self.kind == "dmesg" and not self._stop.is_set() and not self._pause.is_set():
                if time.time() - t_spawn < 2.0 and self.lines == lines_before:
                    quick_fails += 1
                    if quick_fails >= 3:
                        self.ctx.log("  [info] dmesg -w tidak didukung/ditolak di kernel ini; lanjut dengan logcat")
                        break
                else:
                    quick_fails = 0
            time.sleep(1)

    def _handle(self, line):
        test = None
        if self.kind == "logcat":
            m = LINE_RE.match(line)
            if m:
                self.last_ts = m.group(1)
        else:
            mk = KTS_RE.match(line)
            if mk:
                kts = float(mk.group(1))
                if kts <= self.last_kts:
                    return
                self.last_kts = kts
                if self.backlog_until and kts < self.backlog_until:
                    test = "pre-run"
        self.fh.write(line + "\n")
        self.lines += 1
        for e in self.ctx.scanner.scan(line, self.kind):
            self.ctx.events.add(e, test=test)

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:
                pass
        self.proc = None
        try:
            self.fh.flush()
        except Exception:
            pass

    def pause(self):
        self._pause.set()
        self._kill()

    def resume(self):
        self._pause.clear()

    def stop(self):
        self._stop.set()
        self._kill()
        try:
            self.fh.close()
        except Exception:
            pass


# ============================================================================== sampler
SAMPLE_SCRIPT = "; ".join([
    'echo "@T $(date +%s)"',
    'echo "@BOOT $(cat /proc/sys/kernel/random/boot_id)"',
    "echo \"@UP $(cut -d' ' -f1 /proc/uptime)\"",
    'for c in /sys/devices/system/cpu/cpu[0-9]*; do echo "@CPU ${c##*/} $(cat $c/cpufreq/scaling_cur_freq 2>/dev/null || echo -) $(cat $c/online 2>/dev/null || echo 1)"; done',
    'for d in /sys/class/devfreq/*; do [ -r $d/cur_freq ] && echo "@DEVFREQ ${d##*/} $(cat $d/cur_freq 2>/dev/null)"; done',
    'for f in /sys/class/kgsl/kgsl-3d0/gpu_busy_percentage /sys/kernel/gpu/gpu_busy /sys/class/misc/mali0/device/utilization /sys/module/ged/parameters/gpu_loading; do [ -r $f ] && echo "@GPUBUSY $(cat $f 2>/dev/null)" && break; done',
    'for f in /sys/class/kgsl/kgsl-3d0/gpuclk /sys/kernel/gpu/gpu_clock /sys/class/misc/mali0/device/clock /sys/class/devfreq/*mali*/cur_freq /sys/class/devfreq/*gpu*/cur_freq; do [ -r $f ] && echo "@GPUCLK $(cat $f 2>/dev/null)" && break; done',
    "grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree|Cached):' /proc/meminfo | sed 's/^/@MEM /'",
    'echo "@LOAD $(cat /proc/loadavg)"',
    "dumpsys battery 2>/dev/null | sed 's/^/@BAT /'",
    'echo "@CUR $(cat /sys/class/power_supply/battery/current_now 2>/dev/null)"',
    "TS=$(dumpsys thermalservice 2>/dev/null)",
    "echo \"$TS\" | grep -m1 'Thermal Status' | sed 's/^/@THS /'",
    "H=$(echo \"$TS\" | sed -n '/Current temperatures from HAL/,/Current cooling devices/p' | grep 'Temperature{')",
    'if [ -n "$H" ]; then echo "$H" | sed \'s/^/@TH /\'; else for z in /sys/class/thermal/thermal_zone*; do t=$(cat $z/temp 2>/dev/null) && echo "@TZ $(cat $z/type 2>/dev/null) $t"; done; fi',
    'for p in system_server surfaceflinger com.android.systemui; do for i in $(pidof $p); do echo "@RSS $p $(grep VmRSS /proc/$i/status 2>/dev/null | tr -s \' \' | cut -d\' \' -f2)"; done; done',
])

HAL_TYPES = {0: "cpu", 1: "gpu", 2: "battery", 3: "skin", 4: "usb", 9: "npu"}
R_HALTEMP = re.compile(r"mValue=(-?[\d.]+), mType=(-?\d+), mName=([^,]*), mStatus=(\d+)")


def _tz_class(name):
    n = name.lower()
    if re.search(r"gpu|gpuss|mali|g3d", n):
        return "gpu"
    if re.search(r"batt|bms", n):
        return "battery"
    if re.search(r"skin|xo[-_]therm|quiet|board|sys-therm|shell|case|back", n):
        return "skin"
    if re.search(r"cpu|cpuss|tsens|apc|cluster|soc|big|little|mid|prime", n):
        return "cpu"
    if re.search(r"usb|conn", n):
        return "usb"
    return None


def _int(s):
    m = re.search(r"-?\d+", s or "")
    return int(m.group(0)) if m else None


def parse_sample(out, t):
    s = {"t": t, "cpu": {}, "online": {}, "devfreq": {}, "mem": {}, "bat": {}, "temps": {}, "rss": {}}
    temps = {}
    th_status = 0
    for line in out.splitlines():
        if not line.startswith("@"):
            continue
        tag, _, rest = line.partition(" ")
        rest = rest.strip()
        if tag == "@T":
            s["dev_t"] = _int(rest)
        elif tag == "@BOOT":
            s["boot"] = rest
        elif tag == "@UP":
            try:
                s["up"] = float(rest)
            except ValueError:
                pass
        elif tag == "@CPU":
            parts = rest.split()
            if len(parts) >= 2 and parts[1].isdigit():
                s["cpu"][parts[0]] = int(parts[1])
            if len(parts) >= 3:
                s["online"][parts[0]] = parts[2] != "0"
        elif tag == "@DEVFREQ":
            parts = rest.split()
            if len(parts) >= 2 and parts[1].isdigit():
                s["devfreq"][parts[0]] = int(parts[1])
        elif tag == "@GPUBUSY":
            v = _int(rest)
            if v is not None:
                s["gpu_busy"] = v
        elif tag == "@GPUCLK":
            v = _int(rest)
            if v is not None:
                s["gpu_clk"] = v
        elif tag == "@MEM":
            k, _, v = rest.partition(":")
            iv = _int(v)
            if iv is not None:
                s["mem"][k.strip()] = iv
        elif tag == "@LOAD":
            try:
                s["load"] = float(rest.split()[0])
            except (ValueError, IndexError):
                pass
        elif tag == "@BAT":
            k, _, v = rest.partition(":")
            k, v = k.strip(), v.strip()
            if k == "level":
                s["bat"]["level"] = _int(v)
            elif k == "temperature":
                tv = _int(v)
                if tv is not None:
                    s["bat"]["temp"] = tv / 10.0
            elif k == "voltage":
                s["bat"]["mv"] = _int(v)
            elif k == "status":
                s["bat"]["status"] = _int(v)
            elif k in ("AC powered", "USB powered", "Wireless powered"):
                if v == "true":
                    s["bat"]["plugged"] = k.split()[0]
            elif k == "Charge counter":
                s["bat"]["counter"] = _int(v)
        elif tag == "@CUR":
            v = _int(rest)
            if v is not None:
                s["bat"]["current"] = v
        elif tag == "@THS":
            v = _int(rest)
            if v is not None:
                th_status = max(th_status, v)
        elif tag == "@TH":
            m = R_HALTEMP.search(rest)
            if m:
                val, typ, _name, st = float(m.group(1)), int(m.group(2)), m.group(3), int(m.group(4))
                cls = HAL_TYPES.get(typ)
                s["sensor_th_max"] = max(s.get("sensor_th_max", 0), st)
                if cls and -40 < val < 200:
                    temps[cls] = max(temps.get(cls, -99), val)
        elif tag == "@TZ":
            parts = rest.rsplit(" ", 1)
            if len(parts) == 2:
                v = _int(parts[1])
                cls = _tz_class(parts[0])
                if v is not None and cls:
                    c = v / 1000.0 if abs(v) > 200 else float(v)
                    if -40 < c < 200:
                        temps[cls] = max(temps.get(cls, -99), c)
        elif tag == "@RSS":
            parts = rest.split()
            if len(parts) >= 2 and parts[1].isdigit():
                s["rss"][parts[0]] = s["rss"].get(parts[0], 0) + int(parts[1])
    if "battery" not in temps and "temp" in s["bat"]:
        temps["battery"] = s["bat"]["temp"]
    s["temps"] = {k: round(v, 1) for k, v in temps.items()}
    s["th_status"] = th_status
    return s


class Sampler(threading.Thread):
    def __init__(self, ctx, interval=5.0):
        super().__init__(daemon=True, name="romstab-sampler")
        self.ctx = ctx
        self.interval = interval
        self._stop = threading.Event()
        self._pause = threading.Event()

    def run(self):
        while not self._stop.is_set():
            if self._pause.is_set():
                time.sleep(0.5)
                continue
            t = time.time()
            try:
                out = self.ctx.adb.shell(SAMPLE_SCRIPT, timeout=30)
                s = parse_sample(out, t) if "@BOOT" in out else {"t": t, "offline": True}
            except AdbError:
                s = {"t": t, "offline": True}
            except Exception as e:  # never let the sampler die
                s = {"t": t, "offline": True, "err": str(e)[:200]}
            if not self._pause.is_set():
                self.ctx.on_sample(s)
            self._stop.wait(max(0.2, self.interval - (time.time() - t)))

    def pause(self):
        self._pause.set()

    def resume(self):
        self._pause.clear()

    def stop(self):
        self._stop.set()
