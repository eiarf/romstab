"""Log line classifier: turns logcat / dmesg lines into stability events.

Severity meaning (used by the runner to decide test verdicts):
  critical -> test FAIL   (core process crash, kernel panic, watchdog, soft reboot, fs corruption ...)
  error    -> test WARN   (vendor service crash, linker error, GPU fault, subsystem restart ...)
  warn     -> test WARN   (SELinux denial, app crash, binder trouble, media errors ...)
  info     -> statistics only (LMK kills, skipped frames, noisy HAL error lines)
"""
from __future__ import annotations

import re

CRIT, ERR, WARN, INFO = "critical", "error", "warn", "info"
SEV_RANK = {INFO: 0, WARN: 1, ERR: 2, CRIT: 3}

CORE_EXACT = {
    "system_server", "com.android.systemui", "com.android.phone", "surfaceflinger",
    "com.android.bluetooth", "com.google.android.bluetooth", "com.android.nfc", "com.android.se",
    "com.android.networkstack", "com.google.android.networkstack", "com.android.networkstack.process",
    "cameraserver", "audioserver", "mediaserver", "media.codec", "media.swcodec", "media.extractor",
    "netd", "vold", "init", "lmkd", "logd", "servicemanager", "hwservicemanager", "vndservicemanager",
    "zygote", "zygote64", "webview_zygote", "com.android.launcher3", "com.google.android.apps.nexuslauncher",
    "com.android.providers.media.module", "com.google.android.providers.media.module",
    "android.process.media", "android.process.acore", "com.android.permissioncontroller",
    "com.google.android.permissioncontroller", "com.android.settings", "com.android.inputmethod.latin",
    "com.google.android.inputmethod.latin", "com.android.server.telecom", "com.android.ims",
    "com.qualcomm.qti.ims", "org.codeaurora.ims", "com.android.wifi.resources",
}
_CORE_RE = re.compile(
    r"^/(?:system|system_ext|vendor|odm|product|apex)/|android\.hardware\.|^vendor\.|^(?:surfaceflinger|system_server|zygote64?)$"
)


def is_core(proc):
    if not proc:
        return False
    p = proc.strip()
    return p in CORE_EXACT or bool(_CORE_RE.search(p))


def norm(s, n=150):
    s = re.sub(r"0x[0-9a-fA-F]+", "#", s)
    s = re.sub(r"(?<![A-Za-z])\d+(?:\.\d+)?", "#", s)
    return s.strip()[:n]


LINE_RE = re.compile(r"^(\d\d-\d\d\s+\d\d:\d\d:\d\d\.\d+)\s+(\d+)\s+(\d+)\s+([VDIWEFAS])\s+(.*?)\s*: (.*)$")
KTS_RE = re.compile(r"^\[\s*(\d+\.\d+)\]")

# Cheap pre-filter; only lines matching this (or E/F lines from HAL tags) go through the rules.
TRIGGER = re.compile(
    r"FATAL EXCEPTION|Process: |>>> .* <<<|ANR in |WATCHDOG|Watchdog|has died|Exit zygote|Service '|"
    r"exited \d+ times|avc:|panic|Oops|BUG[: ]|WARNING: CPU|Unable to handle|bark|bite|restart|crash|fault|"
    r"hang|reset|EXT4-fs|F2FS|I/O error|ufshcd|mmc\d|hermal|dlopen failed|CANNOT LINK|cannot locate symbol|"
    r"VINTF|Waited one second|binder|Kill '|Skipped \d+ frames|died|dead|Rescue|timed out|stall|lockup|"
    r"blocked for more than|overheat|shutting down",
    re.I,
)

