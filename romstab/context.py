"""Run context shared by all tests: device access, monitors, results, state restore."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager

from . import radios as R
from .adb import AdbError
from .detect import CRIT, ERR, WARN, Scanner
from .monitor import EventLog, LogStream, Sampler

STATUS_ORDER = ["PASS", "SKIP", "WARN", "ERROR", "FAIL"]
CORE3 = ("system_server", "surfaceflinger", "com.android.systemui")
CORE_PS_RE = re.compile(
    r"^(system_server|surfaceflinger|com\.android\.systemui|com\.android\.phone|cameraserver|audioserver|"
    r"media\.codec|media\.swcodec|mediaserver|.*android\.hardware\.(?:graphics\.composer|composer|camera\.provider|"
    r"audio|sensors|bluetooth|wifi|power|thermal|health|biometrics|light|vibrator|radio|gnss|nfc)[\w.@-]*|"
    r".*hwcomposer[\w.@-]*|vendor\.qti\.hardware\.display[\w.@-]*)$"
)


class SkipTest(Exception):
    pass


class Result:
    def __init__(self, name, test, params):
        self.name = name
        self.test = test
        self.params = params
        self.status = "PASS"
        self.notes = []
        self.metrics = {}
        self.start = None
        self.end = None
        self.aborted = False

    def escalate(self, st):
        if STATUS_ORDER.index(st) > STATUS_ORDER.index(self.status):
            self.status = st

    def note(self, msg, level="info"):
        self.notes.append({"level": level, "msg": msg})

    def info(self, msg):
        self.note(msg, "info")

    def warn(self, msg):
        self.note(msg, "warn")
        self.escalate("WARN")

    def fail(self, msg):
        self.note(msg, "fail")
        self.escalate("FAIL")

    def error(self, msg):
        self.note(msg, "error")
        self.escalate("ERROR")

    def skip(self, msg):
        self.note(msg, "skip")
        self.escalate("SKIP")
        raise SkipTest(msg)

    def to_dict(self):
        return {"name": self.name, "test": self.test, "status": self.status, "start": self.start, "end": self.end,
                "duration_s": round((self.end or time.time()) - (self.start or time.time()), 1),
                "params": self.params, "notes": self.notes, "metrics": self.metrics}


def poll(fn, timeout, interval=1.0):
    """Call fn until truthy or timeout. Returns (ok, elapsed_seconds)."""
    t0 = time.time()
    while True:
        try:
            if fn():
                return True, time.time() - t0
        except AdbError:
            pass
        if time.time() - t0 >= timeout:
            return False, time.time() - t0
        time.sleep(interval)


# ================================================================ state save/restore
class StateGuard:
    SETTINGS = [("system", "screen_off_timeout"), ("system", "accelerometer_rotation"),
                ("system", "user_rotation"), ("global", "stay_on_while_plugged_in")]

    def __init__(self, ctx):
        self.ctx = ctx
        self.adb = ctx.adb
        self.saved = {}
        self.radios = {}

    def save(self):
        for ns, k in self.SETTINGS:
            try:
                self.saved[(ns, k)] = self.adb.shell("settings get %s %s" % (ns, k), timeout=15).strip()
            except AdbError:
                pass
        try:
            self.radios = {"airplane": R.airplane_on(self.adb), "wifi": R.wifi_enabled(self.adb),
                           "bt": R.bt_enabled(self.adb), "data": R.data_enabled(self.adb)}
        except AdbError:
            self.radios = {}

    def prepare(self):
        self.adb.shell("svc power stayon usb 2>/dev/null; "
                       "settings put global stay_on_while_plugged_in 7; "
                       "settings put system screen_off_timeout 1800000")

    def restore_radios(self):
        r = self.radios
        if not r:
            return
        try:
            if R.airplane_on(self.adb) != r["airplane"]:
                R.set_airplane(self.adb, r["airplane"])
                time.sleep(3)
            if not self.adb.is_tcp() and R.wifi_enabled(self.adb) != r["wifi"]:
                R.set_wifi(self.adb, r["wifi"])
            if R.bt_enabled(self.adb) != r["bt"]:
                R.set_bt(self.adb, r["bt"])
            if R.data_enabled(self.adb) != r["data"]:
                R.set_data(self.adb, r["data"])
        except AdbError:
            pass

    def restore(self, final=True):
        try:
            self.adb.shell("dumpsys battery reset; dumpsys deviceidle unforce", timeout=20)
        except AdbError:
            pass
        self.restore_radios()
        if not final:
            return
        for (ns, k), v in self.saved.items():
            try:
                if v in ("", "null"):
                    self.adb.shell("settings delete %s %s" % (ns, k), timeout=15)
                else:
                    self.adb.shell("settings put %s %s %s" % (ns, k, v), timeout=15)
            except AdbError:
                pass
        if self.saved.get(("global", "stay_on_while_plugged_in")) in ("0", "", "null", None):
            try:
                self.adb.shell("svc power stayon false 2>/dev/null", timeout=15)
            except AdbError:
                pass


# ============================================================================== ctx
class Ctx:
    def __init__(self, adb, run_dir, interval=5.0, temp_warn=44.0, max_bat_temp=46.0, max_cpu_temp=98.0,
                 max_skin_temp=48.0, max_th_status=5, min_bat_pct=20, cooldown_cpu_c=65.0,
                 pause_charging=False, ignore=(), use_dmesg=True, log_stream=None,
                 apks_dir="apks", install_apks="auto", auto_fetch=True, play_install=True):
        self.adb = adb
        self.run_dir = run_dir
        self.interval = interval
        self.temp_warn = temp_warn
        self.max_bat_temp = max_bat_temp
        self.max_cpu_temp = max_cpu_temp
        self.max_skin_temp = max_skin_temp
        self.max_th_status = int(max_th_status)
        self.min_bat_pct = min_bat_pct
        self.cooldown_cpu_c = float(cooldown_cpu_c)
        self.pause_charging = pause_charging
        self.ignore = set(ignore or ())
        self.use_dmesg = use_dmesg
        self._out = log_stream or sys.stdout
        self.apks_dir = apks_dir
        self.install_apks = install_apks
        self.auto_fetch = auto_fetch
        self.play_install = play_install
        os.makedirs(os.path.join(run_dir, "shots"), exist_ok=True)
        self.events = EventLog(run_dir)
        self.scanner = Scanner()
        self.samples = []
        self._slock = threading.Lock()
        self._sfh = open(os.path.join(run_dir, "samples.jsonl"), "a", encoding="utf-8")
        self._logfh = open(os.path.join(run_dir, "run.log"), "a", encoding="utf-8")
        self.current_test = "setup"
        self._expect = 0
        self.known_boot_ids = set()
        self.last_boot_id = None
        self.offline_since = None
        self._offline_flagged = False
        self.device_lost = False
        self._recover_busy = threading.Lock()
        self._last_recover_t = 0.0
        self._recover_stage = 0
        self.topology = {}
        self.screen = (1080, 2340)
        self.streams = []
        self.sampler = None
        self.guard = StateGuard(self)
        self.state = {}
        self._state_lock = threading.Lock()
        self.installed = set()
        self.kmsg_saved = 0
        self.dropbox_start = Counter()

    # ------------------------------------------------------------------ basics
    def log(self, msg):
        line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            print(line, file=self._out, flush=True)
        except Exception:
            pass
        try:
            self._logfh.write(line + "\n")
            self._logfh.flush()
        except Exception:
            pass

    def set_test(self, name):
        self.current_test = name
        self.events.current_test = name

    def sh(self, cmd, timeout=60, root=False):
        try:
            return self.adb.shell(cmd, timeout=timeout, root=root)
        except AdbError as e:
            if not self.expecting_reboot and self.adb.is_transport_error(str(e)):
                if self.try_recover_adb(reason="shell putus saat %s" % self.current_test,
                                        allow_daemon_restart=True, cooldown_s=5.0):
                    return self.adb.shell(cmd, timeout=timeout, root=root)
            raise

    def try_recover_adb(self, reason="", allow_daemon_restart=True, cooldown_s=10.0):
        """Attempt non-destructive adb reconnect / daemon restart when USB gadget (e.g. dwc3) glitches."""
        if self.expecting_reboot:
            return False
        with self._recover_busy:
            if self.adb.online() and self.adb._ping_shell():
                self.offline_since = None
                self._offline_flagged = False
                self.device_lost = False
                self._recover_stage = 0
                return True
            now = time.time()
            if now - self._last_recover_t < cooldown_s and (not allow_daemon_restart or self._recover_stage >= 2):
                return self.adb.online()
            self._last_recover_t = now
            ok, method = self.adb.recover(allow_daemon_restart=allow_daemon_restart, log=self.log)
            if ok:
                self.offline_since = None
                self._offline_flagged = False
                self.device_lost = False
                self._recover_stage = 0
                if method != "already_online":
                    self.log("  [adb-recover] koneksi adb pulih otomatis via %s (%s)" % (method, reason or self.current_test))
                    self.events.add({
                        "sev": WARN,
                        "cat": "usb_disconnect",
                        "key": "transient adb/USB disconnect recovered (%s)" % method,
                        "msg": "Koneksi adb sempat putus (%s) lalu pulih via %s — cek USB gadget/dwc3 atau kabel" % (
                            reason or self.current_test, method),
                    })
                    try:
                        self.adb.shell("svc power stayon usb 2>/dev/null", timeout=10)
                    except AdbError:
                        pass
                return True
            return False

    def ensure_online(self, timeout=25.0):
        """Ensure device is online before starting/continuing a test; tries Stage 1+2 recovery before giving up."""
        if self.adb.online():
            self.device_lost = False
            return True
        if self.try_recover_adb(reason="pre-test check (%s)" % self.current_test,
                                allow_daemon_restart=True, cooldown_s=0.0):
            return True
        ok, _ = poll(self.adb.online, timeout=max(1.0, timeout), interval=2.0)
        if ok:
            self.adb.after_reconnect()
            self.offline_since = None
            self._offline_flagged = False
            self.device_lost = False
            self._recover_stage = 0
        return ok

    def key(self, name):
        k = str(name)
        if not k.isdigit() and not k.startswith("KEYCODE_"):
            k = "KEYCODE_" + k.upper()
        self.sh("input keyevent " + k, timeout=20)

    def home(self):
        self.key("HOME")

    def wake_unlock(self):
        try:
            self.sh("svc power stayon usb 2>/dev/null", timeout=15)
            self.key("WAKEUP")
            time.sleep(0.4)
            self.sh("wm dismiss-keyguard", timeout=15)
            time.sleep(0.6)
        except AdbError:
            pass

    def ensure_awake(self):
        """Enforce stay-awake over USB and wake/unlock display if it turned off."""
        from .tests.t_power import display_state
        try:
            self.sh("svc power stayon usb 2>/dev/null", timeout=15)
            on, _ = display_state(self)
            if on is False:
                self.key("WAKEUP")
                time.sleep(0.4)
                self.sh("wm dismiss-keyguard", timeout=15)
        except AdbError:
            pass

    def swipe(self, x1, y1, x2, y2, ms=250):
        self.sh("input swipe %d %d %d %d %d" % (x1, y1, x2, y2, ms), timeout=20)

    def swipe_dir(self, direction, ms=250):
        w, h = self.screen
        cx, cy = w // 2, h // 2
        d = {"up": (cx, int(h * .75), cx, int(h * .28)), "down": (cx, int(h * .28), cx, int(h * .75)),
             "left": (int(w * .85), cy, int(w * .15), cy), "right": (int(w * .15), cy, int(w * .85), cy)}[direction]
        self.swipe(*d, ms=ms)

    def screen_size(self):
        out = self.sh("wm size", timeout=15)
        m = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if m:
            self.screen = (int(m.group(1)), int(m.group(2)))
        return self.screen

    def refresh_installed(self):
        out = self.sh("pm list packages", timeout=60)
        self.installed = {l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("package:")}
        return self.installed

    def is_installed(self, pkg):
        if not self.installed:
            self.refresh_installed()
        return pkg in self.installed

    def has_feature(self, feat):
        out = self.sh("pm has-feature %s 2>/dev/null" % feat, timeout=20).strip()
        if out in ("true", "false"):
            return out == "true"
        return ("feature:" + feat) in self.sh("pm list features", timeout=30).split()

    def resolve_launcher(self, pkg):
        out = self.sh("cmd package resolve-activity --brief -c android.intent.category.LAUNCHER %s" % pkg, timeout=20)
        comps = [l.strip() for l in out.splitlines() if re.match(r"^[\w.]+/[\w.$]+$", l.strip())]
        return comps[-1] if comps else None

    def resolve_action(self, action, extra=""):
        out = self.sh("cmd package resolve-activity --brief -a %s %s" % (action, extra), timeout=20)
        comps = [l.strip() for l in out.splitlines() if re.match(r"^[\w.]+/[\w.$]+$", l.strip())]
        return comps[-1] if comps else None

    def home_package(self):
        comp = self.resolve_action("android.intent.action.MAIN", "-c android.intent.category.HOME")
        if not comp or comp.startswith("android/"):
            return None
        return comp.split("/")[0]

    def top_activity(self):
        out = self.sh("dumpsys activity activities | grep -m1 -E 'topResumedActivity|mResumedActivity|ResumedActivity'",
                      timeout=30)
        m = re.search(r"u\d+ (\S+/\S+)", out)
        return m.group(1).rstrip("}") if m else ""

    def pidof(self, name):
        return self.sh("pidof %s" % name, timeout=15).strip()

    def core_pids(self):
        try:
            out = self.sh("ps -A -o PID,NAME", timeout=30)
        except AdbError:
            return {}
        d = {}
        for line in out.splitlines()[1:]:
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit() and CORE_PS_RE.match(parts[1].strip()):
                d.setdefault(parts[1].strip(), set()).add(parts[0])
        return {k: sorted(v) for k, v in d.items()}

    @staticmethod
    def pid_diff(before, after):
        return [n for n in before if n in after and before[n] != after[n]]

    def collect_topology(self):
        out = self.sh('for c in /sys/devices/system/cpu/cpu[0-9]*; do echo "${c##*/} '
                      '$(cat $c/cpufreq/cpuinfo_max_freq 2>/dev/null || echo 0) '
                      '$(cat $c/cpufreq/related_cpus 2>/dev/null)"; done', timeout=20)
        groups = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 2 or not parts[0].startswith("cpu"):
                continue
            mx = int(parts[1]) if parts[1].isdigit() else 0
            key = " ".join(parts[2:]) or str(mx)
            groups.setdefault(key, {"cpus": [], "max_khz": 0})
            groups[key]["cpus"].append(parts[0])
            groups[key]["max_khz"] = max(groups[key]["max_khz"], mx)
        topo = {}
        for g in sorted(groups.values(), key=lambda g: g["max_khz"]):
            nums = sorted(int(c[3:]) for c in g["cpus"])
            label = "cpu%d-%d@%dMHz" % (nums[0], nums[-1], g["max_khz"] // 1000) if len(nums) > 1 else \
                "cpu%d@%dMHz" % (nums[0], g["max_khz"] // 1000)
            topo[label] = {"cpus": ["cpu%d" % n for n in nums], "max_khz": g["max_khz"]}
        self.topology = topo
        return topo

    # ---------------------------------------------------------------- dropbox
    def dropbox_snapshot(self):
        try:
            out = self.sh("dumpsys dropbox", timeout=60)
        except AdbError:
            return Counter()
        return Counter("%s|%s" % (m.group(1), m.group(2))
                       for m in re.finditer(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\S+) \(", out, re.M))

    @staticmethod
    def dropbox_diff(before, after):
        new = Counter()
        for k, n in after.items():
            extra = n - before.get(k, 0)
            if extra > 0:
                new[k.split("|", 1)[1]] += extra
        return new

    def save_dropbox(self, tags, label):
        d = os.path.join(self.run_dir, "dropbox")
        os.makedirs(d, exist_ok=True)
        for tag in tags:
            try:
                out = self.sh("dumpsys dropbox --print %s" % tag, timeout=120)
                with open(os.path.join(d, "%s_%s.txt" % (label, tag)), "w", encoding="utf-8") as f:
                    f.write(out)
            except (AdbError, OSError):
                pass

    # --------------------------------------------------------------- monitors
    def start_monitors(self):
        self.last_boot_id = self.adb.boot_id()
        self.known_boot_ids.add(self.last_boot_id)
        s = LogStream(self, "logcat", os.path.join(self.run_dir, "logcat.txt"))
        s.start()
        self.streams.append(s)
        if self.use_dmesg and self.adb.has_root:
            d = LogStream(self, "dmesg", os.path.join(self.run_dir, "dmesg.txt"))
            d.start()
            self.streams.append(d)
        self.sampler = Sampler(self, self.interval)
        self.sampler.start()

    def pause_monitors(self):
        for s in self.streams:
            s.pause()
        if self.sampler:
            self.sampler.pause()

    def resume_monitors(self):
        for s in self.streams:
            s.resume()
        if self.sampler:
            self.sampler.resume()

    def stop_monitors(self):
        if self.sampler:
            self.sampler.stop()
        time.sleep(1.5)
        for s in self.streams:
            s.stop()

    @property
    def expecting_reboot(self):
        return self._expect > 0

    @contextmanager
    def expect_reboot(self):
        self._expect += 1
        try:
            yield
        finally:
            bid = self.adb.boot_id()
            if bid:
                self.known_boot_ids.add(bid)
                self.last_boot_id = bid
            self._expect -= 1

    def on_sample(self, s):
        s["test"] = self.current_test
        if s.get("offline"):
            if self.offline_since is None:
                self.offline_since = s["t"]
                self._recover_stage = 0
            elif not self.expecting_reboot:
                gone = s["t"] - self.offline_since
                if gone >= 8 and self._recover_stage == 0:
                    self._recover_stage = 1
                    threading.Thread(
                        target=self.try_recover_adb,
                        kwargs={"reason": "offline %.0fs saat %s" % (gone, self.current_test),
                                "allow_daemon_restart": False, "cooldown_s": 5.0},
                        daemon=True,
                    ).start()
                elif gone >= 22 and self._recover_stage == 1:
                    self._recover_stage = 2
                    threading.Thread(
                        target=self.try_recover_adb,
                        kwargs={"reason": "offline %.0fs saat %s" % (gone, self.current_test),
                                "allow_daemon_restart": True, "cooldown_s": 5.0},
                        daemon=True,
                    ).start()
                elif gone >= 55 and (s["t"] - self._last_recover_t) >= 35.0:
                    threading.Thread(
                        target=self.try_recover_adb,
                        kwargs={"reason": "offline %.0fs saat %s" % (gone, self.current_test),
                                "allow_daemon_restart": True, "cooldown_s": 25.0},
                        daemon=True,
                    ).start()
                if gone > 60 and self._recover_stage >= 2 and not self._offline_flagged and not self.adb.online():
                    self._offline_flagged = True
                    self.events.add({"sev": CRIT, "cat": "device_offline", "key": "device offline > 60s",
                                     "msg": "Device hilang dari adb > 60s selama tes %s (auto-recover gagal)" % self.current_test})
                if gone > 300 and not self.adb.online():
                    self.device_lost = True
        else:
            if self.offline_since is not None and not self.expecting_reboot:
                gone = s["t"] - self.offline_since
                if gone >= 5.0:
                    self.log("  [adb-recover] sampler kembali online setelah %.0fs" % gone)
            self.offline_since = None
            self._offline_flagged = False
            self.device_lost = False
            self._recover_stage = 0
            bid = s.get("boot")
            if bid and self.last_boot_id and bid != self.last_boot_id and bid not in self.known_boot_ids:
                if not self.expecting_reboot:
                    try:
                        reason = self.adb.getprop("sys.boot.reason")
                    except AdbError:
                        reason = "?"
                    self.events.add({"sev": CRIT, "cat": "unexpected_reboot", "key": "unexpected reboot (%s)" % reason,
                                     "msg": "Reboot tak terduga saat %s, sys.boot.reason=%s" % (self.current_test, reason)})
                    self.log("!!! REBOOT TAK TERDUGA terdeteksi (sys.boot.reason=%s)" % reason)
                    self.save_dropbox(["SYSTEM_LAST_KMSG", "SYSTEM_BOOT"], "unexpected_reboot_%d" % self.kmsg_saved)
                    self.kmsg_saved += 1
                    self.adb.after_reboot()
                    threading.Thread(target=self._after_unexpected_reboot, daemon=True).start()
                self.known_boot_ids.add(bid)
            if bid:
                self.last_boot_id = bid
        with self._slock:
            self.samples.append(s)
            try:
                self._sfh.write(json.dumps(s, separators=(",", ":")) + "\n")
                self._sfh.flush()
            except Exception:
                pass
        if not s.get("offline"):
            self.write_state(last_temps=s.get("temps"), last_battery=s.get("bat", {}).get("level"))

    def _after_unexpected_reboot(self):
        try:
            self.adb.wait_boot(timeout=180)
            self.guard.prepare()
            self.wake_unlock()
        except AdbError:
            pass

    def samples_between(self, t0, t1):
        with self._slock:
            return [s for s in self.samples if t0 <= s["t"] <= t1]

    def latest_sample(self):
        with self._slock:
            for s in reversed(self.samples):
                if not s.get("offline"):
                    return s
        return None

    def check_safety_guard(self, state=None):
        """Poll latest telemetry sample for thermal emergency, sustained CPU overheat, or low battery.

        Aborts cleanly if:
          * th_status >= max_th_status (default 5 = EMERGENCY; set 6 on devices where EMERGENCY triggers low ~80°C), OR
          * temps.cpu >= max_cpu_temp (default 98.0°C) sustained for > 30s, OR >= min(103.0, max_cpu_temp + 5.0) immediate, OR
          * temps.battery >= max_bat_temp (46.0°C) / temps.skin >= max_skin_temp (48.0°C), OR
          * bat.level < min_bat_pct (20%).
        """
        s = self.latest_sample()
        if not s:
            return False, ""
        now = time.time()
        th_st = s.get("th_status") or 0
        temps = s.get("temps") or {}
        bat_lv = (s.get("bat") or {}).get("level")
        cpu = temps.get("cpu")
        bat_t = temps.get("battery")
        skin_t = temps.get("skin")

        if bat_lv is not None and bat_lv < self.min_bat_pct:
            return True, "baterai %d%% < %d%% (cegah kehabisan daya saat tes berat)" % (bat_lv, self.min_bat_pct)
        if self.max_th_status > 0 and th_st >= self.max_th_status:
            lbl = {4: "THERMAL_STATUS_CRITICAL+", 5: "THERMAL_STATUS_EMERGENCY+",
                   6: "THERMAL_STATUS_SHUTDOWN"}.get(self.max_th_status, "th_status>=%d" % self.max_th_status)
            return True, "th_status=%d (%s, cpu=%s°C)" % (th_st, lbl, cpu if cpu is not None else "?")
        if bat_t is not None and bat_t >= self.max_bat_temp:
            return True, "suhu baterai %.1f°C >= %.1f°C" % (bat_t, self.max_bat_temp)
        if skin_t is not None and skin_t >= self.max_skin_temp:
            return True, "suhu skin %.1f°C >= %.1f°C" % (skin_t, self.max_skin_temp)
        cpu_crit = min(103.0, self.max_cpu_temp + 5.0)
        if cpu is not None and cpu >= cpu_crit:
            return True, "suhu CPU kritis %.1f°C (>= %.1f°C)" % (cpu, cpu_crit)
        if cpu is not None and cpu >= self.max_cpu_temp:
            if state is None:
                return True, "suhu CPU %.1f°C >= %.1f°C" % (cpu, self.max_cpu_temp)
            since = state.setdefault("cpu_hot_since", now)
            if now - since > 30.0:
                return True, "suhu CPU %.1f°C >= %.1f°C bertahan %.0fs (> 30s)" % (cpu, self.max_cpu_temp, now - since)
        elif state is not None:
            state.pop("cpu_hot_since", None)
        return False, ""

    def check_thermal_cutoff(self, state=None):
        return self.check_safety_guard(state)

    def heartbeat(self, label, elapsed_s, total_s=None):
        s = self.latest_sample() or {}
        temps = s.get("temps") or {}
        cpu_c = temps.get("cpu")
        th_st = s.get("th_status")
        bat_lv = (s.get("bat") or {}).get("level")
        prog = ("%ds/%ds" % (int(elapsed_s), int(total_s))) if total_s else ("%ds" % int(elapsed_s))
        self.log("  [heartbeat] %s %s | cpu=%s°C th=%s bat=%s%%" % (
            label, prog,
            ("%.1f" % cpu_c) if cpu_c is not None else "?",
            th_st if th_st is not None else "?",
            bat_lv if bat_lv is not None else "?",
        ))

    def cooldown_if_hot(self, target_cpu_c=None, max_wait_s=120.0):
        """Wait between heavy tests until CPU drops below `target_cpu_c` or `max_wait_s` elapses."""
        if target_cpu_c is None:
            target_cpu_c = self.cooldown_cpu_c
        s = self.latest_sample()
        if not s:
            return
        if time.time() - s.get("t", 0) > 20.0 and not self.ensure_online(timeout=20.0):
            return
        s = self.latest_sample()
        cpu_c = (s.get("temps") or {}).get("cpu") if s else None
        if cpu_c is None or cpu_c < target_cpu_c:
            return
        self.log("  [cooldown] suhu CPU %.1f°C >= %.1f°C -> mendinginkan maks %ds..." % (cpu_c, target_cpu_c, int(max_wait_s)))
        t0 = time.time()
        last_log = t0
        while time.time() - t0 < max_wait_s and not self.device_lost:
            time.sleep(3.0)
            s = self.latest_sample()
            if s and time.time() - s.get("t", 0) > 20.0 and not self.adb.online():
                if not self.ensure_online(timeout=15.0):
                    break
                s = self.latest_sample()
            cpu_c = (s.get("temps") or {}).get("cpu") if s else None
            if cpu_c is not None and cpu_c < target_cpu_c:
                self.log("  [cooldown] suhu CPU turun ke %.1f°C setelah %.0fs" % (cpu_c, time.time() - t0))
                return
            if time.time() - last_log >= 15.0:
                last_log = time.time()
                self.log("  [cooldown] %.0fs/%ds | cpu=%s°C" % (
                    time.time() - t0, int(max_wait_s), ("%.1f" % cpu_c) if cpu_c is not None else "?"))
        self.log("  [cooldown] lanjut setelah %ds (cpu=%s°C)" % (
            int(time.time() - t0), ("%.1f" % cpu_c) if cpu_c is not None else "?"))

    @contextmanager
    def stress_power_guard(self):
        """Temporarily pause USB charging during heavy stress (if battery >= 35%) to prevent charging+SoC heat buildup."""
        unplugged = False
        if self.pause_charging:
            s = self.latest_sample()
            lvl = (s.get("bat") or {}).get("level") if s else None
            if lvl is None:
                m = re.search(r"level:\s*(\d+)", self.sh("dumpsys battery 2>/dev/null"))
                lvl = int(m.group(1)) if m else None
            if lvl is not None and lvl >= 35:
                try:
                    self.sh("dumpsys battery unplug", timeout=15)
                    unplugged = True
                    self.log("  [power] baterai %d%% -> pause USB charging sementara agar tidak panas ganda" % lvl)
                except AdbError:
                    pass
        try:
            yield
        finally:
            if unplugged:
                try:
                    self.sh("dumpsys battery reset", timeout=15)
                except AdbError:
                    pass

    # --------------------------------------------------------------- analysis
    @staticmethod
    def thermal_summary(samples):
        mx = {}
        st = 0
        for s in samples:
            if s.get("offline"):
                continue
            for k, v in (s.get("temps") or {}).items():
                if v is not None and (k not in mx or v > mx[k]):
                    mx[k] = v
            st = max(st, s.get("th_status") or 0)
        r = {"max_%s_c" % k: round(v, 1) for k, v in mx.items()}
        r["max_status"] = st
        return r

    def freq_analysis(self, samples):
        res = {}
        ss = [s for s in samples if not s.get("offline") and s.get("cpu")]
        if len(ss) < 3:
            return res
        t0, t1 = ss[0]["t"], ss[-1]["t"]
        dur = max(t1 - t0, 1)
        for name, cl in self.topology.items():
            series = []
            for s in ss:
                vals = [s["cpu"][c] for c in cl["cpus"] if c in s["cpu"] and s.get("online", {}).get(c, True)]
                if vals:
                    series.append((s["t"], sum(vals) / len(vals)))
            if not series:
                continue
            first = [v for t, v in series if t <= t0 + min(60, dur * 0.2)]
            last = [v for t, v in series if t >= t1 - dur * 0.25]
            avg = lambda xs: sum(xs) / len(xs) if xs else 0.0
            mx = cl["max_khz"] or max(v for _, v in series)
            res[name] = {"max_mhz": round(mx / 1000), "first_mhz": round(avg(first) / 1000),
                         "last_mhz": round(avg(last) / 1000), "min_mhz": round(min(v for _, v in series) / 1000),
                         "sustained_pct": round(100.0 * avg(last) / mx, 1) if mx else None}
        return res

    # ------------------------------------------------------------------ state
    def write_state(self, **kw):
        with self._state_lock:
            self.state.update(kw)
            self.state["updated"] = time.time()
            self.state["current_test"] = self.current_test
            self.state["events"] = self.events.totals()
            p = os.path.join(self.run_dir, "state.json")
            try:
                with open(p + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(self.state, f, ensure_ascii=False, indent=1)
                os.replace(p + ".tmp", p)
            except OSError:
                pass

    def close(self):
        for fh in (self._sfh, self._logfh):
            try:
                fh.close()
            except Exception:
                pass
        self.events.close()
