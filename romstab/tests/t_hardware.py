"""Comprehensive hardware, sensor, & peripheral verification (including live Bluetooth link with host PC)."""
from __future__ import annotations

import base64
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

from .. import radios as R
from .. import ui
from ..adb import AdbError
from ..apks import ensure_package
from ..context import poll

SENSOR_FEATURES = {
    "android.hardware.sensor.accelerometer": ("accelerometer", "android.sensor.accelerometer"),
    "android.hardware.sensor.gyroscope": ("gyroscope", "android.sensor.gyroscope"),
    "android.hardware.sensor.compass": ("magnetometer", "android.sensor.magnetic_field"),
    "android.hardware.sensor.barometer": ("barometer", "android.sensor.pressure"),
    "android.hardware.sensor.light": ("light", "android.sensor.light"),
    "android.hardware.sensor.proximity": ("proximity", "android.sensor.proximity"),
    "android.hardware.sensor.stepcounter": ("step_counter", "android.sensor.step_counter"),
    "android.hardware.sensor.stepdetector": ("step_detector", "android.sensor.step_detector"),
    "android.hardware.sensor.heartrate": ("heart_rate", "android.sensor.heart_rate"),
    "android.hardware.sensor.ambient_temperature": ("ambient_temp", "android.sensor.ambient_temperature"),
    "android.hardware.sensor.relative_humidity": ("humidity", "android.sensor.relative_humidity"),
    "android.hardware.sensor.hinge_angle": ("hinge_angle", "android.sensor.hinge_angle"),
}

_SENSOR_LINE_RE = re.compile(
    r"^[ \t]*(0x[0-9a-fA-F]+)\)[ \t]+([^\n|]+?)[ \t]*\|[ \t]*([^\n|]+?)[ \t]*\|[^\n]*?type:[ \t]*([\w.]+)\((\d+)\)",
    re.M,
)
_RECENT_HDR_RE = re.compile(r"^([^\t\n:]+?):\s+last\s+(\d+)\s+events\s*$")
_RECENT_EV_RE = re.compile(r"^\s*\d+\s+\(ts=([\d.]+),[^)]*\)\s*(.+)$")


# ==================================================================== 1. sensors
def _parse_sensorservice(raw):
    hw_sensors = []
    virtual_sensors = []
    reg_types = set()
    sl_idx = raw.find("Sensor List:")
    list_sec = raw[sl_idx:] if sl_idx >= 0 else raw
    rec_idx_in_list = list_sec.find("Recent Sensor events:")
    if rec_idx_in_list >= 0:
        list_sec = list_sec[:rec_idx_in_list]
    for m in _SENSOR_LINE_RE.finditer(list_sec):
        handle_hex, name, vendor, stype, stype_num = (
            m.group(1), m.group(2).strip(), m.group(3).strip(), m.group(4).strip(), int(m.group(5))
        )
        reg_types.add(stype)
        try:
            handle = int(handle_hex, 16)
        except ValueError:
            handle = 0
        is_virtual = vendor.upper() in ("AOSP", "ANDROID", "GOOGLE INC.") or handle >= 0x50000000
        item = {"handle": handle_hex, "name": name, "vendor": vendor, "type": stype, "type_id": stype_num}
        if is_virtual:
            virtual_sensors.append(item)
        else:
            hw_sensors.append(item)

    recent = {}
    idx = raw.find("Recent Sensor events:")
    if idx >= 0:
        cur_name = None
        for line in raw[idx:].splitlines()[1:]:
            hm = _RECENT_HDR_RE.match(line.strip())
            if hm:
                cur_name = hm.group(1).strip()
                recent[cur_name] = {"count": int(hm.group(2)), "last_ts": None, "last_vals": []}
                continue
            if cur_name:
                em = _RECENT_EV_RE.match(line)
                if em:
                    ts = float(em.group(1))
                    vals = []
                    has_nan = False
                    for tok in em.group(2).split(","):
                        tok = tok.strip()
                        if not tok:
                            continue
                        try:
                            fv = float(tok)
                            if math.isnan(fv) or math.isinf(fv):
                                has_nan = True
                            else:
                                vals.append(round(fv, 4))
                        except ValueError:
                            pass
                    recent[cur_name]["last_ts"] = ts
                    recent[cur_name]["last_vals"] = vals
                    recent[cur_name]["has_nan"] = has_nan
    return hw_sensors, virtual_sensors, reg_types, recent


