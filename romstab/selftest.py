"""Built-in offline self-test suite (no Android device required).

Exercises the log classifier, telemetry sampler, UI flow engine, all 15 test modules,
HTML/Markdown report generation, AI triage, and run-to-run comparison against a mock Adb.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time

from .adb import Adb
from .analysis import compare, search_logs, triage
from .detect import Scanner
from .monitor import parse_sample

FAULTY_LOGS = [
    "11-30 01:00:00.100  1000  1000 I ActivityManager: Start proc 1234:com.android.settings/1000",
    '11-30 01:00:00.200   812   812 W init    : type=1400 audit(0.0:5): avc:  denied  { read } for name="foo" scontext=u:r:hal_camera_default:s0 tcontext=u:object_r:sysfs:s0 tclass=file permissive=0',
    "11-30 01:00:00.300  2222  2222 E AndroidRuntime: FATAL EXCEPTION: main",
    "11-30 01:00:00.301  2222  2222 E AndroidRuntime: Process: com.example.badapp, PID: 2222",
    "11-30 01:00:00.400   500   500 I lowmemorykiller: Kill 'com.android.chrome' (4321), uid 10100, oom_score_adj 900",
    "11-30 01:00:00.500   700   700 E CCodec  : Codec reported err 0x80000000, actionCode 0, while in state 6/RUNNING",
    "11-30 01:00:00.600  3333  3333 F DEBUG   : pid: 3333, tid: 3340, name: HwBinder:3333_1  >>> /vendor/bin/hw/android.hardware.camera.provider@2.4-service_64 <<<",
    "11-30 01:00:00.700     1     1 I init    : Service 'vendor.foo' (pid 456) exited with status 1",
    '11-30 01:00:00.800  1500  1500 E linker  : CANNOT LINK EXECUTABLE "/vendor/bin/thermal-engine": library "libfoo.so" not found',
]


def _stream_helper_main(args):
    """Subprocess entry point mimicking `adb shell <long_cmd>` for LogStream / CPU stress / screenrecord."""
    mode = os.environ.get("ROMSTAB_MOCK_MODE", "healthy")
    cmd = args[-1] if args else ""
    if "logcat" in cmd:
        lines = FAULTY_LOGS if mode == "faulty" else [FAULTY_LOGS[0]]
        i = 0
        while True:
            print(lines[i % len(lines)], flush=True)
            i += 1
            time.sleep(0.6 if mode == "faulty" else 2.0)
    if "dmesg -w" in cmd:
        while True:
            time.sleep(5)
    m = re.search(r"sleep (\d+)", cmd)
    if m:
        time.sleep(min(int(m.group(1)), 5))
        print("DONE")
    elif "screenrecord" in cmd:
        time.sleep(1.0)
    return 0


class MockAdb(Adb):
    healthy = True

    def __init__(self, serial=None, root_mode="auto"):
        super().__init__("MOCK001", root_mode)
        self.boot = "boot-1000"
        self.boot_seq = 1000
        self.awake = True
        self.wifi = True
        self.bt = True
        self.airplane = False
        self.data = True
        self.t0 = time.time()
        self.stage = 0

    def base(self):
        return [sys.executable, "-m", "romstab.selftest", "--mock-stream"]

    def run(self, args, timeout=60, binary=False):
        a0 = args[0]
        if a0 == "shell":
            return 0, self._respond(args[1]), ""
        if a0 in ("install", "install-multiple"):
            return 0, "Performing Streamed Install\nSuccess\n", ""
        if a0 == "push":
            return 0, "1 file pushed.\n", ""
        if a0 == "get-state":
            return 0, "device\n", ""
        if a0 == "devices":
            return 0, "List of devices attached\nMOCK001 device product:mock model:MockPhone\n", ""
        if a0 == "reboot":
            self.boot_seq += 1
            self.boot = "boot-%d" % self.boot_seq
            return 0, "", ""
        if a0 == "exec-out":
            return 0, b"\x89PNG\r\n\x1a\nmockpng", ""
        if a0 == "version":
            return 0, "Android Debug Bridge version 1.0.41\n", ""
        return 0, "", ""

    def sample(self):
        el = time.time() - self.t0
        cpu = "".join("@CPU cpu%d %d 1\n" % (i, 1800000 if i < 4 else (2600000 if self.healthy else 1400000))
                      for i in range(8))
        return (
            "@T %d\n@BOOT %s\n@UP %.1f\n%s@DEVFREQ 3d00000.qcom,kgsl-3d0 587000000\n@GPUBUSY 35 %%\n"
            "@GPUCLK 587000000\n@MEM MemTotal:  7800000 kB\n@MEM MemAvailable:  3200000 kB\n@LOAD 2.0 1.5 1.0\n"
            "@BAT   level: 82\n@BAT   temperature: 320\n@BAT   USB powered: true\n@CUR -300000\n"
            "@THS Thermal Status: 0\n"
            "@TH \tTemperature{mValue=%.1f, mType=0, mName=cpu-0-0, mStatus=%d}\n"
            "@TH \tTemperature{mValue=34.0, mType=3, mName=skin, mStatus=0}\n"
            "@TH \tTemperature{mValue=32.0, mType=2, mName=battery, mStatus=0}\n"
            "@RSS system_server 410000\n@RSS surfaceflinger 120000\n@RSS com.android.systemui 240000\n"
            % (int(time.time()), self.boot, 120 + el, cpu, 52.0 if self.healthy else 68.0, 0 if self.healthy else 5)
        )

    def _respond(self, c):
        if "@BOOT" in c:
            return self.sample()
        if c == "getprop":
            tags = "release-keys" if self.healthy else "test-keys"
            svc = "[init.svc.surfaceflinger]: [running]\n"
            if not self.healthy:
                svc += "[init.svc.vendor.foo]: [restarting]\n"
            return (
                "[ro.product.model]: [Mock Phone]\n[ro.product.device]: [mockdev]\n[ro.product.manufacturer]: [Mock]\n"
                "[ro.build.fingerprint]: [mock/mockdev:15/AP4A/1:userdebug/%s]\n[ro.build.version.release]: [15]\n"
                "[ro.build.type]: [userdebug]\n[ro.build.tags]: [%s]\n[ro.build.version.security_patch]: [2026-11-05]\n"
                "[sys.boot.reason]: [reboot,adb]\n%s" % (tags, tags, svc)
            )
        m = re.match(r"getprop (\S+)$", c)
        if m:
            return {
                "sys.boot_completed": "1", "init.svc.bootanim": "stopped", "ro.debuggable": "1",
                "gsm.sim.state": "LOADED,ABSENT", "sys.boot.reason": "reboot,adb",
                "persist.sys.boot.reason.history": "reboot,adb,1700000000",
            }.get(m.group(1), "")
        if "random/boot_id" in c:
            return self.boot + "\n"
        if c.startswith("id -u"):
            return "0\n"
        if c == "getenforce":
            return "Enforcing\n" if self.healthy else "Permissive\n"
        if c == "wm size":
            return "Physical size: 1080x2400\n"
        if c.startswith("pm list packages"):
            return "\n".join("package:" + p for p in [
                "com.android.settings", "com.android.deskclock", "com.android.calculator2",
                "com.android.contacts", "com.android.launcher3", "org.videolan.vlc",
                "com.futuremark.dmandroid.application",
            ]) + "\n"
        if "resolve-activity" in c:
            if "STILL_IMAGE_CAMERA" in c:
                return "org.lineageos.aperture/.CameraActivity\n"
            if "HOME" in c:
                return "com.android.launcher3/.Launcher\n"
            if "video/mp4" in c:
                return "org.videolan.vlc/.StartActivity\n"
            return "com.android.settings/.Settings\n"
        if "query-activities" in c:
            return "\n".join([
                "com.android.settings/.Settings", "com.android.deskclock/.DeskClock",
                "com.android.calculator2/.Calculator", "com.android.contacts/.People",
                "com.android.launcher3/.Launcher",
            ]) + "\n"
        if c.startswith("am start -W"):
            return "Status: ok\nLaunchState: COLD\nTotalTime: 350\nComplete\n"
        if "dumpsys gfxinfo" in c and "reset" not in c:
            return ("Total frames rendered: 120\nJanky frames: 6 (5.00%)\n"
                    "50th percentile: 7ms\n90th percentile: 12ms\n95th percentile: 15ms\n99th percentile: 22ms\n")
        if "cpuinfo_max_freq" in c:
            return "".join("cpu%d %d %s\n" % (i, 1800000 if i < 4 else 2800000, "0 1 2 3" if i < 4 else "4 5 6 7")
                           for i in range(8))
        if c == "dumpsys dropbox":
            return "2026-11-30 00:00:01 SYSTEM_BOOT (text, 200 bytes)\n"
        if c.startswith("ps -A -o PID,NAME"):
            sf = "900" if (self.healthy or time.time() - self.t0 < 4) else "999"
            return "PID NAME\n1000 system_server\n%s surfaceflinger\n1500 com.android.systemui\n" % sf
        if "dumpsys battery" in c:
            return "  level: 82\n  health: 2\n  temperature: 320\n  Charge counter: 4000000\n"
        if "input keyevent KEYCODE_SLEEP" in c:
            self.awake = False
        if "input keyevent KEYCODE_WAKEUP" in c:
            self.awake = True
        if "dumpsys display" in c:
            if "mOverrideDisplayInfo" in c:
                return "mOverrideDisplayInfo=DisplayInfo{rotation %d}\n" % self.stage
            return "  mScreenState=%s\n" % ("ON" if self.awake else "OFF")
        if "dumpsys power" in c:
            # Mimic Android 17 where `Display Power: state=` is absent from `dumpsys power`
            return "mWakefulness=Awake\n" if self.awake else "mWakefulness=Asleep\n"
        if "settings put system user_rotation" in c:
            self.stage = int(c.rsplit(" ", 1)[1])
            return ""
        if c.startswith("svc wifi"):
            self.wifi = "enable" in c
        if c.startswith("cmd wifi status"):
            return 'Wifi is enabled\nWifi is connected to "Lab"\n' if self.wifi else "Wifi is disabled\n"
        if "cmd bluetooth_manager" in c:
            self.bt = "enable" in c
        if "bluetooth_on" in c:
            return "1\n" if self.bt else "0\n"
        if "airplane-mode" in c:
            self.airplane = "enable" in c
        if "airplane_mode_on" in c:
            return "1\n" if self.airplane else "0\n"
        if c.startswith("svc data"):
            self.data = "enable" in c
        if "mobile_data" in c:
            return "1\n" if self.data else "0\n"
        if "mDataConnectionState" in c:
            return "  mDataConnectionState=%d\n" % (2 if self.data else 0)
        if "mServiceState" in c:
            return "  mServiceState={mVoiceRegState=0, mDataRegState=0}\n" if not self.airplane else "mVoiceRegState=3\n"
        if "ping" in c:
            return "OK\n"
        if "pm has-feature" in c:
            return "false\n" if "nfc" in c else "true\n"
        if c == "pm list features":
            return "\n".join("feature:" + f for f in [
                "android.hardware.bluetooth", "android.hardware.bluetooth_le", "android.hardware.wifi",
                "android.hardware.location.gps", "android.hardware.microphone", "android.hardware.camera.flash",
                "android.hardware.touchscreen", "android.hardware.fingerprint", "android.hardware.consumerir",
                "android.hardware.sensor.accelerometer", "android.hardware.sensor.gyroscope",
                "android.hardware.sensor.light", "android.hardware.sensor.proximity",
            ]) + "\n"
        if c == "dumpsys sensorservice":
            self.stage += 1
            return (
                "Sensor List:\n"
                "0x00000001) MPU6500 Accelerometer | InvenSense | ver: 1 | type: android.sensor.accelerometer(1) | perm: n/a\n"
                "0x00000002) MPU6500 Gyroscope     | InvenSense | ver: 1 | type: android.sensor.gyroscope(4) | perm: n/a\n"
                "0x00000005) TMD4903 Light         | ams        | ver: 1 | type: android.sensor.light(5) | perm: n/a\n"
                "0x00000006) TMD4903 Proximity     | ams        | ver: 1 | type: android.sensor.proximity(8) | perm: n/a\n"
                "0x5f677276) Gravity Sensor        | AOSP       | ver: 3 | type: android.sensor.gravity(9) | perm: n/a\n"
                "Recent Sensor events:\n"
                "MPU6500 Accelerometer: last 5 events\n"
                "\t 1 (ts=%d.500, wall=00:00:01.000) 0.12, 8.15, 5.45, \n"
                "TMD4903 Light: last 2 events\n"
                "\t 1 (ts=%d.200, wall=00:00:01.000) 125.0, 0.0, 0.0, \n"
                % (100 + self.stage, 100 + self.stage)
            )
        if "dumpsys bluetooth_manager" in c:
            return (
                "Bluetooth Status:\n  State: ON\n  Address: XX:XX:XX:XX:1F:AC\n  Name: Mock Phone\n"
                "Bluetooth crashed 0 times\n"
            )
        if "is-location-enabled" in c:
            return "true\n"
        if "dumpsys location" in c:
            return "  gnss provider: properties=ProviderProperties[requires=satellite]\n  mStarted=true\n"
        if "dumpsys media.audio_flinger" in c:
            return "Output thread 0x1, name AudioOut_D, type 0 (MIXER):\n  Standby: no\n  Frames written: 96000\n"
        if "dumpsys media.audio_policy" in c:
            return "  AUDIO_DEVICE_IN_BUILTIN_MIC\n"
        if "dumpsys vibrator" in c:
            return "VibratorManagerService:\n  vibrateOn = true\n"
        if "dumpsys input" in c:
            return "  Device 1: sec_touchscreen\n      Classes: TOUCH | TOUCH_MT\n"
        if "dumpsys consumer_ir" in c:
            return "Supported IR Frequencies: [16000, 60000]\n"
        if "dumpsys fingerprint" in c:
            return "Dumping for sensorId: 0, provider: FingerprintProvider\nHAL deaths since last reboot: 0\n"
        if "dumpsys media.metrics" in c:
            return "{mediadrm, description=Widevine CDM, vendor=Google}\n"
        if "dumpsys android.security.maintenance" in c:
            return "keystore2 running\n  Implementation name: KeyMintDevice\n"
        if "@RC" in c and "@U0" in c:
            return "@RC 0 @U0 100.00 @U1 100.50\n"
        if c.startswith("df -k"):
            return "/dev/block/dm-50 115000000 40000000 75000000 35% /data\n"
        if "sha256sum" in c and "command -v" in c:
            return "sha256sum\n"
        if c.startswith("sha256sum"):
            return "deadbeef  file\n"
        if "dumpsys media.camera" in c:
            return ("Has a flash unit: true\n"
                    "Active Camera Clients:\n[\nCamera ID: 0, Client Package Name: org.lineageos.aperture (PID: 4321)\n]\n")
        if "find /sdcard/DCIM" in c:
            self.stage += 1
            return "%d\n" % self.stage
        if c.startswith("stat -c"):
            return "500000\n"
        if "content query" in c:
            return "Row: 0 _id=42, _display_name=rec_0.mp4\n"
        if "dumpsys activity activities" in c:
            return "  topResumedActivity=ActivityRecord{abc u0 org.videolan.vlc/.PlayerActivity t10}\n"
        if c.startswith("pidof "):
            return "7777\n"
        if c.startswith("monkey -p com.futuremark"):
            return "Events injected: 1\n"
        if c.startswith("monkey "):
            return "// Monkey finished\nEvents injected: 100\n"
        if "dumpsys deviceidle get deep" in c:
            return "IDLE\n"
        if "/sys/power/suspend_stats/success" in c:
            self.stage += 1
            return "%d\n0\n" % (10 + self.stage * 2)
        if "/sys/class/wakeup/wakeup" in c:
            self.stage += 1
            return "qcom_rx_wakelock|%d|%d\n" % (self.stage * 2, self.stage * 50)
        if "uiautomator dump" in c:
            return (
                '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                '<node index="0" text="Wild Life" content-desc="" resource-id="id/wl" class="android.widget.TextView" '
                'package="com.futuremark.dmandroid.application" clickable="true" enabled="true" scrollable="false" '
                'checked="false" bounds="[100,400][500,500]"/>'
                '<node index="1" text="Run" content-desc="" resource-id="id/run" class="android.widget.Button" '
                'package="com.futuremark.dmandroid.application" clickable="true" enabled="true" scrollable="false" '
                'checked="false" bounds="[200,800][600,900]"/>'
                '<node index="2" text="Stability 98.4%" content-desc="" resource-id="id/st" class="android.widget.TextView" '
                'package="com.futuremark.dmandroid.application" clickable="false" enabled="true" scrollable="false" '
                'checked="false" bounds="[100,200][800,300]"/>'
                '<node index="3" text="Best loop score 8,450" content-desc="" resource-id="id/bl" class="android.widget.TextView" '
                'package="com.futuremark.dmandroid.application" clickable="false" enabled="true" scrollable="false" '
                'checked="false" bounds="[100,310][800,360]"/>'
                '<node index="4" text="Lowest loop score 8,315" content-desc="" resource-id="id/ll" class="android.widget.TextView" '
                'package="com.futuremark.dmandroid.application" clickable="false" enabled="true" scrollable="false" '
                'checked="false" bounds="[100,370][800,420]"/>'
                '</hierarchy>'
            )
        if "lock_settings verify" in c:
            return "Lock credential verified successfully\n"
        if c.startswith("uname"):
            return "Linux localhost 6.1.99-mock #1 SMP PREEMPT aarch64\n"
        return ""


def run_selftest():
    t0 = time.time()
    checks = []

    # 1. Scanner unit checks
    sc = Scanner()
    events = []
    extra = [
        "[  123.456789] Kernel panic - not syncing: Fatal exception",
        "[  124.000000] F2FS-fs (dm-50): inconsistent node block, need fsck",
        "11-30 01:00:01.000  1000  1100 W Watchdog: *** WATCHDOG KILLING SYSTEM PROCESS: Blocked in handler",
        "11-30 01:00:01.100  1000  1000 I ActivityManager: ANR in com.android.systemui",
        "11-30 01:00:01.300  1000  1000 I ActivityManager: Process com.foo (pid 123) has died: cch+5",
        '11-30 01:00:01.400  9999  9999 W sh      : type=1400 audit(0.0:9): avc:  denied  { read } for scontext=u:r:shell:s0 tcontext=u:object_r:sysfs_devfreq:s0 tclass=file permissive=1',
        '11-30 01:00:01.500 31566 31566 D nativeloader: Load /data/app/foo/lib/arm64/libmain.so using class loader ns clns-9: dlopen failed: library not found',
    ]
    for line in FAULTY_LOGS + extra:
        events.extend(sc.scan(line, "dmesg" if line.startswith("[") else "logcat"))
    cats = {e["cat"] for e in events}
    need = {"avc", "avc_shell", "java_crash", "lmk_kill", "media_error", "native_crash", "init_service", "linker",
            "kernel_panic", "storage", "watchdog", "anr"}
    assert need.issubset(cats), "scanner missing: %s" % (need - cats)
    assert not any("com.foo" in e.get("key", "") for e in events), "false positive on cached app death"
    assert not any("libmain.so" in e.get("key", "") for e in events), "false positive on debug nativeloader"
    assert all(e["sev"] == "info" for e in events if e["cat"] == "avc_shell"), "shell avc must be info"
    assert any("F2FS-fs" in e.get("key", "") for e in events), "alphanumeric token F2FS-fs mangled"
    checks.append("scanner_rules")

    # 2. Telemetry parser
    smp = parse_sample(MockAdb().sample(), 100.0)
    assert smp["temps"]["cpu"] == 52.0 and smp["temps"]["battery"] == 32.0 and len(smp["cpu"]) == 8
    assert smp["th_status"] == 0
    bad_adb = MockAdb()
    bad_adb.healthy = False
    assert parse_sample(bad_adb.sample(), 101.0)["th_status"] == 5
    checks.append("sample_parser")

    # 3. End-to-end faulty run + healthy all-15-modules run + triage + compare + logs
    from . import runner
    from .cli import main

    tmp = tempfile.mkdtemp(prefix="romstab_selftest_")
    orig_adb = runner.Adb
    orig_env = os.environ.get("ROMSTAB_MOCK_MODE")
    try:
        fast_flow = os.path.join(tmp, "fast_stress.json")
        with open(fast_flow, "w", encoding="utf-8") as f:
            json.dump({
                "name": "3dmark_wildlife_stress",
                "package": "com.futuremark.dmandroid.application",
                "description": "Fast mock stress flow",
                "steps": [
                    {"action": "launch"},
                    {"action": "tap", "any": "(?i)wild life", "timeout": 5},
                    {"action": "tap", "any": "(?i)^run$", "timeout": 5},
                    {"action": "monitor_until", "any": "(?i)stability", "timeout": 8, "poll": 0.5},
                    {"action": "screenshot", "name": "wl"},
                    {"action": "extract", "fields": {
                        "stability_pct": "(?i)stability[^0-9]{0,20}([0-9.]+)%",
                        "best_loop": "(?i)best loop score ([0-9,]+)",
                        "lowest_loop": "(?i)lowest loop score ([0-9,]+)",
                    }},
                ],
                "thresholds": {"stability_pct": {"warn_below": 60}},
            }, f)

        runner.Adb = MockAdb
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            # Run A: faulty ROM
            MockAdb.healthy = False
            os.environ["ROMSTAB_MOCK_MODE"] = "faulty"
            out_bad = os.path.join(tmp, "bad")
            rc_bad = main(["--out", out_bad, "run", "--no-auto-fetch", "--no-play-install",
                           "--tests", "sanity,screen", "--set", "screen.cycles=2", "--interval", "1"])
            assert rc_bad == 2, "expected exit 2 (FAIL) on faulty ROM, got %s" % rc_bad
            dir_bad = open(os.path.join(out_bad, "latest.txt"), encoding="utf-8").read().strip()
            tri_bad = triage(dir_bad)
            assert tri_bad["verdict"] == "FAIL" and not tri_bad["release_ready"] and tri_bad["blockers_p0"]
            checks.append("faulty_run_and_triage")

            # Run B: healthy ROM across all 17 test modules (including hardware + sensors + host BT link)
            MockAdb.healthy = True
            os.environ["ROMSTAB_MOCK_MODE"] = "healthy"
            out_ok = os.path.join(tmp, "ok")
            rc_ok = main([
                "--out", out_ok, "run", "--no-auto-fetch", "--no-play-install",
                "--tests", "sanity,hardware,launch,ui_render,screen,rotation,toggles,camera,video,memory,io,thermal_loop,cpu,monkey,sleep,reboot,bench",
                "--flows", fast_flow,
                "--set", "launch.rounds=1", "--set", "launch.max_apps=1",
                "--set", "ui_render.rounds=1",
                "--set", "screen.cycles=1", "--set", "screen.off_s=0.2", "--set", "screen.on_s=0.2",
                "--set", "rotation.cycles=1", "--set", "rotation.settle_s=0.2",
                "--set", "toggles.cycles=1",
                "--set", "camera.cycles=1", "--set", "camera.open_s=0.2", "--set", "camera.video_every=1", "--set", "camera.video_s=0.2",
                "--set", "video.record_count=1", "--set", "video.record_s=1", "--set", "video.play_s=1",
                "--set", "memory.apps=4", "--set", "memory.dwell_s=0.2",
                "--set", "io.size_mb=64", "--set", "io.cycles=1",
                "--set", "thermal_loop.loops=2", "--set", "thermal_loop.encode_s=1", "--set", "thermal_loop.play_s=1",
                "--set", "thermal_loop.burst_mb=32", "--set", "thermal_loop.cooldown_s=0.2",
                "--set", "cpu.minutes=0.05",
                "--set", "monkey.events=100",
                "--set", "sleep.minutes=0.02",
                "--set", "reboot.cycles=1", "--set", "reboot.settle_s=0.2",
                "--interval", "1",
            ])
        assert rc_ok == 0, "expected exit 0 (PASS) on healthy ROM, got %s" % rc_ok
        dir_ok = open(os.path.join(out_ok, "latest.txt"), encoding="utf-8").read().strip()
        tri_ok = triage(dir_ok)
        assert tri_ok["verdict"] == "PASS" and tri_ok["release_ready"] and tri_ok["counts"]["tests_pass"] == 17
        assert os.path.isfile(tri_ok["artifacts"]["report_html"])
        checks.append("healthy_all_17_tests")

        cmp_res = compare(dir_bad, dir_ok)
        assert cmp_res["improvements"] and not cmp_res["regressions"]
        assert cmp_res["metrics"]["bench:3dmark_wildlife_stress.stability_pct"]["cand"] == 98.4
        checks.append("compare_runs")

        lg = search_logs(dir_bad, pattern="libfoo\\.so")
        assert lg["count"] >= 1
        checks.append("search_logs")

        # 4. APK bundle (.xapk) auto-install & all built-in flow schemas
        import zipfile
        from . import apks, ui
        flows = ui.list_flows()
        expect_flows = {"3dmark_wildlife", "3dmark_wildlife_stress", "pcmark_work", "geekbench6_cpu",
                        "androbench", "cpu_throttling_test", "antutu"}
        assert expect_flows.issubset(set(flows)), "missing flows: %s" % (expect_flows - set(flows))
        apks_dir = os.path.join(tmp, "apks_cache")
        os.makedirs(apks_dir, exist_ok=True)
        xapk_p = os.path.join(apks_dir, "pcmark.xapk")
        with zipfile.ZipFile(xapk_p, "w") as zf:
            zf.writestr("base.apk", b"PK\x03\x04mockbase")
            zf.writestr("split_config.arm64_v8a.apk", b"PK\x03\x04mocksplit")
            zf.writestr("Android/obb/com.futuremark.pcmark.android.benchmark/main.1.obb", b"mockobb")
        inst = apks.install_cached(MockAdb(), apks_dir, "com.futuremark.pcmark.android.benchmark")
        assert inst["ok"] and inst["files"] == 2 and inst["obbs"] == 1, inst
        checks.append("apk_bundle_installer_and_7_flows")

        # 5. Hardware-aware AnTuTu companion, standard<=8m, thermal/battery safety guard, and 3dmark->antutu fallback
        from .context import Ctx
        from .suites import SUITES

        std_cpu = dict(SUITES["standard"]["plan"])["cpu"]["minutes"]
        assert std_cpu <= 8, "standard cpu duration must be <= 8m, got %s" % std_cpu

        class ZeroflteMock(MockAdb):
            installed_pkgs = {"com.android.settings"}

            def run(self, args, timeout=60, binary=False):
                if args[0] in ("install", "install-multiple"):
                    for p in args[1:]:
                        if "antutu" in p and "lite" in p:
                            self.installed_pkgs.add("com.antutu.benchmark.full.lite")
                        elif "antutu" in p:
                            self.installed_pkgs.add("com.antutu.ABenchMark")
                    return 0, "Success\n", ""
                return super().run(args, timeout=timeout, binary=binary)

            def _respond(self, c):
                if c.startswith("grep -m1 MemTotal"):
                    return "MemTotal: 2988100 kB\n"
                if c == "getprop ro.opengles.version":
                    return "196609\n"  # OpenGL ES 3.1 (Mali-T760)
                if c == "getprop ro.hardware.vulkan":
                    return "\n"
                if "pm list features" in c and "vulkan" in c:
                    return "\n"
                if c.startswith("pm list packages"):
                    return "".join("package:%s\n" % p for p in sorted(self.installed_pkgs))
                if c.startswith("pm path "):
                    pkg = c.split()[2]
                    return ("package:/data/app/%s/base.apk\n" % pkg) if pkg in self.installed_pkgs else ""
                if "uiautomator dump" in c:
                    return (
                        '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                        '<node index="0" text="Test Now" content-desc="" resource-id="id/btn" class="android.widget.Button" '
                        'package="com.antutu.ABenchMark" clickable="true" enabled="true" scrollable="false" '
                        'checked="false" bounds="[200,300][600,420]"/>'
                        '<node index="1" text="Total Score 185,420" content-desc="" resource-id="id/sc" class="android.widget.TextView" '
                        'package="com.antutu.ABenchMark" clickable="false" enabled="true" scrollable="false" '
                        'checked="false" bounds="[100,150][800,250]"/>'
                        '</hierarchy>'
                    )
                return super()._respond(c)

        zf = ZeroflteMock()
        assert apks.select_antutu_companion(zf) == "antutu_3d_lite"

        class FlagshipMock(MockAdb):
            def _respond(self, c):
                if c.startswith("grep -m1 MemTotal"):
                    return "MemTotal: 12000000 kB\n"
                if c == "getprop ro.opengles.version":
                    return "196610\n"
                if c == "getprop ro.hardware.vulkan":
                    return "adreno\n"
                return super()._respond(c)

        assert apks.select_antutu_companion(FlagshipMock()) == "antutu_3d"

        # Verify safety guard conditions: th_status>=5, sustained cpu>=98 >30s, bat<20%, and --max-th-status 6 override
        gctx = Ctx(zf, os.path.join(tmp, "guard"))
        try:
            gst = {}
            gctx.samples.append({"t": time.time(), "th_status": 5, "temps": {"cpu": 88.0}, "bat": {"level": 60}})
            assert gctx.check_safety_guard(gst)[0] is True
            gctx.samples[-1] = {"t": time.time(), "th_status": 2, "temps": {"cpu": 75.0}, "bat": {"level": 18}}
            assert gctx.check_safety_guard(gst)[0] is True
            gctx.samples[-1] = {"t": time.time(), "th_status": 3, "temps": {"cpu": 99.0}, "bat": {"level": 60}}
            assert gctx.check_safety_guard(gst)[0] is False  # < 30s sustained so far
            gst["cpu_hot_since"] = time.time() - 35.0
            assert gctx.check_safety_guard(gst)[0] is True   # > 30s sustained -> abort
        finally:
            gctx.close()

        # Verify --max-th-status 6 --max-cpu-temp 94 (for SoCs like zeroflte where th_status=5 triggers at ~80°C)
        zctx = Ctx(zf, os.path.join(tmp, "guard_th6"), max_th_status=6, max_cpu_temp=94.0)
        try:
            zst = {}
            zctx.samples.append({"t": time.time(), "th_status": 5, "temps": {"cpu": 85.0, "battery": 35.0}, "bat": {"level": 60}})
            assert zctx.check_safety_guard(zst)[0] is False  # th_status=5 at 85°C allowed!
            zctx.samples[-1] = {"t": time.time(), "th_status": 5, "temps": {"cpu": 94.5, "battery": 36.0}, "bat": {"level": 60}}
            assert zctx.check_safety_guard(zst)[0] is False  # < 30s sustained at 94.5°C
            zst["cpu_hot_since"] = time.time() - 32.0
            assert zctx.check_safety_guard(zst)[0] is True   # > 30s sustained >= 94°C -> abort!
            zst.clear()
            zctx.samples[-1] = {"t": time.time(), "th_status": 5, "temps": {"cpu": 99.2, "battery": 36.0}, "bat": {"level": 60}}
            assert zctx.check_safety_guard(zst)[0] is True   # >= 99.0°C (94 + 5) immediate ceiling -> abort!
            zctx.samples[-1] = {"t": time.time(), "th_status": 6, "temps": {"cpu": 85.0, "battery": 36.0}, "bat": {"level": 60}}
            assert zctx.check_safety_guard(zst)[0] is True   # th_status=6 (SHUTDOWN) -> abort!
            zctx.samples[-1] = {"t": time.time(), "th_status": 5, "temps": {"cpu": 84.0, "battery": 46.5}, "bat": {"level": 60}}
            assert zctx.check_safety_guard(zst)[0] is True   # battery >= 46°C still protected!
        finally:
            zctx.close()

        # Verify bench fallback: 3dmark absent + auto_fetch=True -> auto-installs antutu + antutu_3d_lite instead of SKIP
        fb_apks = os.path.join(tmp, "fb_apks")
        os.makedirs(os.path.join(fb_apks, "antutu"), exist_ok=True)
        os.makedirs(os.path.join(fb_apks, "antutu_3d_lite"), exist_ok=True)
        with open(os.path.join(fb_apks, "antutu", "antutu.apk"), "wb") as f:
            f.write(b"PK\x03\x04mock")
        with open(os.path.join(fb_apks, "antutu_3d_lite", "antutu_3d_lite.apk"), "wb") as f:
            f.write(b"PK\x03\x04mock")
        from . import ui as ui_mod
        orig_load = ui_mod.load_flow

        def _fast_antutu_loader(name):
            fl = orig_load(name)
            if fl.get("name") == "antutu":
                fl = dict(fl)
                fl["steps"] = [st for st in fl["steps"] if st.get("action") != "sleep"]
            return fl

        runner.Adb = ZeroflteMock
        ui_mod.load_flow = _fast_antutu_loader
        from .tests import t_bench as tb_mod
        tb_mod.load_flow = _fast_antutu_loader
        try:
            with contextlib.redirect_stdout(buf):
                out_fb = os.path.join(tmp, "fb_run")
                rc_fb = main(["--out", out_fb, "--apks-dir", fb_apks, "run", "--auto-fetch", "--no-play-install",
                              "--tests", "bench", "--flows", "3dmark_wildlife_stress", "--interval", "1"])
            assert rc_fb == 0, "expected PASS on bench fallback to antutu, got %s" % rc_fb
            assert "com.antutu.ABenchMark" in ZeroflteMock.installed_pkgs
            assert "com.antutu.benchmark.full.lite" in ZeroflteMock.installed_pkgs
        finally:
            ui_mod.load_flow = orig_load
            tb_mod.load_flow = orig_load

        # Verify camera, video, and thermal_loop abort cleanly (WARN, not FAIL/SKIP) when check_safety_guard triggers
        from .context import Result
        from .tests.t_media import camera as cam_fn, video as vid_fn
        from .tests.t_stress import thermal_loop as tloop_fn

        mctx = Ctx(MockAdb(), os.path.join(tmp, "media_guard"), apks_dir=fb_apks,
                   auto_fetch=False, play_install=False, log_stream=buf)
        try:
            mctx.samples.append({"t": time.time(), "th_status": 5, "temps": {"cpu": 92.0, "battery": 35.0}, "bat": {"level": 60}})
            cam_res = Result("camera", "camera", dict(runner.REGISTRY["camera"]["defaults"], cycles=5))
            cam_fn(mctx, cam_res, cam_res.params)
            assert cam_res.status == "WARN" and cam_res.metrics.get("safety_cutoff"), cam_res.to_dict()
            assert cam_res.metrics.get("cycles_ran") == 0

            vid_res = Result("video", "video", dict(runner.REGISTRY["video"]["defaults"], record_count=2, record_s=5))
            vid_fn(mctx, vid_res, vid_res.params)
            assert vid_res.status == "WARN" and vid_res.metrics.get("safety_cutoff"), vid_res.to_dict()

            tl_res = Result("thermal_loop", "thermal_loop", dict(runner.REGISTRY["thermal_loop"]["defaults"], loops=3))
            tloop_fn(mctx, tl_res, tl_res.params)
            assert tl_res.status == "WARN" and tl_res.metrics.get("safety_cutoff"), tl_res.to_dict()
        finally:
            mctx.close()
        assert "camera" in runner.HEAVY_TESTS and "video" in runner.HEAVY_TESTS
        checks.append("zeroflte_fallback_and_safety_guards")

        # 6. Multi-stage adb auto-recovery (Stage 1 reconnect + Stage 2 daemon restart) & AnTuTu scrolled/USB-popup UI
        from .adb import AdbError

        class UsbGlitchMock(MockAdb):
            def __init__(self, need_stage=1):
                super().__init__()
                self.need_stage = need_stage
                self.wedged = True
                self.calls = []

            def run(self, args, timeout=60, binary=False):
                self.calls.append(tuple(args))
                if args[0] == "reconnect" and self.need_stage == 1:
                    self.wedged = False
                    return 0, "reconnecting\n", ""
                if args[0] == "start-server" and self.need_stage == 2:
                    self.wedged = False
                    return 0, "", ""
                if self.wedged:
                    if args[0] == "get-state":
                        return 1, "", "error: device offline\n"
                    if args[0] == "shell":
                        return 1, "", "error: device offline\n"
                return super().run(args, timeout=timeout, binary=binary)

            def _respond(self, c):
                if c == "echo ok":
                    return "ok\n"
                return super()._respond(c)

        # Stage 1: transient USB disconnect mid-command (`ctx.sh`) recovers via `adb reconnect` & logs WARN usb_disconnect
        g1 = UsbGlitchMock(need_stage=1)
        rctx1 = Ctx(g1, os.path.join(tmp, "rec_s1"), log_stream=buf)
        try:
            out_s1 = rctx1.sh("echo ok")
            assert out_s1.strip() == "ok" and not rctx1.device_lost
            ev_s1 = rctx1.events.summary_for("setup")
            assert any(u["cat"] == "usb_disconnect" for u in ev_s1["unique"]), ev_s1
        finally:
            rctx1.close()

        # Stage 2: wedged host daemon + `device_lost=True` recovers via `kill-server` + `start-server` in `ensure_online`
        g2 = UsbGlitchMock(need_stage=2)
        rctx2 = Ctx(g2, os.path.join(tmp, "rec_s2"), log_stream=buf)
        try:
            rctx2.device_lost = True
            assert rctx2.ensure_online(timeout=5.0) is True
            assert not rctx2.device_lost
            assert ("kill-server",) in g2.calls and ("start-server",) in g2.calls
        finally:
            rctx2.close()

        # AnTuTu UI flow resilience: USB popup + scrolled-down homeScrollView recovers back to top & taps main_test_start
        class ScrolledAntutuMock(MockAdb):
            def __init__(self):
                super().__init__()
                self.usb_popup = True
                self.scrolled_bottom = True
                self.tapped_start = False

            def _respond(self, c):
                if c == "echo ok":
                    return "ok\n"
                if "input keyevent KEYCODE_BACK" in c:
                    self.usb_popup = False
                    return ""
                if c.startswith("input swipe "):
                    parts = [int(x) for x in c.split()[2:6]]
                    if parts[3] > parts[1]:  # swipe down -> scrolled back to top!
                        self.scrolled_bottom = False
                    return ""
                if c.startswith("input tap "):
                    self.tapped_start = True
                    return ""
                if "dumpsys activity activities" in c and self.tapped_start:
                    return "  topResumedActivity=ActivityRecord{u0 com.antutu.ABenchMark/.ui.test.activity.ActivityScoreBench}\n"
                if "uiautomator dump" in c:
                    if self.usb_popup:
                        return ('<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                                '<node index="0" text="Select USB mode" content-desc="" resource-id="" '
                                'class="android.widget.TextView" package="com.android.settings" clickable="false" '
                                'enabled="true" scrollable="false" checked="false" bounds="[100,500][500,580]"/>'
                                '</hierarchy>')
                    if self.scrolled_bottom:
                        return ('<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                                '<node index="0" text="" content-desc="" resource-id="com.antutu.ABenchMark:id/homeScrollView" '
                                'class="android.widget.ScrollView" package="com.antutu.ABenchMark" clickable="false" '
                                'enabled="true" scrollable="true" checked="false" bounds="[200,150][1200,700]"/>'
                                '<node index="1" text="MORE" content-desc="" resource-id="com.antutu.ABenchMark:id/homeTempMonMore" '
                                'class="android.widget.Button" package="com.antutu.ABenchMark" clickable="true" '
                                'enabled="true" scrollable="false" checked="false" bounds="[850,520][1150,620]"/>'
                                '</hierarchy>')
                    return ('<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                            '<node index="0" text="" content-desc="" resource-id="com.antutu.ABenchMark:id/homeScrollView" '
                            'class="android.widget.ScrollView" package="com.antutu.ABenchMark" clickable="false" '
                            'enabled="true" scrollable="true" checked="false" bounds="[200,150][1200,700]"/>'
                            '<node index="1" text="" content-desc="Test Now" resource-id="com.antutu.ABenchMark:id/main_test_start" '
                            'class="android.widget.LinearLayout" package="com.antutu.ABenchMark" clickable="true" '
                            'enabled="true" scrollable="false" checked="false" bounds="[350,280][620,440]"/>'
                            '</hierarchy>')
                return super()._respond(c)

        sam = ScrolledAntutuMock()
        uctx = Ctx(sam, os.path.join(tmp, "antutu_ui"), log_stream=buf)
        try:
            ant_flow = dict(ui_mod.load_flow("antutu"))
            ant_flow["steps"] = ant_flow["steps"][:6]  # launch -> EULA skip -> start tap -> post-tap skip_if
            ant_flow["steps"][1] = {"action": "sleep", "sec": 0.1}
            fres = ui_mod.run_flow(uctx, ant_flow, os.path.join(tmp, "antutu_ui", "shots"))
            assert fres["ok"] and sam.tapped_start and not sam.usb_popup, fres
        finally:
            uctx.close()
        checks.append("adb_auto_recover_and_antutu_calibration")

        # 7. AudioFlinger mixer check must not truncate at `head -n 80` (dandelion / serrano3g regression)
        from .tests.t_hardware import _check_audio

        class AudioLateThreadMock(MockAdb):
            def _respond(self, c):
                if "dumpsys media.audio_flinger" in c:
                    full = ["Client pid=%d" % (1000 + i) for i in range(110)] + [
                        "Output thread 0xaec0fa00, name AudioOut_D, tid 544, type 0 (MIXER):",
                        "  Standby: yes",
                        "  Frames written: 7069440",
                    ]
                    if "head -n" in c:
                        m_h = re.search(r"head -n\s+(\d+)", c)
                        full = full[: int(m_h.group(1))]
                    if "grep -E" in c:
                        full = [l for l in full if re.search(r"Output thread|type [0-9]+ \(MIXER\)|Standby:|Frames written:", l)]
                    return "\n".join(full) + "\n"
                return super()._respond(c)

        actx = Ctx(AudioLateThreadMock(), os.path.join(tmp, "audio_late"), log_stream=buf)
        try:
            ares = Result("hardware", "hardware", {})
            aud_m = _check_audio(actx, ares, {"android.hardware.microphone"})
            assert aud_m["mixer_ready"] is True and aud_m["audioserver_alive"] is True, aud_m
            assert ares.status == "PASS", ares.to_dict()
        finally:
            actx.close()
        checks.append("audio_flinger_late_mixer_thread")
    finally:
        runner.Adb = orig_adb
        if orig_env is None:
            os.environ.pop("ROMSTAB_MOCK_MODE", None)
        else:
            os.environ["ROMSTAB_MOCK_MODE"] = orig_env
        shutil.rmtree(tmp, ignore_errors=True)

    return {"ok": True, "checks": checks, "duration_s": round(time.time() - t0, 1)}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--mock-stream":
        sys.exit(_stream_helper_main(sys.argv[2:]))
    r = run_selftest()
    print(json.dumps(r, indent=1))