MEDIA_TAG = re.compile(r"^(CCodec\w*|Codec2\w*|C2\w*|MediaCodec\w*|ACodec|OMX\w*|NuPlayer\w*|MediaPlayer\w*|ExoPlayer\w*|MPEG4Writer|MediaExtractor\w*|c2\.[\w.]+)$")
CAM_TAG = re.compile(r"^(Camera\w*|CamX|CHI\w*|QCamera\w*|mtkcam\w*|CamDev\w*|camera\w*|Camera3-\w+|Camera2-\w+)$", re.I)
AUDIO_TAG = re.compile(r"^(AudioFlinger|AudioPolicy\w*|audio_hw\w*|AudioALSA\w*|AudioHAL\w*|APM_\w+|audio_route|soundtrigger\w*|AHAL\w*|PAL\w*)$", re.I)
SF_TAG = re.compile(r"^(SurfaceFlinger|HWComposer|hwcomposer\w*|SDM\w*|sdm\w*|DisplayManager|HWC\w*|BufferQueue\w*)$")
RIL_TAG = re.compile(r"^(RILJ|RIL\w*|rild|qcrild\w*|ImsService\w*|IMS\w*)$")

R_PROC = re.compile(r"^Process: ([^,\s]+), PID: (\d+)")
R_NATIVE = re.compile(r"pid: (\d+), tid: \d+, name: .*?>>> (.+?) <<<")
R_ANR = re.compile(r"ANR in (\S+)")
R_WDOG = re.compile(r"WATCHDOG KILLING SYSTEM PROCESS|Watchdog: \*\*\* |Watchdog\s*:.*[Bb]locked in")
R_SSDIED = re.compile(r"System server process \d+ has died|Exit zygote|Restarting system server|system_server (?:crashed|died)\b")
R_INIT_SVC = re.compile(r"Service '([^']+)' \(pid (\d+)\) (?:received signal (\d+)|exited with status (\d+))")
R_INIT_CRIT = re.compile(r"(?:critical process|process with updatable components) '([^']+)' exited (\d+) times")
R_AVC = re.compile(
    r"avc:\s+denied\s+\{\s*([^}]+?)\s*\}.*?scontext=u:r:([\w.-]+):.*?tcontext=u:\w+:([\w.-]+):.*?tclass=([\w.-]+)(?:.*?permissive=(\d))?"
)
R_KPANIC = re.compile(
    r"Kernel panic|Internal error: Oops|Unable to handle kernel|kernel BUG at|[Ww]atchdog bark|watchdog bite|"
    r"Causing a watchdog bite|SError Interrupt|Rebooting in \d+ seconds"
)
R_KBUG = re.compile(
    r"\bBUG: |scheduling while atomic|soft lockup|hard LOCKUP|self-detected stall|rcu_preempt detected stalls|"
    r"blocked for more than \d+ seconds"
)
R_KWARN = re.compile(r"WARNING: CPU: \d+ PID: \d+")
R_FS = re.compile(
    r"EXT4-fs error|EXT4-fs \(.*\): .*corrupt|F2FS-fs.*(?:[Cc]orrupt|inconsistent|need fsck|need_fsck|panic)|"
    r"blk_update_request: I/O error|Buffer I/O error|I/O error, dev "
)
R_BLK = re.compile(r"ufshcd.*(?:error|abort|fail)|mmc\d+: .*(?:error|timeout|timed out)|F2FS-fs.*error")
R_THERMAL = re.compile(
    r"(?i)(?:thermal|overheat).*(?:shutting down|emergency shutdown|initiating shutdown|critical shutdown)|"
    r"shutting down due to (?:high )?temperature|reached critical temperature"
)
R_SSR = re.compile(
    r"(?i)subsys-restart: .*(?:restarting|crashed|fatal)|restart sequence requested for|subsystem failure reason|"
    r"remoteproc\S*:? .*(?:crash detected|crashed|fatal error|watchdog)|"
    r"\b(?:modem|mpss|adsp|cdsp|slpi|wcnss|venus|npu)\b.*\b(?:has crashed|crashed|fatal error|err_fatal)\b"
)
R_GPU = re.compile(
    r"(?i)\b(?:kgsl|adreno)\b.*\b(?:gpu fault|page ?fault|hang detected|gpu hang|snapshot|soft reset|recovery)\b|"
    r"\bmali\b.*\b(?:page fault|mmu fault|gpu fault|reset|hang|job timeout)\b|"
    r"\bgpu\b.*\b(?:hang detected|fault detected|recovery started|reset triggered)\b"
)
R_RESCUE = re.compile(r"Attempting rescue level|RescueParty.*(?:Attempting|Performing|Factory reset)|Rescue Party")
R_LINK = re.compile(r"dlopen failed|CANNOT LINK EXECUTABLE|cannot locate symbol|library \"[^\"]+\" not found")
R_VINTF = re.compile(r"Could not find .* in the VINTF manifest|not (?:declared )?in (?:the )?VINTF manifest|Waited one second for [\w.@/-]+")
R_BINDER = re.compile(
    r"(?i)binder.*(?:transaction failed|alloc.*failed|buffer.*fail|ran out of|starved|thread pool.*exhausted)|binder_alloc: .* no vma"
)
R_HALDIED = re.compile(r"(?i)\b(?:hal|composer|hwbinder|camera ?provider|android\.hardware\.[\w.@-]+)\b.*\b(?:died|dead)\b")
R_AMKILL = re.compile(r"^\[\d+,\d+,([^,]+),(-?\d+),([^\]]*)\]")
R_SKIP = re.compile(r"Skipped (\d+) frames")
R_FATALISH = re.compile(r"(?i)fatal|died|dead object|crash|hang|timed? ?out|no response|abort")