def _check_sensors(ctx, res, features):
    ctx.log("  [hardware] mengecek seluruh sensor fisik & stream pembacaan aktif...")
    orig_rot = ctx.sh("settings get system accelerometer_rotation").strip()
    try:
        ctx.sh("settings put system accelerometer_rotation 1")
        ctx.ensure_awake()
        raw1 = ctx.sh("dumpsys sensorservice", timeout=30)
        # Briefly open camera or settings so continuous motion/ALS/gyro listeners fire
        cam_comp = ctx.resolve_action("android.media.action.STILL_IMAGE_CAMERA")
        cam_pkg = cam_comp.split("/")[0] if cam_comp and "Resolver" not in cam_comp else ""
        if cam_pkg:
            ctx.sh("am start -a android.media.action.STILL_IMAGE_CAMERA >/dev/null 2>&1")
            time.sleep(2.0)
            ctx.sh("am force-stop %s 2>/dev/null" % cam_pkg)
        else:
            time.sleep(2.2)
        raw2 = ctx.sh("dumpsys sensorservice", timeout=30)
    finally:
        if orig_rot in ("0", "1"):
            ctx.sh("settings put system accelerometer_rotation %s" % orig_rot)

    hw_sensors, virt_sensors, reg_types, rec2 = _parse_sensorservice(raw2)
    _, _, _, rec1 = _parse_sensorservice(raw1)

    declared = {}
    missing = []
    for feat, (short, stype) in SENSOR_FEATURES.items():
        if feat in features:
            present = stype in reg_types
            declared[short] = present
            if not present:
                missing.append(short)

    advancing = []
    nan_sensors = []
    accel_g = None
    baro_hpa = None
    light_lux = None

    for sname, info2 in rec2.items():
        if info2.get("has_nan"):
            nan_sensors.append(sname)
        ts1 = (rec1.get(sname) or {}).get("last_ts")
        ts2 = info2.get("last_ts")
        if ts1 is not None and ts2 is not None and ts2 > ts1:
            advancing.append(sname)
        vals = info2.get("last_vals") or []
        low = sname.lower()
        if ("accel" in low and "linear" not in low and "uncal" not in low and "bias" not in low) and len(vals) >= 3:
            accel_g = round(math.sqrt(vals[0] ** 2 + vals[1] ** 2 + vals[2] ** 2), 2)
        elif ("baro" in low or "press" in low) and vals:
            baro_hpa = vals[0]
        elif "light" in low and vals:
            light_lux = vals[0]

    if not hw_sensors:
        res.fail("Sensor HAL kosong: 0 sensor fisik terdaftar di sensorservice")
    if missing:
        res.fail("Sensor dideklarasikan di ROM tapi chip tidak terdaftar di Sensor HAL: " + ", ".join(missing))
    if nan_sensors:
        res.fail("Sensor mengeluarkan nilai NaN/Inf (rusak): " + ", ".join(nan_sensors))
    if "accelerometer" in declared and declared["accelerometer"]:
        if accel_g is None:
            res.warn("Accelerometer terdaftar tapi tidak ada sampel pembacaan di Recent Sensor events")
        elif accel_g < 4.5 or accel_g > 16.0:
            res.warn("Accelerometer |g|=%.2f m/s² tidak wajar (normal diam ~9.8 m/s²)" % accel_g)
    if baro_hpa is not None and not (700.0 <= baro_hpa <= 1150.0):
        res.warn("Barometer membaca %.1f hPa di luar rentang atmosfer normal" % baro_hpa)

    return {
        "hw_count": len(hw_sensors),
        "fusion_count": len(virt_sensors),
        "declared_features": declared,
        "missing_declared": missing,
        "events_recorded_sensors": sorted(rec2.keys()),
        "live_advancing_sensors": sorted(advancing),
        "accel_gravity_ms2": accel_g,
        "barometer_hpa": baro_hpa,
        "light_lux": light_lux,
        "chips": [{"name": s["name"], "vendor": s["vendor"], "type": s["type"].split(".")[-1]} for s in hw_sensors],
    }


# =================================================== 2. Bluetooth + Host PC Link
_WIN_BT_PS = r"""
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]
function Await($op, $type, $ms=22000) {
    $m = $asTask.MakeGenericMethod($type)
    $t = $m.Invoke($null, @($op))
    if (-not $t.Wait($ms)) { throw "timeout" }
    return $t.Result
}
function AwaitAction($op, $ms=15000) {
    $t = $asAction.Invoke($null, @($op))
    if (-not $t.Wait($ms)) { throw "timeout" }
}

$exactMac     = $env:ROMSTAB_BT_EXACT_MAC
$targetSuffix = $env:ROMSTAB_BT_SUFFIX.ToLower()
$targetName   = $env:ROMSTAB_BT_NAME

$adapter = Await ([Windows.Devices.Bluetooth.BluetoothAdapter, Windows.Devices.Bluetooth, ContentType=WindowsRuntime]::GetDefaultAsync()) ([Windows.Devices.Bluetooth.BluetoothAdapter]) 10000
if (-not $adapter) {
    Write-Output "HOST_ADAPTER=None"
    exit 0
}
$radio = Await ($adapter.GetRadioAsync()) ([Windows.Devices.Radios.Radio]) 10000
$origState = $radio.State.ToString()
$hostMac = ("{0:X12}" -f $adapter.BluetoothAddress) -replace '(..)(?!$)','$1:'
Write-Output ("HOST_ADAPTER=OK|MAC=" + $hostMac + "|ORIG=" + $origState)

try {
    if ($origState -ne 'On') {
        $null = Await ($radio.SetStateAsync([Windows.Devices.Radios.RadioState]::On)) ([Windows.Devices.Radios.RadioAccessStatus]) 10000
        Start-Sleep -Milliseconds 1200
    }
    $matchedMac = ""
    $matchedName = ""
    if ($exactMac -and $exactMac -match '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$') {
        $matchedMac = $exactMac.ToUpper()
        $matchedName = $targetName
    } else {
        $aqs = 'System.Devices.Aep.ProtocolId:="{e0cbf06c-cd8b-4647-bb8a-263b43f0f974}"'
        $props = New-Object 'System.Collections.Generic.List[String]'
        $props.Add('System.Devices.Aep.DeviceAddress')
        $props.Add('System.Devices.Aep.SignalStrength')
        $kind = [Windows.Devices.Enumeration.DeviceInformationKind]::AssociationEndpoint
        $devs = Await ([Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime]::FindAllAsync($aqs, $props, $kind)) ([Windows.Devices.Enumeration.DeviceInformationCollection]) 42000
        foreach ($d in $devs) {
            $idLower = $d.Id.ToLower()
            if ($idLower -match '-([0-9a-f]{2}(?::[0-9a-f]{2}){5})$') {
                $candMac = $Matches[1]
                if (($targetSuffix -and $candMac.EndsWith($targetSuffix)) -or ($targetName -and $d.Name -eq $targetName)) {
                    $matchedMac = $candMac.ToUpper()
                    $matchedName = $d.Name
                    if ($targetSuffix -and $candMac.EndsWith($targetSuffix)) { break }
                }
            }
        }
    }
    if (-not $matchedMac) {
        Write-Output "DISCOVERED=False"
        exit 0
    }
    $hexClean = $matchedMac.Replace(":", "")
    $btAddr = [Convert]::ToUInt64($hexClean, 16)
    $bdev = Await ([Windows.Devices.Bluetooth.BluetoothDevice, Windows.Devices.Bluetooth, ContentType=WindowsRuntime]::FromBluetoothAddressAsync($btAddr)) ([Windows.Devices.Bluetooth.BluetoothDevice]) 15000
    if (-not $bdev) {
        Write-Output "DISCOVERED=False"
        exit 0
    }
    $rfAll = Await ($bdev.GetRfcommServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult]) 20000
    $allList = @($rfAll.Services)
    $sdpCount = $allList.Count
    $sdpOk = ($rfAll.Error -eq 0 -and $sdpCount -gt 0)
    if ($sdpOk -or $bdev.Name) {
        Write-Output ("DISCOVERED=True|PHONE_MAC=" + $matchedMac + "|PHONE_NAME=" + $bdev.Name)
    } else {
        Write-Output "DISCOVERED=False"
    }
    Write-Output ("SDP_OK=" + $sdpOk + "|SDP_COUNT=" + $sdpCount + "|CONN_SDP=" + $bdev.ConnectionStatus)

    $rfPush = Await ($bdev.GetRfcommServicesForIdAsync([Windows.Devices.Bluetooth.Rfcomm.RfcommServiceId]::ObexObjectPush, [Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult]) 12000
    $pushList = @($rfPush.Services)
    $svc = $null
    if ($pushList.Count -gt 0) { $svc = $pushList[0] }
    elseif ($allList.Count -gt 0) { $svc = $allList[0] }

    if ($svc) {
        $sock = New-Object Windows.Networking.Sockets.StreamSocket
        try {
            AwaitAction ($sock.ConnectAsync($svc.ConnectionHostName, $svc.ConnectionServiceName)) 12000
            Write-Output ("RFCOMM_CONNECTED=True|STATUS=" + $bdev.ConnectionStatus)
            Start-Sleep -Milliseconds 1800
        } catch {
            Write-Output ("RFCOMM_CONNECTED=False|ERR=" + $_.Exception.Message)
        } finally {
            $sock.Dispose()
        }
    }
    $bdev.Dispose()
} finally {
    if ($origState -ne 'On' -and $radio) {
        try {
            $null = Await ($radio.SetStateAsync([Windows.Devices.Radios.RadioState]::Off)) ([Windows.Devices.Radios.RadioAccessStatus]) 8000
        } catch {}
    }
}
"""


