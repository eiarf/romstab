"""Thin adb wrapper used by every part of romstab."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import time

# Messages printed by adb itself (lowercase "error:") when the transport is gone.
_FATAL_ERR = re.compile(
    r"^(?:error|adb): .*(?:no devices|device offline|not found|unauthorized|authorizing|is offline|closed|protocol fault|cannot connect to daemon)",
    re.M | re.I,
)
_GLOBAL_CMDS = {("devices",), ("kill-server",), ("start-server",), ("version",), ("reconnect", "offline")}


class AdbError(RuntimeError):
    pass


def find_adb() -> str:
    env = os.environ.get("ADB")
    if env and os.path.isfile(env):
        return env
    p = shutil.which("adb")
    if p:
        return p
    cands = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            cands.append(os.path.join(os.environ[var], "platform-tools", "adb"))
    if os.environ.get("LOCALAPPDATA"):
        cands.append(os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb"))
    cands.append(os.path.expanduser("~/Android/Sdk/platform-tools/adb"))
    for c in cands:
        for ext in ("", ".exe"):
            if os.path.isfile(c + ext):
                return c + ext
    return "adb"


class Adb:
    def __init__(self, serial=None, root_mode="auto"):
        self.path = find_adb()
        self.serial = serial or os.environ.get("ANDROID_SERIAL") or None
        self.root_mode = root_mode
        self.root_kind = None  # None | "adbd" | "su" | "su0"
        self._recover_lock = threading.Lock()

    @staticmethod
    def is_transport_error(msg: str) -> bool:
        s = str(msg or "")
        if _FATAL_ERR.search(s):
            return True
        return bool(re.search(r"device offline|device '.*' not found|transport.*closed|protocol fault|broken pipe", s, re.I))

    # ------------------------------------------------------------------ basics
    def base(self):
        cmd = [self.path]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, args, timeout=60, binary=False):
        alist = list(args)
        is_global = tuple(alist[:2]) in _GLOBAL_CMDS or tuple(alist[:1]) in _GLOBAL_CMDS
        prefix = [self.path] if is_global else self.base()
        try:
            p = subprocess.run(prefix + alist, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AdbError("timeout %ss: adb %s" % (timeout, " ".join(str(a) for a in args)[:160]))
        except FileNotFoundError:
            raise AdbError("adb tidak ditemukan (%s). Install platform-tools atau set env ADB." % self.path)
        err = p.stderr.decode("utf-8", "replace")
        if binary:
            return p.returncode, p.stdout, err
        return p.returncode, p.stdout.decode("utf-8", "replace").replace("\r\n", "\n"), err

    def _wrap(self, cmd, root):
        if root and self.root_kind == "su":
            return "su -c " + shlex.quote(cmd)
        if root and self.root_kind == "su0":
            return "su 0 sh -c " + shlex.quote(cmd)
        return cmd

    def shell_rc(self, cmd, timeout=60, root=False):
        rc, out, err = self.run(["shell", self._wrap(cmd, root)], timeout=timeout)
        if rc != 0 and _FATAL_ERR.search(err or ""):
            raise AdbError(err.strip()[:300])
        return rc, out

    def shell(self, cmd, timeout=60, root=False):
        return self.shell_rc(cmd, timeout=timeout, root=root)[1]

    @property
    def has_root(self):
        return self.root_kind is not None

    # ------------------------------------------------------------------ device
    def devices(self):
        rc, out, _ = self.run(["devices", "-l"], timeout=20)
        devs = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                devs.append({"serial": parts[0], "state": parts[1], "info": " ".join(parts[2:])})
        return devs

    def resolve_serial(self):
        if self.serial:
            return self.serial
        devs = [d for d in self.devices() if d["state"] == "device"]
        if not devs:
            raise AdbError("Tidak ada device adb yang online/authorized.")
        if len(devs) > 1:
            raise AdbError("Lebih dari satu device: %s. Pakai --serial." % ", ".join(d["serial"] for d in devs))
        self.serial = devs[0]["serial"]
        return self.serial

    def state(self):
        try:
            rc, out, _ = self.run(["get-state"], timeout=10)
        except AdbError:
            return "offline"
        return out.strip() if rc == 0 else "offline"

    def online(self):
        return self.state() == "device"

    def is_tcp(self):
        s = self.serial or ""
        return bool(re.search(r":\d+$|_adb-tls-connect|\._tcp", s))

    def getprop(self, key=None):
        if key:
            return self.shell("getprop " + key, timeout=15).strip()
        out = self.shell("getprop", timeout=30)
        return {m.group(1): m.group(2) for m in re.finditer(r"^\[(.*?)\]: \[(.*?)\]$", out, re.M)}

    def boot_id(self):
        try:
            return self.shell("cat /proc/sys/kernel/random/boot_id", timeout=10).strip()
        except AdbError:
            return ""

    def wait_boot(self, timeout=300, poll=3, old_boot_id=None):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.state() == "device":
                try:
                    if old_boot_id:
                        bid = self.boot_id()
                        if not bid or bid == old_boot_id:
                            time.sleep(poll)
                            continue
                    if self.getprop("sys.boot_completed") == "1":
                        # Give bootanim up to 15s to finish so SystemUI is responsive.
                        t_anim = time.time()
                        while time.time() - t_anim < 15:
                            if self.getprop("init.svc.bootanim") in ("", "stopped"):
                                break
                            time.sleep(1)
                        return time.time() - t0
                except AdbError:
                    pass
            time.sleep(poll)
        return None

    def detect_root(self):
        """Find a way to run privileged reads: adbd root, Magisk-style su -c, or AOSP su 0."""
        self.root_kind = None
        if self.root_mode == "off":
            return None
        try:
            if self.shell("id -u", timeout=10).strip() == "0":
                self.root_kind = "adbd"
                return self.root_kind
            if self.getprop("ro.debuggable") == "1":
                self.run(["root"], timeout=20)
                time.sleep(2)
                self.run(["wait-for-device"], timeout=60)
                if self.shell("id -u", timeout=10).strip() == "0":
                    self.root_kind = "adbd"
                    return self.root_kind
            if self.shell("su -c 'id -u' 2>/dev/null", timeout=20).strip() == "0":
                self.root_kind = "su"
            elif self.shell("su 0 id -u 2>/dev/null", timeout=20).strip() == "0":
                self.root_kind = "su0"
        except AdbError:
            pass
        return self.root_kind

    def after_reboot(self):
        if self.root_kind == "adbd":
            try:
                self.run(["root"], timeout=20)
                time.sleep(2)
                self.run(["wait-for-device"], timeout=60)
                self.wait_boot(timeout=60)
            except AdbError:
                pass

    def after_reconnect(self):
        if self.root_kind == "adbd":
            try:
                if self.shell("id -u", timeout=8).strip() != "0":
                    self.run(["root"], timeout=15)
                    time.sleep(1.5)
                    self.run(["wait-for-device"], timeout=20)
            except AdbError:
                pass

    def _ping_shell(self):
        try:
            return self.shell("echo ok", timeout=8).strip() == "ok"
        except AdbError:
            return False

    def recover(self, allow_daemon_restart=True, wait_s=8.0, daemon_wait_s=15.0, log=None):
        """Auto-recover a wedged USB/TCP adb connection (e.g. kernel dwc3 reset) before declaring device_lost.

        Stage 1: `adb reconnect offline` + `adb [-s serial] reconnect` (or `connect` on TCP).
        Stage 2: `adb kill-server` + `adb start-server` (when host WinUSB/daemon transport is wedged).
        Returns `(ok: bool, method: str)`.
        """
        with self._recover_lock:
            if self.online() and self._ping_shell():
                return True, "already_online"
            if log:
                log("  [adb-recover] transport adb terputus -> mencoba Stage 1 (adb reconnect)...")
            try:
                self.run(["reconnect", "offline"], timeout=10)
            except AdbError:
                pass
            if not self.online():
                try:
                    if self.is_tcp() and self.serial:
                        self.run(["connect", self.serial], timeout=10)
                    else:
                        self.run(["reconnect"], timeout=10)
                except AdbError:
                    pass
            t0 = time.time()
            while time.time() - t0 < wait_s:
                if self.online():
                    self.after_reconnect()
                    if self._ping_shell():
                        return True, "adb_reconnect"
                time.sleep(1.0)

            if not allow_daemon_restart:
                return False, "reconnect_failed"

            if log:
                log("  [adb-recover] Stage 1 belum pulih -> mencoba Stage 2 (adb kill-server & start-server)...")
            try:
                self.run(["kill-server"], timeout=15)
                time.sleep(1.5)
                self.run(["start-server"], timeout=20)
                if self.is_tcp() and self.serial:
                    self.run(["connect", self.serial], timeout=10)
            except AdbError:
                pass
            t1 = time.time()
            while time.time() - t1 < daemon_wait_s:
                if self.online():
                    self.after_reconnect()
                    if self._ping_shell():
                        return True, "restart_daemon"
                time.sleep(1.5)
            return False, "unrecovered"

    def reboot(self, target=None):
        self.run(["reboot"] + ([target] if target else []), timeout=30)

    def push(self, local, remote, timeout=600):
        rc, out, err = self.run(["push", local, remote], timeout=timeout)
        if rc != 0:
            raise AdbError("push gagal: %s" % err.strip()[:200])

    def pull(self, remote, local, timeout=600):
        rc, out, err = self.run(["pull", remote, local], timeout=timeout)
        return rc == 0

    def screencap(self, path):
        rc, data, _ = self.run(["exec-out", "screencap", "-p"], timeout=30, binary=True)
        idx = data.find(b"\x89PNG\r\n\x1a\n") if data else -1
        if rc == 0 and idx >= 0:
            with open(path, "wb") as f:
                f.write(data[idx:])
            return True
        remote = "/data/local/tmp/romstab_shot.png"
        self.shell("screencap -p " + remote, timeout=30)
        ok = self.pull(remote, path, timeout=30)
        self.shell("rm -f " + remote, timeout=15)
        return ok and os.path.isfile(path) and os.path.getsize(path) > 0