class Scanner:
    """Stateful classifier (keeps state for multi-line Java crashes)."""

    def __init__(self):
        self.pending = {}

    def scan(self, line, source="logcat"):
        m = LINE_RE.match(line)
        if m:
            _ts, pid, _tid, lvl, tag, msg = m.groups()
        else:
            pid, lvl, tag, msg = "", "", "", line
        special = lvl in ("E", "F") and bool(
            MEDIA_TAG.match(tag) or CAM_TAG.match(tag) or AUDIO_TAG.match(tag) or SF_TAG.match(tag) or RIL_TAG.match(tag)
        )
        memtag = tag in ("am_kill", "lowmemorykiller", "lmkd")
        if not memtag and not special and not TRIGGER.search(msg):
            return []
        out = []

        def ev(sev, cat, key, proc=None, **kw):
            d = {"sev": sev, "cat": cat, "key": key, "msg": line[:500], "src": source}
            if proc:
                d["proc"] = proc
            d.update(kw)
            out.append(d)
            return out

        # ---------------------------------------------------------- Java crash
        if tag == "AndroidRuntime":
            if "FATAL EXCEPTION IN SYSTEM PROCESS" in msg:
                return ev(CRIT, "java_crash", "java_crash:system_server", "system_server")
            if msg.startswith("FATAL EXCEPTION"):
                self.pending[pid] = True
                return out
            mp = R_PROC.match(msg)
            if mp and self.pending.pop(pid, None):
                proc = mp.group(1)
                return ev(CRIT if is_core(proc) else WARN, "java_crash", "java_crash:" + proc, proc)
            return out
        # --------------------------------------------------------- native crash
        mn = R_NATIVE.search(msg)
        if mn:
            proc = mn.group(2).strip()
            return ev(CRIT if is_core(proc) else WARN, "native_crash", "native_crash:" + proc, proc)
        # ------------------------------------------------------------------ ANR
        ma = R_ANR.search(msg)
        if ma and tag in ("ActivityManager", "ANRManager", ""):
            proc = ma.group(1)
            return ev(CRIT if is_core(proc) else WARN, "anr", "anr:" + proc, proc)
        if R_WDOG.search(msg):
            return ev(CRIT, "watchdog", "system_server watchdog", "system_server")
        if R_SSDIED.search(msg):
            return ev(CRIT, "system_restart", "system_server died (soft reboot)", "system_server")
        # ----------------------------------------------------------------- init
        mi = R_INIT_CRIT.search(msg)
        if mi:
            return ev(CRIT, "init_service", "critical process exited: " + mi.group(1), mi.group(1))
        mi = R_INIT_SVC.search(msg)
        if mi and (tag in ("init", "") or source == "dmesg"):
            name, sig, status = mi.group(1), mi.group(3), mi.group(4)
            if status == "0" or name.startswith("exec "):
                return out
            if sig in ("9", "15"):
                sev = INFO
            elif sig:
                sev = ERR if sig in ("4", "6", "7", "8", "11", "31") else WARN
            else:
                sev = WARN
            what = ("signal " + sig) if sig else ("exit " + status)
            return ev(sev, "init_service", "%s (%s)" % (name, what), name)
        # -------------------------------------------------------------- SELinux
        mv = R_AVC.search(msg)
        if mv:
            perms, s, t, cls, perm = mv.groups()
            if s == "shell":
                return ev(INFO, "avc_shell", "%s -> %s:%s { %s }" % (s, t, cls, perms), s, permissive=perm)
            return ev(WARN, "avc", "%s -> %s:%s { %s }" % (s, t, cls, perms), s, permissive=perm)
        # --------------------------------------------------------------- kernel
        if R_KPANIC.search(msg):
            return ev(CRIT, "kernel_panic", norm(msg))
        if R_FS.search(msg):
            return ev(CRIT, "storage", norm(msg))
        if R_THERMAL.search(msg):
            return ev(CRIT, "thermal_shutdown", norm(msg))
        if R_RESCUE.search(msg):
            return ev(CRIT, "rescue_party", norm(msg))
        if R_KBUG.search(msg):
            return ev(ERR, "kernel_bug", norm(msg))
        if R_BLK.search(msg):
            return ev(ERR, "storage", norm(msg))
        if R_SSR.search(msg):
            return ev(ERR, "subsystem_crash", norm(msg))
        if R_GPU.search(msg):
            return ev(ERR, "gpu_fault", norm(msg))
        if R_KWARN.search(msg):
            return ev(WARN, "kernel_warn", norm(msg))
        # ------------------------------------------------------- linker / HALs
        if R_LINK.search(msg):
            if lvl == "D" or (tag == "nativeloader" and "/data/app/" in msg):
                return out
            return ev(ERR, "linker", norm(msg), tag or None)
        if R_HALDIED.search(msg) and tag != "ActivityManager":
            return ev(ERR, "hal_died", norm(msg), tag or None)
        if R_VINTF.search(msg):
            return ev(WARN, "vintf", norm(msg))
        if R_BINDER.search(msg):
            return ev(WARN, "binder", norm(msg))
        # --------------------------------------------------------------- memory
        if tag in ("lowmemorykiller", "lmkd"):
            mk = re.match(r"Kill(?:ing)? '([^']+)'", msg)
            if mk:
                return ev(INFO, "lmk_kill", "lmk:" + mk.group(1), mk.group(1))
            return out
        if tag == "am_kill":
            mk = R_AMKILL.match(msg)
            if mk:
                return ev(INFO, "am_kill", "am_kill:" + mk.group(1), mk.group(1))
            return out
        ms = R_SKIP.search(msg)
        if ms and tag == "Choreographer":
            return ev(INFO, "frame_skip", "Choreographer skipped frames", frames=int(ms.group(1)))
        # ------------------------------------------------- noisy HAL error tags
        if special:
            if MEDIA_TAG.match(tag):
                cat = "media_error"
            elif CAM_TAG.match(tag):
                cat = "camera_error"
            elif AUDIO_TAG.match(tag):
                cat = "audio_error"
            elif SF_TAG.match(tag):
                cat = "display_error"
            else:
                cat = "ril_error"
            sev = WARN if R_FATALISH.search(msg) else INFO
            return ev(sev, cat, tag + ": " + norm(msg, 90), tag)
        return out


DROPBOX_CRIT = {"system_server_crash", "system_server_native_crash", "system_server_watchdog", "SYSTEM_RESTART"}
DROPBOX_ERR = {"system_app_crash", "system_app_native_crash", "system_app_anr", "system_server_anr", "SYSTEM_FSCK"}
DROPBOX_WARN = {"data_app_crash", "data_app_native_crash", "data_app_anr", "SYSTEM_TOMBSTONE"}


def dropbox_sev(tag):
    if tag in DROPBOX_CRIT:
        return CRIT
    if tag in DROPBOX_ERR:
        return ERR
    if tag in DROPBOX_WARN:
        return WARN
    return INFO