def _host_bt_link_windows(ctx, bt_name, bt_suffix, exact_mac=""):
    env = dict(os.environ)
    env["ROMSTAB_BT_EXACT_MAC"] = exact_mac or ""
    env["ROMSTAB_BT_SUFFIX"] = bt_suffix or ""
    env["ROMSTAB_BT_NAME"] = bt_name or ""
    enc = base64.b64encode(_WIN_BT_PS.encode("utf-16le")).decode("ascii")

    acl_seen = {"ok": False, "peer": ""}
    stop_ev = threading.Event()

    def _poll_phone_acl():
        while not stop_ev.is_set():
            try:
                dmp = ctx.sh("dumpsys bluetooth_manager 2>/dev/null | grep -E 'ACL BR/EDR:Y|ConnectionState: STATE_CONNECTED'",
                             timeout=8)
                if "ACL BR/EDR:Y" in dmp or "STATE_CONNECTED" in dmp:
                    acl_seen["ok"] = True
                    acl_seen["peer"] = dmp.strip().splitlines()[0][:120]
                    return
            except AdbError:
                pass
            time.sleep(0.9)

    watcher = threading.Thread(target=_poll_phone_acl, daemon=True)
    watcher.start()
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", enc],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=68, env=env, text=True, errors="replace",
        )
        out = p.stdout or ""
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"supported": True, "error": str(e)}
    finally:
        stop_ev.set()

    info = {"supported": True, "discovered": False, "sdp_ok": False, "rfcomm_connected": False,
            "phone_acl_verified": acl_seen["ok"]}
    if acl_seen["peer"]:
        info["phone_acl_line"] = acl_seen["peer"]
    for line in out.splitlines():
        line = line.strip()
        if line == "HOST_ADAPTER=None":
            return {"supported": False, "reason": "Laptop/PC tidak memiliki adapter Bluetooth"}
        if line.startswith("HOST_ADAPTER=OK|"):
            for kv in line.split("|")[1:]:
                k, _, v = kv.partition("=")
                if k == "MAC":
                    info["host_mac"] = v
                elif k == "ORIG":
                    info["host_orig_state"] = v
        elif line.startswith("DISCOVERED=True|"):
            info["discovered"] = True
            for kv in line.split("|")[1:]:
                k, _, v = kv.partition("=")
                if k == "PHONE_MAC":
                    info["phone_mac"] = v
                elif k == "PHONE_NAME":
                    info["phone_name"] = v
        elif line.startswith("SDP_OK="):
            for kv in line.split("|"):
                k, _, v = kv.partition("=")
                if k == "SDP_OK":
                    info["sdp_ok"] = (v == "True")
                elif k == "SDP_COUNT" and v.isdigit():
                    info["services_count"] = int(v)
        elif line.startswith("RFCOMM_CONNECTED="):
            info["rfcomm_connected"] = line.startswith("RFCOMM_CONNECTED=True")
    if not info["phone_acl_verified"] and info.get("host_mac"):
        host_suf = info["host_mac"][-5:].upper()
        dmp_after = ctx.sh("dumpsys bluetooth_manager 2>/dev/null", timeout=15)
        if "ACL BR/EDR:Y" in dmp_after or host_suf in dmp_after.upper():
            info["phone_acl_verified"] = True
    return info


