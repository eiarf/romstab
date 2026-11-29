"""Connectivity toggle stress: Wi-Fi, Bluetooth, mobile data, airplane mode, NFC."""
from __future__ import annotations

import statistics
import time

from .. import radios as R
from ..context import poll


def _med(xs):
    return round(statistics.median(xs), 1) if xs else None


def toggles(ctx, res, p):
    a = ctx.adb
    n = int(p["cycles"])
    tcp = a.is_tcp()
    out = {}
    if tcp:
        res.info("Terhubung via adb Wi-Fi: toggle Wi-Fi & airplane dilewati")

    # ----------------------------------------------------------------- Wi-Fi
    if p["wifi"] and not tcp:
        was_on = R.wifi_enabled(a)
        was_conn = was_on and R.wifi_connected(a)
        st = {"fail_off": 0, "fail_on": 0, "fail_connect": 0, "fail_internet": 0, "t_on": [], "t_connect": []}
        if not was_conn:
            res.info("Wi-Fi tidak tersambung di awal: hanya tes on/off, tanpa tes reconnect")
        for _ in range(n):
            R.set_wifi(a, False)
            if not poll(lambda: not R.wifi_enabled(a), 15)[0]:
                st["fail_off"] += 1
            time.sleep(2)
            R.set_wifi(a, True)
            ok, t = poll(lambda: R.wifi_enabled(a), 20)
            if ok:
                st["t_on"].append(t)
            else:
                st["fail_on"] += 1
                continue
            if was_conn:
                ok, t = poll(lambda: R.wifi_connected(a), float(p["connect_timeout"]), 1.5)
                if ok:
                    st["t_connect"].append(t)
                    if p["internet"] and not poll(lambda: R.internet(a), 20, 2)[0]:
                        st["fail_internet"] += 1
                else:
                    st["fail_connect"] += 1
        R.set_wifi(a, was_on)
        out["wifi"] = {k: (_med(v) if isinstance(v, list) else v) for k, v in st.items()}
        if st["fail_on"]:
            res.fail("Wi-Fi gagal menyala %d/%d" % (st["fail_on"], n))
        if st["fail_connect"]:
            res.fail("Wi-Fi gagal reconnect %d/%d (timeout %ss)" % (st["fail_connect"], n, p["connect_timeout"]))
        if st["fail_off"]:
            res.warn("Wi-Fi gagal mati %d/%d" % (st["fail_off"], n))
        if st["fail_internet"]:
            res.warn("Wi-Fi tersambung tapi tanpa internet %d/%d" % (st["fail_internet"], n))

    # ------------------------------------------------------------- Bluetooth
    if p["bluetooth"] and ctx.has_feature("android.hardware.bluetooth"):
        was = R.bt_enabled(a)
        st = {"fail_off": 0, "fail_on": 0, "t_on": []}
        for _ in range(n):
            R.set_bt(a, False)
            if not poll(lambda: not R.bt_enabled(a), 15)[0]:
                st["fail_off"] += 1
            time.sleep(1.5)
            R.set_bt(a, True)
            ok, t = poll(lambda: R.bt_enabled(a), 20)
            if ok:
                st["t_on"].append(t)
            else:
                st["fail_on"] += 1
            time.sleep(1.5)
        R.set_bt(a, was)
        out["bluetooth"] = {k: (_med(v) if isinstance(v, list) else v) for k, v in st.items()}
        if st["fail_on"]:
            res.fail("Bluetooth gagal menyala %d/%d" % (st["fail_on"], n))
        if st["fail_off"]:
            res.warn("Bluetooth gagal mati %d/%d" % (st["fail_off"], n))

    # ----------------------------------------------------------- mobile data
    sim = R.sim_ready(a)
    if p["data"] and sim:
        was = R.data_enabled(a)
        was_conn = R.data_connected(a)
        st = {"fail_connect": 0, "t_connect": []}
        if not was_conn:
            res.info("Data seluler tidak aktif tersambung di awal (mungkin karena Wi-Fi); hanya toggle state")
        for _ in range(n):
            R.set_data(a, False)
            time.sleep(3)
            R.set_data(a, True)
            if was_conn:
                ok, t = poll(lambda: R.data_connected(a), float(p["data_timeout"]), 2)
                if ok:
                    st["t_connect"].append(t)
                else:
                    st["fail_connect"] += 1
            else:
                time.sleep(3)
        R.set_data(a, was)
        out["data"] = {k: (_med(v) if isinstance(v, list) else v) for k, v in st.items()}
        if st["fail_connect"]:
            res.fail("Data seluler gagal tersambung lagi %d/%d" % (st["fail_connect"], n))
    elif p["data"]:
        res.info("SIM tidak terdeteksi: tes data seluler & sinyal dilewati")

    # -------------------------------------------------------------- airplane
    if p["airplane"] and not tcp:
        had_service = sim and R.in_service(a)
        wifi_conn = R.wifi_enabled(a) and R.wifi_connected(a)
        st = {"fail_service": 0, "t_service": [], "fail_wifi_back": 0}
        for _ in range(n):
            R.set_airplane(a, True)
            poll(lambda: R.airplane_on(a), 10)
            time.sleep(4)
            R.set_airplane(a, False)
            poll(lambda: not R.airplane_on(a), 10)
            if had_service:
                ok, t = poll(lambda: R.in_service(a), float(p["service_timeout"]), 2)
                if ok:
                    st["t_service"].append(t)
                else:
                    st["fail_service"] += 1
            if wifi_conn and not poll(lambda: R.wifi_connected(a), 45, 2)[0]:
                st["fail_wifi_back"] += 1
            time.sleep(2)
        out["airplane"] = {k: (_med(v) if isinstance(v, list) else v) for k, v in st.items()}
        if st["fail_service"]:
            res.fail("Sinyal seluler tidak kembali setelah airplane mode %d/%d" % (st["fail_service"], n))
        if st["fail_wifi_back"]:
            res.warn("Wi-Fi tidak tersambung lagi setelah airplane mode %d/%d" % (st["fail_wifi_back"], n))

    # ------------------------------------------------------------------- NFC
    if p["nfc"] and ctx.has_feature("android.hardware.nfc"):
        was = R.nfc_on(a)
        fails = 0
        for _ in range(n):
            R.set_nfc(a, False)
            time.sleep(2)
            R.set_nfc(a, True)
            if not poll(lambda: R.nfc_on(a), 15)[0]:
                fails += 1
        R.set_nfc(a, was)
        out["nfc"] = {"fail_on": fails}
        if fails:
            res.warn("NFC gagal menyala %d/%d" % (fails, n))

    if not out:
        res.skip("Tidak ada radio yang bisa dites")
    res.metrics["radios"] = out

    def _fmt(v):
        fails = sum(x for k, x in v.items() if k.startswith("fail") and isinstance(x, int))
        times = ", ".join("%s %ss" % (k[2:], x) for k, x in v.items() if k.startswith("t_") and x is not None)
        return ("OK" if not fails else "%d gagal" % fails) + (" (%s)" % times if times else "")
    res.metrics["summary"] = "; ".join("%s %s" % (k, _fmt(v)) for k, v in out.items())


TESTS = {
    "toggles": {"func": toggles, "ui": False,
                "defaults": {"cycles": 8, "wifi": True, "bluetooth": True, "data": True, "airplane": True, "nfc": True,
                             "internet": True, "connect_timeout": 40, "data_timeout": 40, "service_timeout": 90},
                "desc": "Toggle Wi-Fi/BT/data/airplane/NFC berulang + cek reconnect & sinyal kembali"},
}
