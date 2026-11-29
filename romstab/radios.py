"""Radio state helpers (Wi-Fi, Bluetooth, mobile data, airplane, NFC) via shell commands."""
from __future__ import annotations

import re

from .adb import AdbError


def _setting(adb, ns, key):
    return adb.shell("settings get %s %s" % (ns, key), timeout=15).strip()


def wifi_enabled(adb):
    out = adb.shell("cmd wifi status 2>/dev/null", timeout=15)
    if "Wifi is enabled" in out:
        return True
    if "Wifi is disabled" in out:
        return False
    return _setting(adb, "global", "wifi_on") in ("1", "2")


def wifi_connected(adb):
    out = adb.shell("cmd wifi status 2>/dev/null", timeout=15)
    if "Wifi is connected to" in out:
        return True
    if "Wifi is not connected" in out or "Wifi is disabled" in out:
        return False
    out = adb.shell("dumpsys wifi 2>/dev/null | grep -m1 mNetworkInfo", timeout=20)
    return "state: CONNECTED" in out


def set_wifi(adb, on):
    adb.shell("svc wifi " + ("enable" if on else "disable"), timeout=20)


def bt_enabled(adb):
    return _setting(adb, "global", "bluetooth_on") == "1"


def set_bt(adb, on):
    verb = "enable" if on else "disable"
    out = adb.shell("cmd bluetooth_manager %s 2>&1" % verb, timeout=20)
    if re.search(r"(?i)unknown|not found|can't find|error|exception|usage", out):
        adb.shell("svc bluetooth %s" % verb, timeout=20)


def airplane_on(adb):
    return _setting(adb, "global", "airplane_mode_on") == "1"


def set_airplane(adb, on):
    out = adb.shell("cmd connectivity airplane-mode %s 2>&1" % ("enable" if on else "disable"), timeout=20)
    if re.search(r"(?i)unknown|error|exception|usage", out):
        adb.shell("settings put global airplane_mode_on %d; am broadcast -a android.intent.action.AIRPLANE_MODE --ez state %s"
                  % (1 if on else 0, "true" if on else "false"), timeout=20)


def sim_ready(adb):
    return bool(re.search(r"READY|LOADED", adb.getprop("gsm.sim.state")))


def data_enabled(adb):
    return _setting(adb, "global", "mobile_data") == "1"


def set_data(adb, on):
    adb.shell("svc data " + ("enable" if on else "disable"), timeout=20)


def data_connected(adb):
    out = adb.shell("dumpsys telephony.registry 2>/dev/null | grep -m1 mDataConnectionState", timeout=20)
    m = re.search(r"mDataConnectionState=(-?\d+)", out)
    return bool(m and m.group(1) == "2")


def in_service(adb):
    out = adb.shell("dumpsys telephony.registry 2>/dev/null | grep -m1 'mServiceState='", timeout=20)
    return bool(re.search(r"(?:mVoiceRegState|mDataRegState)=0", out))


def nfc_on(adb):
    out = adb.shell("dumpsys nfc 2>/dev/null | grep -m1 -i 'mState='", timeout=20)
    return bool(re.search(r"(?i)mState=on", out))


def set_nfc(adb, on):
    adb.shell("svc nfc " + ("enable" if on else "disable"), timeout=20)


def internet(adb):
    try:
        out = adb.shell("ping -c 1 -W 3 8.8.8.8 >/dev/null 2>&1 && echo OK || "
                        "(ping -c 1 -W 3 1.1.1.1 >/dev/null 2>&1 && echo OK)", timeout=20)
    except AdbError:
        return False
    return "OK" in out