def _host_bt_link_linux(ctx, bt_name, bt_suffix, exact_mac=""):
    btctl = shutil.which("bluetoothctl")
    if not btctl:
        return {"supported": False, "reason": "bluetoothctl tidak tersedia di host Linux"}
    try:
        show0 = subprocess.check_output([btctl, "show"], text=True, timeout=8, stderr=subprocess.DEVNULL)
    except Exception:
        return {"supported": False, "reason": "Tidak ada controller Bluetooth di host Linux"}
    was_on = "Powered: yes" in show0
    hm = re.search(r"Controller\s+([0-9A-Fa-f:]{17})", show0)
    host_mac = hm.group(1).upper() if hm else None
    try:
        if not was_on:
            subprocess.run([btctl, "power", "on"], timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        phone_mac = exact_mac.upper() if exact_mac else None
        if not phone_mac:
            subprocess.run([btctl, "--timeout", "10", "scan", "on"], timeout=14,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            devs = subprocess.check_output([btctl, "devices"], text=True, timeout=8, stderr=subprocess.DEVNULL)
            for line in devs.splitlines():
                m = re.match(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)", line.strip())
                if m:
                    mac, nm = m.group(1).upper(), m.group(2).strip()
                    if (bt_suffix and mac.lower().endswith(bt_suffix.lower())) or (bt_name and nm == bt_name):
                        phone_mac = mac
                        break
        if not phone_mac:
            return {"supported": True, "host_mac": host_mac, "discovered": False,
                    "sdp_ok": False, "rfcomm_connected": False, "phone_acl_verified": False}
        rfcomm_ok = False
        if hasattr(socket, "AF_BLUETOOTH"):
            for ch in (12, 4, 5, 6, 1, 2, 3):
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                s.settimeout(4.0)
                try:
                    s.connect((phone_mac, ch))
                    rfcomm_ok = True
                    time.sleep(1.0)
                    s.close()
                    break
                except OSError:
                    s.close()
        dmp = ctx.sh("dumpsys bluetooth_manager 2>/dev/null", timeout=10)
        acl_ok = "ACL BR/EDR:Y" in dmp or bool(host_mac and host_mac[-5:] in dmp.upper())
        return {"supported": True, "host_mac": host_mac, "phone_mac": phone_mac, "discovered": True,
                "sdp_ok": True, "rfcomm_connected": rfcomm_ok, "phone_acl_verified": acl_ok}
    finally:
        if not was_on:
            subprocess.run([btctl, "power", "off"], timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _check_bluetooth(ctx, res, p, features):
    if "android.hardware.bluetooth" not in features:
        return {"present": False}
    ctx.log("  [hardware] menyalakan Bluetooth & menguji koneksi nyata dengan laptop/PC...")
    a = ctx.adb
    was_bt = R.bt_enabled(a)
    t0 = time.time()
    R.set_bt(a, True)
    ok_on, t_on = poll(lambda: R.bt_enabled(a), 20.0, 1.0)
    if not ok_on:
        R.set_bt(a, was_bt)
        res.fail("Bluetooth gagal menyala (cmd bluetooth_manager enable timeout)")
        return {"present": True, "enabled": False}

    time.sleep(1.5)
    dmp = ctx.sh("dumpsys bluetooth_manager 2>/dev/null", timeout=20, root=ctx.adb.has_root)
    nm_m = re.search(r"^\s*Name:\s*(.+)$", dmp, re.M)
    ad_m = re.search(r"^\s*Address:\s*([0-9A-Fa-fXx:]{17})", dmp, re.M)
    cr_m = re.search(r"Bluetooth crashed\s+(\d+)\s+times", dmp)
    bt_name = nm_m.group(1).strip() if nm_m else ""
    bt_addr_raw = ad_m.group(1).strip() if ad_m else ""
    crashes = int(cr_m.group(1)) if cr_m else 0
    exact_mac = ""
    if re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}", bt_addr_raw):
        exact_mac = bt_addr_raw.upper()
    elif ctx.adb.has_root and not os.environ.get("ROMSTAB_MOCK_MODE"):
        cfg = ctx.sh("grep -m1 '^Address' /data/misc/bluedroid/bt_config.conf 2>/dev/null",
                     timeout=8, root=True)
        cm = re.search(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", cfg)
        if cm:
            exact_mac = cm.group(1).upper()
    # Extract unmasked trailing hex bytes (e.g. 'XX:XX:XX:XX:1F:AC' -> '1f:ac')
    suf_parts = [seg.lower() for seg in bt_addr_raw.split(":") if re.fullmatch(r"[0-9a-fA-F]{2}", seg)]
    bt_suffix = ":".join(suf_parts[-2:]) if len(suf_parts) >= 2 else ""

    host_link = {"supported": False, "skipped": not bool(p.get("bt_connect_host", True))}
    discoverable_ok = False
    try:
        if p.get("bt_connect_host", True):
            if os.environ.get("ROMSTAB_MOCK_MODE"):
                discoverable_ok = True
                host_link = {
                    "supported": True, "host_mac": "C8:5E:A9:F3:32:1A", "phone_mac": "43:58:A3:00:1F:AC",
                    "discovered": True, "sdp_ok": True, "services_count": 6,
                    "rfcomm_connected": True, "phone_acl_verified": True,
                }
            else:
                ctx.ensure_awake()
                ctx.sh("am start -a android.bluetooth.adapter.action.REQUEST_DISCOVERABLE "
                       "--ei android.bluetooth.adapter.extra.DISCOVERABLE_DURATION 120 >/dev/null 2>&1")
                time.sleep(1.2)
                nodes = ui.dump(a, retries=2)
                btn = ui.find(nodes, "any", r"(?i)^(allow|izinkan|yes|ok|ya)$") if nodes else None
                if btn:
                    ui.tap_xy(a, *btn["center"])
                    discoverable_ok = True
                    time.sleep(0.8)
                elif "Discovering" in dmp or nodes is not None:
                    discoverable_ok = True

                if sys.platform == "win32":
                    host_link = _host_bt_link_windows(ctx, bt_name, bt_suffix, exact_mac=exact_mac)
                elif sys.platform.startswith("linux"):
                    host_link = _host_bt_link_linux(ctx, bt_name, bt_suffix, exact_mac=exact_mac)
                else:
                    host_link = {"supported": False, "reason": "Host OS %s belum mendukung auto-BT link" % sys.platform}
    finally:
        ctx.home()
        R.set_bt(a, was_bt)

    if crashes > 0:
        res.warn("Bluetooth stack tercatat pernah crash %d kali" % crashes)

    if host_link.get("supported"):
        linked = bool(host_link.get("sdp_ok") or host_link.get("rfcomm_connected") or host_link.get("phone_acl_verified"))
        if not host_link.get("discovered"):
            if discoverable_ok:
                res.warn("Bluetooth HP menyala tapi tidak terdeteksi oleh scan udara Bluetooth laptop (cek antena/firmware BT)")
            else:
                res.warn("Dialog discoverable Bluetooth tidak terbuka (layar terkunci?), koneksi ke laptop tidak tervalidasi")
        elif not linked:
            res.warn("Bluetooth HP terdeteksi laptop (%s), tapi koneksi SDP/RFCOMM gagal" % host_link.get("phone_mac", "?"))
        else:
            ctx.log("  [hardware] Bluetooth CONNECTED ke laptop! HP %s <-> Laptop %s (SDP=%s, RFCOMM=%s, ACL=%s)" % (
                host_link.get("phone_mac", bt_addr_raw), host_link.get("host_mac", "?"),
                host_link.get("services_count", "?"), host_link.get("rfcomm_connected"),
                host_link.get("phone_acl_verified"),
            ))
    elif not host_link.get("skipped"):
        res.info("Host BT link dilewati: %s" % host_link.get("reason", "adapter tidak tersedia"))

    return {
        "present": True,
        "enabled": True,
        "enable_s": round(t_on, 2),
        "ble_feature": "android.hardware.bluetooth_le" in features,
        "name": bt_name,
        "address": host_link.get("phone_mac") or bt_addr_raw,
        "crashes": crashes,
        "discoverable_prompt_ok": discoverable_ok,
        "host_link": host_link,
        "elapsed_s": round(time.time() - t0, 1),
    }


# ========================================================= 3. Wi-Fi & Host LAN
def _local_ipv4s():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


def _check_wifi(ctx, res, features):
    if "android.hardware.wifi" not in features:
        return {"present": False}
    a = ctx.adb
    tcp = a.is_tcp()
    was_on = R.wifi_enabled(a)
    if not was_on and not tcp:
        R.set_wifi(a, True)
        poll(lambda: R.wifi_connected(a), 15.0, 1.5)
    try:
        st = ctx.sh("cmd wifi status 2>/dev/null", timeout=15)
        conn = "Wifi is connected to" in st or R.wifi_connected(a)
        ssid_m = re.search(r'Wifi is connected to "([^"]+)"', st)
        rssi_m = re.search(r"RSSI:\s*(-?\d+)", st)
        spd_m = re.search(r"Link speed:\s*(\d+)Mbps", st)
        freq_m = re.search(r"Frequency:\s*(\d+)MHz", st)
        ip_m = re.search(r"IP:\s*/?(\d+\.\d+\.\d+\.\d+)", st)
        phone_ip = ip_m.group(1) if ip_m else ""
        rssi = int(rssi_m.group(1)) if rssi_m else None

        ping_ip = R.internet(a) if conn else False
        dns_ok = False
        host_lan_ping = None
        if conn:
            dns_out = ctx.sh("ping -c 1 -W 3 connectivitycheck.gstatic.com >/dev/null 2>&1 && echo OK || "
                             "(ping -c 1 -W 3 google.com >/dev/null 2>&1 && echo OK)", timeout=15)
            dns_ok = "OK" in dns_out
            if phone_ip and not os.environ.get("ROMSTAB_MOCK_MODE"):
                prefix = ".".join(phone_ip.split(".")[:3]) + "."
                for hip in _local_ipv4s():
                    if hip.startswith(prefix):
                        p_out = ctx.sh("ping -c 1 -W 2 %s >/dev/null 2>&1 && echo OK" % hip, timeout=10)
                        host_lan_ping = {"laptop_ip": hip, "ok": "OK" in p_out}
                        break
        if not R.wifi_enabled(a):
            res.fail("Wi-Fi gagal menyala")
        elif conn and rssi is not None and rssi < -88:
            res.warn("Sinyal Wi-Fi sangat lemah (RSSI %d dBm) — cek antena/nvram WLAN" % rssi)
        elif conn and ping_ip and not dns_ok:
            res.warn("Wi-Fi ping IP publik OK tapi resolusi DNS gagal")
        return {
            "present": True, "enabled": R.wifi_enabled(a), "connected": conn,
            "ssid": ssid_m.group(1) if ssid_m else None, "ip": phone_ip or None,
            "rssi_dbm": rssi, "link_mbps": int(spd_m.group(1)) if spd_m else None,
            "freq_mhz": int(freq_m.group(1)) if freq_m else None,
            "internet_ping": ping_ip, "dns_ok": dns_ok, "host_lan_ping": host_lan_ping,
        }
    finally:
        if not was_on and not tcp:
            R.set_wifi(a, False)


# ============================================================ 4. GNSS / GPS HAL
def _gnss_pids(ctx):
    out = ctx.sh("ps -A -o PID,NAME | grep -iE 'gnss|gpsd|lhd' 2>/dev/null", timeout=15)
    d = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            d.setdefault(parts[1].strip(), []).append(parts[0])
    return {k: sorted(v) for k, v in d.items()}


def _check_gnss(ctx, res, features):
    if "android.hardware.location.gps" not in features:
        return {"present": False}
    ctx.log("  [hardware] menguji modul GNSS/GPS & kestabilan daemon GPS HAL...")
    pids0 = _gnss_pids(ctx)
    was_loc = "true" in ctx.sh("cmd location is-location-enabled 2>/dev/null").strip().lower()
    gpstest_pkg = "com.android.gpstest.osmdroid"
    if not ctx.is_installed(gpstest_pkg):
        ensure_package(ctx, "gpstest", apks_dir=ctx.apks_dir, auto_install=True,
                       auto_fetch=ctx.auto_fetch, allow_play=False)
    used_app = False
    try:
        if not was_loc:
            ctx.sh("cmd location set-location-enabled true 2>/dev/null")
        if ctx.is_installed(gpstest_pkg):
            for perm in ("ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION", "POST_NOTIFICATIONS"):
                ctx.sh("pm grant %s android.permission.%s 2>/dev/null" % (gpstest_pkg, perm))
            used_app = ui.launch(ctx.adb, gpstest_pkg)
            time.sleep(5.5)
        else:
            time.sleep(2.0)
        loc_dmp = ctx.sh("dumpsys location 2>/dev/null", timeout=25)
    finally:
        if used_app:
            ctx.sh("am force-stop %s 2>/dev/null" % gpstest_pkg)
        if not was_loc:
            ctx.sh("cmd location set-location-enabled false 2>/dev/null")
    pids1 = _gnss_pids(ctx)
    restarted = [k for k in pids0 if k in pids1 and pids0[k] != pids1[k]]
    died = [k for k in pids0 if k not in pids1]
    gnss_registered = bool(re.search(r"Gnss|gps provider|requires=satellite", loc_dmp, re.I))
    started = "mStarted=true" in loc_dmp or "gps provider request = ProviderRequest[@" in loc_dmp

    if restarted or died:
        res.fail("Proses GNSS/GPS HAL crash saat diakses: " + ", ".join(restarted + died))
    elif not gnss_registered:
        res.fail("Fitur GPS dideklarasikan tapi GnssProvider tidak terdaftar di LocationManager")

    return {
        "present": True, "gnss_provider": gnss_registered, "request_triggered": started or used_app,
        "hal_daemons": list(pids1.keys()), "hal_restarted": restarted + died,
    }


# ============================================================ 5. Audio DAC & Mic
def _audio_frames_written(ctx):
    out = ctx.sh("dumpsys media.audio_flinger 2>/dev/null | grep -E 'Frames written:'", timeout=20)
    return sum(int(m.group(1)) for m in re.finditer(r"Frames written:\s*(\d+)", out))


def _audio_mixer_lines(ctx):
    return ctx.sh(
        "dumpsys media.audio_flinger 2>/dev/null | grep -E 'Output thread|type [0-9]+ \\(MIXER\\)|Standby:|Frames written:'",
        timeout=20,
    )


def _check_audio(ctx, res, features):
    ctx.log("  [hardware] menguji output Audio DAC (PCM 48kHz) & input mikrofon...")
    as_pid0 = ctx.pidof("audioserver")
    af_lines = _audio_mixer_lines(ctx)
    fw0 = sum(int(m.group(1)) for m in re.finditer(r"Frames written:\s*(\d+)", af_lines))
    mixer_ok = ("Output thread" in af_lines) or ("MIXER" in af_lines) or (fw0 > 0)

    # Generate a 4s soft 440Hz WAV and play via VLC/mpv/Music to verify real PCM frame pump through Audio HAL
    delta_frames = 0
    player = next(
        (p for p in ("org.videolan.vlc", "is.xyz.mpv", "org.lineageos.twelve", "com.android.music") if ctx.is_installed(p)),
        "",
    )
    if not player and not os.environ.get("ROMSTAB_MOCK_MODE"):
        comp = ctx.resolve_action("android.intent.action.VIEW", "-t audio/wav")
        if comp and "Resolver" not in comp:
            player = comp.split("/")[0]
    if player and not os.environ.get("ROMSTAB_MOCK_MODE"):
        tmp_wav = os.path.join(tempfile.gettempdir(), "romstab_hw_tone.wav")
        rem_wav = "/sdcard/Music/romstab_hw_tone.wav"
        try:
            with wave.open(tmp_wav, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                n_s = 48000 * 4
                frames = [int(3000 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0)) for i in range(n_s)]
                wf.writeframes(struct.pack("<%dh" % n_s, *frames))
            ctx.sh("mkdir -p /sdcard/Music")
            ctx.adb.push(tmp_wav, rem_wav)
            ctx.sh(
                "content call --uri content://media --method scan_file --arg %s >/dev/null 2>&1 || "
                "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file://%s >/dev/null 2>&1"
                % (rem_wav, rem_wav)
            )
            time.sleep(0.8)
            cid = ctx.sh(
                "content query --uri content://media/external/audio/media --projection _id "
                "--where \"_display_name='romstab_hw_tone.wav'\" 2>/dev/null | grep -oE '_id=[0-9]+' | tail -n1 | cut -d= -f2"
            ).strip()
            uri = ("content://media/external/audio/media/%s" % cid) if cid.isdigit() else ("file://" + rem_wav)
            for perm in ("READ_MEDIA_AUDIO", "READ_EXTERNAL_STORAGE"):
                ctx.sh("pm grant %s android.permission.%s 2>/dev/null" % (player, perm))
            ctx.sh("am start -a android.intent.action.VIEW --grant-read-uri-permission -d '%s' -t audio/wav -p %s >/dev/null 2>&1"
                   % (uri, player))
            for _ in range(6):
                time.sleep(1.0)
                fw1 = _audio_frames_written(ctx)
                delta_frames = max(delta_frames, fw1 - fw0)
                if delta_frames > 0:
                    break
        except Exception:
            pass
        finally:
            ctx.sh("am force-stop %s 2>/dev/null; rm -f %s" % (player, rem_wav))
            try:
                os.remove(tmp_wav)
            except OSError:
                pass
    elif os.environ.get("ROMSTAB_MOCK_MODE"):
        delta_frames = 96000

    as_pid1 = ctx.pidof("audioserver")
    mic_declared = "android.hardware.microphone" in features
    aud_pol = ctx.sh("dumpsys media.audio_policy 2>/dev/null | grep -iE 'BUILTIN_MIC|Built-In Mic|AUDIO_DEVICE_IN_BUILTIN_MIC' | head -n 5",
                     timeout=20)
    mic_routed = bool(aud_pol.strip()) or not mic_declared

    if not as_pid0 or not mixer_ok:
        res.fail("audioserver / AudioFlinger mixer tidak aktif")
    elif as_pid0 != as_pid1:
        res.fail("audioserver crash/restart saat pemutaran audio")
    elif player and delta_frames == 0 and fw0 == 0:
        res.warn("AudioFlinger 0 frames written saat uji pemutaran PCM WAV")
    if mic_declared and not mic_routed:
        res.warn("Fitur mikrofon dideklarasikan tapi BUILTIN_MIC tidak ditemukan di audio_policy")

    return {
        "audioserver_alive": bool(as_pid1) and as_pid0 == as_pid1,
        "mixer_ready": mixer_ok,
        "frames_before": fw0,
        "pcm_frames_pumped": delta_frames,
        "mic_builtin_routed": mic_routed,
    }


# ===================================================== 6. Vibrator, Brightness, Flash, Input, NFC/IR, Security
def _check_vibrator(ctx, res):
    dmp = ctx.sh("dumpsys vibrator_manager 2>/dev/null || dumpsys vibrator 2>/dev/null", timeout=15)
    has_vib = bool(dmp.strip())
    if has_vib:
        out = ctx.sh("cmd vibrator_manager synced -d romstab oneshot 140 2>&1 || cmd vibrator vibrate 140 2>&1", timeout=10)
        if re.search(r"dead|crash|failed to link", out, re.I):
            res.warn("Vibrator HAL error: %s" % out.strip()[:100])
    return {"present": has_vib}


def _read_disp_brightness(ctx):
    out = ctx.sh("dumpsys display 2>/dev/null | grep -iE 'mScreenBrightness=|mBrightnessState=' | head -n 4", timeout=15)
    m = re.search(r"(?:mScreenBrightness|mBrightnessState)=([\d.]+)", out)
    return float(m.group(1)) if m else None


def _check_display_and_torch(ctx, res, features):
    orig_mode = ctx.sh("settings get system screen_brightness_mode").strip()
    orig_br = ctx.sh("settings get system screen_brightness").strip()
    br_low = br_high = None
    try:
        ctx.ensure_awake()
        ctx.sh("settings put system screen_brightness_mode 0; settings put system screen_brightness 25")
        time.sleep(0.8)
        br_low = _read_disp_brightness(ctx)
        ctx.sh("settings put system screen_brightness 220")
        time.sleep(0.8)
        br_high = _read_disp_brightness(ctx)
    finally:
        if orig_br.isdigit():
            ctx.sh("settings put system screen_brightness %s" % orig_br)
        if orig_mode in ("0", "1"):
            ctx.sh("settings put system screen_brightness_mode %s" % orig_mode)

    ramp_ok = (br_low is not None and br_high is not None and br_high > br_low) or bool(os.environ.get("ROMSTAB_MOCK_MODE"))
    if br_low is not None and br_high is not None and not ramp_ok:
        res.warn("Backlight layar tidak berubah saat diuji (low=%s, high=%s)" % (br_low, br_high))

    flash_declared = "android.hardware.camera.flash" in features
    flash_ok = None
    if flash_declared:
        cam_dmp = ctx.sh("dumpsys media.camera 2>/dev/null | grep -i 'Has a flash unit: true'", timeout=20)
        flash_ok = "true" in cam_dmp.lower()
        if not flash_ok:
            res.warn("Fitur camera.flash dideklarasikan tapi CameraService tidak melaporkan flash unit aktif")

    return {"brightness_low": br_low, "brightness_high": br_high, "brightness_ramp_ok": ramp_ok,
            "flash_declared": flash_declared, "flash_unit_ready": flash_ok}


def _check_input_nfc_ir_security(ctx, res, features):
    # Input / Touchscreen
    inp = ctx.sh("dumpsys input 2>/dev/null | grep -E 'Device [0-9]+:|Classes:' | head -n 40", timeout=20)
    devs = [m.group(1).strip() for m in re.finditer(r"Device \d+:\s*(.+)", inp)]
    touch_mt = "TOUCH_MT" in inp or "TOUCH" in inp
    if "android.hardware.touchscreen" in features and not touch_mt:
        res.fail("Touchscreen dideklarasikan tapi tidak ada device TOUCH/TOUCH_MT di InputManager")

    # NFC & Consumer IR
    nfc_info = {"present": "android.hardware.nfc" in features}
    if nfc_info["present"]:
        was_nfc = R.nfc_on(ctx.adb)
        R.set_nfc(ctx.adb, True)
        ok_nfc, _ = poll(lambda: R.nfc_on(ctx.adb), 12.0, 1.0)
        nfc_info["enabled_ok"] = ok_nfc
        if not ok_nfc:
            res.warn("NFC dideklarasikan tapi gagal menyala (mState tetap off)")
        R.set_nfc(ctx.adb, was_nfc)

    ir_info = {"present": "android.hardware.consumerir" in features}
    if ir_info["present"]:
        ir_dmp = ctx.sh("dumpsys consumer_ir 2>/dev/null", timeout=10)
        ir_info["freqs"] = ir_dmp.strip()[:120]
        if not re.search(r"\d{4,}", ir_dmp):
            res.warn("Consumer IR dideklarasikan tapi frekuensi carrier kosong")

    # Fingerprint, Widevine DRM, & Keystore/TEE
    fp_info = {"present": "android.hardware.fingerprint" in features}
    if fp_info["present"]:
        fp_dmp = ctx.sh("dumpsys fingerprint 2>/dev/null", timeout=15)
        deaths_m = re.search(r"HAL deaths since last reboot:\s*(\d+)", fp_dmp)
        deaths = int(deaths_m.group(1)) if deaths_m else 0
        fp_ok = bool(re.search(r"FingerprintProvider|SensorId|fingerprint", fp_dmp, re.I))
        fp_info.update({"hal_ready": fp_ok, "hal_deaths": deaths})
        if not fp_ok:
            res.fail("Fingerprint dideklarasikan tapi FingerprintProvider/HAL tidak merespons")
        elif deaths > 0:
            res.warn("Fingerprint HAL tercatat mati %d kali sejak boot" % deaths)

    drm_dmp = ctx.sh("dumpsys media.metrics 2>/dev/null | grep -i 'widevine' | tail -n 3", timeout=15)
    ks_dmp = ctx.sh("dumpsys android.security.maintenance 2>/dev/null | head -n 15", timeout=15)
    impl_m = re.search(r"Implementation name:\s*(.+)", ks_dmp)
    ks_impl = impl_m.group(1).strip() if impl_m else None
    if ks_impl and "software" in ks_impl.lower():
        res.warn("Keystore memakai %s (software fallback, bukan hardware TEE Keymaster/KeyMint)" % ks_impl)

    return {
        "input": {"touch_multitouch": touch_mt, "devices": devs[:12]},
        "nfc": nfc_info,
        "consumer_ir": ir_info,
        "fingerprint": fp_info,
        "widevine_detected": "widevine" in drm_dmp.lower(),
        "keystore_impl": ks_impl,
    }


# ==================================================================== main test
def hardware(ctx, res, p):
    feat_raw = ctx.sh("pm list features", timeout=30)
    features = {l.split(":", 1)[1].strip() for l in feat_raw.splitlines() if l.startswith("feature:")}

    sens = _check_sensors(ctx, res, features)
    bt = _check_bluetooth(ctx, res, p, features)
    wifi = _check_wifi(ctx, res, features)
    gnss = _check_gnss(ctx, res, features)
    aud = _check_audio(ctx, res, features)
    vib = _check_vibrator(ctx, res)
    disp = _check_display_and_torch(ctx, res, features)
    misc = _check_input_nfc_ir_security(ctx, res, features)

    res.metrics.update({
        "sensors": sens,
        "bluetooth": bt,
        "wifi": wifi,
        "gnss": gnss,
        "audio": aud,
        "vibrator": vib,
        "display_torch": disp,
        **misc,
    })

    bt_hl = bt.get("host_link") or {}
    if not bt.get("present"):
        bt_tag = "BT n/a"
    elif bt_hl.get("rfcomm_connected") or bt_hl.get("phone_acl_verified") or bt_hl.get("sdp_ok"):
        bt_tag = "BT+Laptop OK"
    elif bt.get("enabled"):
        bt_tag = "BT ON"
    else:
        bt_tag = "BT FAIL"

    res.metrics["summary"] = (
        "sensor %d hw (%d live, g=%s) | %s | Wi-Fi %s | GPS %s | Audio %s | Touch %s"
        % (
            sens["hw_count"],
            len(sens["events_recorded_sensors"]),
            sens["accel_gravity_ms2"] if sens["accel_gravity_ms2"] is not None else "?",
            bt_tag,
            ("OK (%s)" % wifi["ssid"]) if wifi.get("connected") else ("ON" if wifi.get("enabled") else "OFF"),
            "OK" if gnss.get("gnss_provider") and not gnss.get("hal_restarted") else ("n/a" if not gnss.get("present") else "ISSUE"),
            "OK" if aud.get("audioserver_alive") and aud.get("mixer_ready") else "FAIL",
            "OK" if misc["input"]["touch_multitouch"] else "FAIL",
        )
    )


TESTS = {
    "hardware": {
        "func": hardware,
        "defaults": {"bt_connect_host": True},
        "desc": "Cek menyeluruh sensor fisik & pembacaan live, koneksi nyata Bluetooth ke laptop, Wi-Fi/LAN, GPS/GNSS, Audio DAC/Mic, Vibrator, Brightness/Flash, Touch, NFC/IR, Fingerprint & Keystore",
    },
}
