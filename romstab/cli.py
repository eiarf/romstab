"""Command line interface. Every command is non-interactive and supports --json for AI agents."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import __version__, ui
from .adb import Adb, AdbError


def _print(obj, as_json):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))
        return True
    return False


def _latest(out):
    p = os.path.join(out, "latest.txt")
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    return None


# =================================================================== commands
def cmd_doctor(a):
    from .doctor import doctor
    r = doctor(a.serial, a.root, getattr(a, "apks_dir", "apks"))
    if not _print(r, a.json):
        icon = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]", "info": "[INFO]"}
        for c in r["checks"]:
            print("%s %-16s %s" % (icon[c["status"]], c["name"], c["detail"]))
        print("\nSiap dites." if r["ok"] else "\nBelum siap: perbaiki item [FAIL] dulu.")
    return 0 if r["ok"] else 4


def cmd_list(a):
    from .suites import SUITES
    from .tests import REGISTRY
    data = {"tests": {k: {"desc": v["desc"], "defaults": v["defaults"]} for k, v in REGISTRY.items()},
            "suites": {k: {"desc": v["desc"], "tests": [t for t, _ in v.get("plan", v.get("loop", []))]}
                       for k, v in SUITES.items()},
            "flows": ui.list_flows(("flows",))}
    if not _print(data, a.json):
        print("TESTS:")
        for k, v in data["tests"].items():
            print("  %-10s %s" % (k, v["desc"]))
            if v["defaults"]:
                print("  %-10s   default: %s" % ("", json.dumps(v["defaults"])))
        print("\nSUITES:")
        for k, v in data["suites"].items():
            print("  %-10s %s\n  %-10s   %s" % (k, v["desc"], "", ", ".join(v["tests"])))
        print("\nFLOWS (benchmark UI):")
        for k, v in data["flows"].items():
            print("  %-24s %s" % (k, v["package"]))
    return 0


def cmd_run(a):
    from .runner import run
    if not a.suite and not a.tests:
        a.suite = "quick"
    os.makedirs(a.out, exist_ok=True)
    return run(a)


def cmd_status(a):
    run_dir = a.run_dir or _latest(a.out)
    if not run_dir or not os.path.isfile(os.path.join(run_dir, "state.json")):
        print("Belum ada run (state.json tidak ditemukan).")
        return 4
    with open(os.path.join(run_dir, "state.json"), encoding="utf-8") as f:
        st = json.load(f)
    st["run_dir"] = run_dir
    st["age_s"] = round(time.time() - st.get("updated", time.time()))
    if not _print(st, a.json):
        print("run      : %s" % run_dir)
        print("status   : %s%s" % (st.get("status"), ("  verdict=" + st["verdict"]) if st.get("verdict") else ""))
        print("progress : %s/%s  sedang: %s (update %ss lalu)" % (st.get("tests_done"), st.get("tests_total") or "?",
                                                                st.get("current_test"), st["age_s"]))
        print("events   : %s" % st.get("events"))
        print("suhu     : %s  baterai: %s%%" % (st.get("last_temps"), st.get("last_battery")))
        for r in st.get("results", []):
            print("  %-12s %-5s %s" % (r["name"], r["status"], r.get("summary", "")[:100]))
        if st.get("report_html"):
            print("report   : %s" % st["report_html"])
    return 0


def cmd_report(a):
    from .report import generate
    run_dir = a.run_dir or _latest(a.out)
    if not run_dir or not os.path.isdir(run_dir):
        print("Belum ada folder run.")
        return 4
    md, html = generate(run_dir)
    _print({"md": md, "html": html}, a.json) or print("%s\n%s" % (md, html))
    return 0


def cmd_triage(a):
    from .analysis import triage
    run_dir = a.run_dir or _latest(a.out)
    if not run_dir or not os.path.isdir(run_dir):
        print("Belum ada folder run.")
        return 4
    t = triage(run_dir, max_events=a.max_events, context_lines=a.context)
    if not _print(t, a.json):
        print("run           : %s" % t["run_dir"])
        print("verdict       : %s  (release_ready=%s)" % (t["verdict"], t["release_ready"]))
        print("device        : %s (%s) | SELinux=%s | tags=%s" % (
            t["device"]["model"], t["device"]["codename"], t["device"]["selinux"], t["device"]["tags"]))
        if t["blockers_p0"]:
            print("\nP0 BLOCKERS:")
            for b in t["blockers_p0"]:
                print("  [P0] %s" % b)
        if t["majors_p1"]:
            print("\nP1 / WARNINGS:")
            for m in t["majors_p1"][:15]:
                print("  [P1] %s" % m)
        if t["top_events"]:
            print("\nTOP EVENTS:")
            for e in t["top_events"][:12]:
                print("  [%-8s] %-14s x%-4d %s" % (e["sev"], e["cat"], e["count"], e["key"][:90]))
                if e["hint"]:
                    print("             hint: %s" % e["hint"])
        if t["next_actions"]:
            print("\nNEXT ACTIONS:")
            for act in t["next_actions"]:
                print("  - %s" % act)
    return 0


def cmd_compare(a):
    from .analysis import compare
    cand = a.cand_dir or _latest(a.out)
    if not cand or not os.path.isdir(cand) or not os.path.isdir(a.base_dir):
        print("ERROR: pastikan folder baseline dan candidate valid.")
        return 4
    c = compare(a.base_dir, cand)
    if not _print(c, a.json):
        print("Baseline  : %s (%s)" % (c["baseline"]["verdict"], c["baseline"]["run_dir"]))
        print("Candidate : %s (%s)" % (c["candidate"]["verdict"], c["candidate"]["run_dir"]))
        if c["regressions"]:
            print("\nREGRESSIONS:")
            for r in c["regressions"]:
                print("  - %s: %s -> %s" % (r["name"], r["from"], r["to"]))
        if c["improvements"]:
            print("\nIMPROVEMENTS:")
            for r in c["improvements"]:
                print("  + %s: %s -> %s" % (r["name"], r["from"], r["to"]))
        print("\nMETRICS DELTA:")
        for k, v in c["metrics"].items():
            print("  %-38s base=%-8s cand=%-8s delta=%s" % (k, v["base"], v["cand"], v["delta"]))
    return 0


def cmd_logs(a):
    from .analysis import search_logs
    run_dir = a.run_dir or _latest(a.out)
    if not run_dir or not os.path.isdir(run_dir):
        print("Belum ada folder run.")
        return 4
    r = search_logs(run_dir, pattern=a.grep, cat=a.cat, source=a.source, context=a.context, limit=a.limit)
    if not _print(r, a.json):
        for h in r["hits"]:
            if "lineno" in h:
                print("--- %s:%d ---" % (h["source"], h["lineno"]))
                for b in h.get("before", []):
                    print("  " + b)
                print("> " + h["line"])
                for af in h.get("after", []):
                    print("  " + af)
            else:
                print("[%s/%s @ %s] %s" % (h.get("sev"), h.get("cat"), h.get("test"), h.get("line")))
    return 0


def cmd_selftest(a):
    from .selftest import run_selftest
    r = run_selftest()
    if not _print(r, a.json):
        print("SELFTEST OK (%.1fs): %s" % (r["duration_s"], ", ".join(r["checks"])))
    return 0 if r["ok"] else 2


def cmd_apks(a):
    from . import apks
    log_fn = (lambda msg: print(msg, file=sys.stderr, flush=True)) if a.json else print
    act = a.apks_cmd
    apks_dir = a.apks_dir

    if act == "status":
        installed = set()
        adb = Adb(a.serial, "off")
        try:
            adb.resolve_serial()
            if adb.online():
                pk = adb.shell("pm list packages", timeout=40)
                installed = {l.split(":", 1)[1].strip() for l in pk.splitlines() if l.startswith("package:")}
        except AdbError:
            pass
        st = apks.cache_status(apks_dir, installed)
        if not _print({"apks_dir": os.path.abspath(apks_dir), "apps": st}, a.json):
            print("APK cache folder: %s\n" % os.path.abspath(apks_dir))
            for k, v in st.items():
                dev = "ON-DEVICE" if v["installed_on_device"] else "         "
                loc = "CACHED" if v["cached_locally"] else "      "
                print("  %-15s [%s] [%s] %-16s %s" % (k, dev, loc, v["source"], v["package"]))
                print("  %-15s   url: %s" % ("", v["official_page"]))
                if v.get("verified_mirror"):
                    print("  %-15s   mirror: %s" % ("", v["verified_mirror"]))
        return 0

    if act == "fetch":
        keys = [x.strip() for x in (a.apps or "").split(",") if x.strip()] or None
        abi = a.abi
        if not abi:
            adb = Adb(a.serial, "off")
            try:
                adb.resolve_serial()
                if adb.online():
                    abi = apks.device_abi(adb)
            except AdbError:
                pass
            abi = abi or "arm64-v8a"
        r = apks.fetch(apks_dir, keys=keys, preset=a.preset, abi=abi, force=a.force, log=log_fn)
        ok = all(v.get("ok") or v.get("skipped") for v in r.values())
        _print({"ok": ok, "abi": abi, "results": r}, a.json)
        return 0 if ok else 2

    adb = Adb(a.serial, "off")
    try:
        adb.resolve_serial()
    except AdbError as e:
        print("ERROR:", e)
        return 4
    keys = [x.strip() for x in (a.apps or "").split(",") if x.strip()] or None

    if act == "install":
        if a.fetch:
            apks.fetch(apks_dir, keys=keys, preset="essential", abi=apks.device_abi(adb), log=log_fn)
        targets = keys or [k for k in apks.CATALOG if apks.find_cached(apks_dir, k)]
        if not targets and os.path.isdir(apks_dir):
            targets = [os.path.splitext(f)[0] for f in sorted(os.listdir(apks_dir))
                       if f.lower().endswith(apks.BUNDLE_EXTS)]
        res = {}
        for k in targets:
            if apks.is_pkg_installed(adb, k) and not a.force:
                log_fn("[skip] %s sudah terinstall di device" % k)
                res[k] = {"ok": True, "already_installed": True}
                continue
            res[k] = apks.install_cached(adb, apks_dir, k, log=log_fn)
            if not a.json:
                st = "OK" if res[k].get("ok") else "FAIL"
                print("[%s] %s: %s" % (st, k, res[k].get("detail") or res[k].get("error", "")))
        ok = bool(res) and all(v.get("ok") for v in res.values())
        _print({"ok": ok, "results": res}, a.json)
        return 0 if ok else 2

    if act == "backup":
        res = apks.backup_from_device(adb, apks_dir, keys=keys, log=log_fn)
        any_ok = any(v.get("ok") for v in res.values())
        _print({"ok": any_ok, "results": res}, a.json)
        return 0 if any_ok else 2

    if act == "play-install":
        res = apks.play_install(adb, apks_dir, keys=keys, timeout_per_app=a.timeout, log=log_fn)
        if not _print(res, a.json) and not res.get("ok"):
            print("ERROR:", res.get("error") or res.get("results"))
        return 0 if res.get("ok") else 2
    return 5


def cmd_ui(a):
    adb = Adb(a.serial, "off")
    try:
        adb.resolve_serial()
    except AdbError as e:
        print("ERROR:", e)
        return 4
    sel = None
    for k in ("text", "desc", "id", "any"):
        if getattr(a, k, None):
            sel = (k, getattr(a, k))
    act = a.ui_cmd
    if act == "dump":
        nodes = ui.dump(adb)
        if nodes is None:
            print("ERROR: uiautomator dump gagal (layar sibuk/animasi terus menerus/terkunci)")
            return 3
        c = ui.compact(nodes, a.all)
        if a.save:
            with open(a.save, "w", encoding="utf-8") as f:
                json.dump(c, f, ensure_ascii=False, indent=1)
        sz = ui.screen_size(adb)
        top = ui.top_activity(adb)
        if not _print({"top": top, "screen": list(sz), "nodes": c}, a.json):
            print("top: %s  screen: %dx%d" % (top, sz[0], sz[1]))
            for n in c:
                print("[%3d] %-28s %-24s id=%-22s %s%s @%d,%d" % (
                    n["i"], repr(n["text"])[:28], ("desc=" + repr(n["desc"]))[:24] if n["desc"] else "", n["id"][:22],
                    n["cls"], " *" if n["click"] else "", n["xy"][0], n["xy"][1]))
        return 0
    if act == "tap":
        if a.xy:
            rx, ry = (float(v) for v in a.xy.split(","))
            x, y = ui.resolve_xy(rx, ry, ui.screen_size(adb))
            ui.tap_xy(adb, x, y)
            _print({"ok": True, "xy": [x, y]}, a.json) or print("tap %d,%d" % (x, y))
            return 0
        if not sel:
            print("ERROR: pakai --text/--desc/--id/--any REGEX atau --xy X,Y")
            return 5
        nodes = ui.dump(adb)
        n = ui.find(nodes, sel[0], sel[1], a.nth)
        if not n:
            _print({"ok": False}, a.json) or print("tidak ditemukan: %s=%r" % sel)
            return 1
        ui.tap_xy(adb, *n["center"])
        _print({"ok": True, "node": ui.compact([n], True)[0]}, a.json) or print("tap %r @%s" % (n["text"] or n["desc"], n["center"]))
        return 0
    if act == "wait":
        if not sel:
            print("ERROR: pakai --text/--desc/--id/--any REGEX")
            return 5
        t0 = time.time()
        while time.time() - t0 < a.timeout:
            nodes = ui.dump(adb, retries=1)
            hit = ui.find(nodes, sel[0], sel[1]) if nodes is not None else None
            if nodes is not None and bool(hit) != a.gone:
                _print({"ok": True, "after_s": round(time.time() - t0, 1)}, a.json) or print("ok setelah %.0fs" % (time.time() - t0))
                return 0
            time.sleep(a.poll)
        _print({"ok": False}, a.json) or print("timeout")
        return 1
    if act == "key":
        ui.key(adb, a.name)
        return 0
    if act == "swipe":
        sz = ui.screen_size(adb)
        if a.direction in ("up", "down", "left", "right"):
            ui.swipe_dir(adb, a.direction, sz)
        else:
            raw = [float(x) for x in a.direction.split(",")]
            x1, y1 = ui.resolve_xy(raw[0], raw[1], sz)
            x2, y2 = ui.resolve_xy(raw[2], raw[3], sz)
            ms = int(raw[4]) if len(raw) >= 5 else 300
            adb.shell("input swipe %d %d %d %d %d" % (x1, y1, x2, y2, ms))
        return 0
    if act == "shot":
        ok = ui.screenshot(adb, a.path)
        sz = ui.screen_size(adb) if ok else (0, 0)
        _print({"ok": ok, "path": os.path.abspath(a.path), "screen": list(sz), "top": ui.top_activity(adb)}, a.json) or \
            print(os.path.abspath(a.path) if ok else "gagal")
        return 0 if ok else 3
    if act == "launch":
        ok = ui.launch(adb, a.package)
        return 0 if ok else 1
    if act == "text":
        ui.input_text(adb, a.value)
        return 0
    if act == "top":
        t = ui.top_activity(adb)
        _print({"top": t}, a.json) or print(t)
        return 0
    if act == "flow":
        from .context import Ctx
        import tempfile
        flow = ui.load_flow(a.flow)
        d = tempfile.mkdtemp(prefix="romstab_flow_")
        ctx = Ctx(adb, d)
        ctx.screen_size()
        r = ui.run_flow(ctx, flow, a.shots or os.path.join(d, "shots"))
        ctx.close()
        _print(r, a.json) or print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r["ok"] else 1
    return 5


# ======================================================================= main
def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="romstab", description="All-in-one stability tester untuk custom ROM Android (via adb)")
    ap.add_argument("-V", "--version", action="version", version="romstab " + __version__)
    ap.add_argument("-s", "--serial", help="serial adb (default: satu-satunya device / ANDROID_SERIAL)")
    ap.add_argument("--root", choices=["auto", "on", "off"], default="auto",
                    help="auto: pakai adb root (userdebug) atau su kalau ada")
    ap.add_argument("--out", default="runs", help="folder output run (default ./runs)")
    ap.add_argument("--apks-dir", default="apks", help="folder cache APK lokal (default ./apks)")
    ap.add_argument("--json", action="store_true", help="output JSON (untuk AI/script)")
    # The same options are accepted after the sub-command too (e.g. `status --json`).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("-s", "--serial", default=argparse.SUPPRESS)
    common.add_argument("--out", default=argparse.SUPPRESS)
    common.add_argument("--apks-dir", default=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser

    def add_parser(name, **kw):
        return _add(name, parents=[common], **kw)
    sub.add_parser = add_parser

    sub.add_parser("doctor", help="cek kesiapan adb/device/izin")
    sub.add_parser("list", help="daftar tes, suite, flow benchmark")

    r = sub.add_parser("run", help="jalankan suite/tes")
    r.add_argument("--suite", help="quick | standard | soak | thermal | bench")
    r.add_argument("--tests", help="daftar tes dipisah koma, mis. cpu,camera,reboot")
    r.add_argument("--skip", help="tes yang dilewati, dipisah koma")
    r.add_argument("--set", action="append", metavar="TEST.PARAM=VALUE", help="override parameter, bisa berulang")
    r.add_argument("--flows", help="flow benchmark untuk tes bench (koma)")
    r.add_argument("--hours", type=float, help="durasi suite soak (jam)")
    r.add_argument("--interval", type=float, default=5.0, help="interval sampling telemetri (detik)")
    r.add_argument("--temp-warn", type=float, default=44.0, help="ambang WARN suhu baterai/skin (°C)")
    r.add_argument("--max-bat-temp", type=float, default=46.0, help="rem darurat (safety cutoff) suhu baterai (°C)")
    r.add_argument("--max-cpu-temp", type=float, default=98.0,
                   help="rem darurat suhu CPU bertahan >30s (°C; plafon instan otomatis min(103, nilai+5))")
    r.add_argument("--max-th-status", type=int, choices=[0, 4, 5, 6], default=5,
                   help="rem darurat th_status Android (default: 5=EMERGENCY; pakai 6 bila device memicu th_status=5 terlalu rendah mis. 80°C; 0=hanya sensor suhu)")
    r.add_argument("--cooldown-cpu", type=float, default=65.0,
                   help="target pendinginan suhu CPU antar tes berat (°C, default: 65.0)")
    r.add_argument("--pause-charging", action="store_true",
                   help="opsional: pause USB charging sementara saat stress (default: tetap charge agar tidak drop daya)")
    r.add_argument("--ignore", help="kategori event yang tidak menaikkan status: avc,vintf,pid,thermal,dropbox,...")
    r.add_argument("--no-dmesg", action="store_true", help="jangan stream dmesg walau root tersedia")
    r.add_argument("--install-apks", choices=["auto", "all", "off"], default="auto",
                   help="auto (default): siapkan & install APK benchmark/player di awal run; all: semua di ./apks; off: matikan")
    r.add_argument("--auto-fetch", action="store_true", default=True, help=argparse.SUPPRESS)
    r.add_argument("--no-auto-fetch", action="store_true",
                   help="jangan download otomatis APK resmi (VLC/mpv/AnTuTu) bila belum ada di ./apks")
    r.add_argument("--play-install", action="store_true", default=True, help=argparse.SUPPRESS)
    r.add_argument("--no-play-install", action="store_true",
                   help="jangan coba install otomatis via Google Play Store di HP")

    st = sub.add_parser("status", help="status run terakhir / yang sedang berjalan")
    st.add_argument("run_dir", nargs="?")
    rp = sub.add_parser("report", help="buat ulang report dari folder run")
    rp.add_argument("run_dir", nargs="?")
    tr = sub.add_parser("triage", help="ringkasan diagnostik padat + konteks log untuk AI")
    tr.add_argument("run_dir", nargs="?")
    tr.add_argument("--max-events", type=int, default=25)
    tr.add_argument("--context", type=int, default=3)
    cm = sub.add_parser("compare", help="bandingkan baseline run vs candidate run (Stock vs Custom / N-1 vs N)")
    cm.add_argument("base_dir", help="folder run baseline")
    cm.add_argument("cand_dir", nargs="?", help="folder run candidate (default: run terakhir)")
    lg = sub.add_parser("logs", help="cari logcat/dmesg/events lintas platform untuk AI")
    lg.add_argument("run_dir", nargs="?")
    lg.add_argument("--grep", help="regex pencarian baris log")
    lg.add_argument("--cat", help="filter kategori event (avc, native_crash, linker, ...)")
    lg.add_argument("--source", choices=["all", "logcat", "dmesg"], default="all")
    lg.add_argument("--context", type=int, default=2)
    lg.add_argument("--limit", type=int, default=30)
    sub.add_parser("selftest", help="uji seluruh komponen secara offline (tanpa device)")

    ak = sub.add_parser("apks", help="kelola cache APK lokal, auto-download resmi, backup dari HP, & auto-install")
    aks = ak.add_subparsers(dest="apks_cmd", required=True)
    _kadd = aks.add_parser

    def kadd(name, **kw):
        return _kadd(name, parents=[common], **kw)
    aks.add_parser = kadd
    aks.add_parser("status", help="cek status APK di device & di folder ./apks beserta link resmi")
    af = aks.add_parser("fetch", help="download APK dari server resmi vendor/GitHub (VLC, mpv, GPSTest, AnTuTu)")
    af.add_argument("--preset", choices=["essential", "heavy", "all"], default="essential",
                    help="essential: vlc,mpv,gpstest (~65MB); heavy: antutu+3d (~1.6GB); all: semuanya")
    af.add_argument("--apps", help="daftar app dipisah koma (mis. vlc,antutu,antutu_3d)")
    af.add_argument("--abi", help="arm64-v8a (default) | armeabi-v7a | x86_64")
    af.add_argument("--force", action="store_true", help="download ulang walau sudah ada")
    ai = aks.add_parser("install", help="install APK/split-APK/.apks/.xapk/.apkm dari ./apks ke device")
    ai.add_argument("--apps", help="daftar app dipisah koma (default: semua yang ada di ./apks)")
    ai.add_argument("--fetch", action="store_true", help="download preset essential dulu bila belum ada")
    ai.add_argument("--force", action="store_true", help="reinstall walau sudah ada di device")
    ab = aks.add_parser("backup", help="tarik APK + split APK benchmark yang sudah terinstall di HP ke ./apks")
    ab.add_argument("--apps", help="daftar app/package dipisah koma (default: semua app katalog yang terpasang)")
    ap_pl = aks.add_parser("play-install", help="install via Google Play Store di HP (GApps) lalu backup ke ./apks")
    ap_pl.add_argument("--apps", help="daftar app dipisah koma (default: 3dmark,pcmark,geekbench6,androbench,cpu_throttling)")
    ap_pl.add_argument("--timeout", type=int, default=600)

    u = sub.add_parser("ui", help="kontrol UI device (untuk AI / kalibrasi flow)")
    us = u.add_subparsers(dest="ui_cmd", required=True)
    _uadd = us.add_parser

    def uadd(name, **kw):
        return _uadd(name, parents=[common], **kw)
    us.add_parser = uadd
    d = us.add_parser("dump", help="daftar elemen UI di layar")
    d.add_argument("--all", action="store_true")
    d.add_argument("--save")
    for name in ("tap", "wait"):
        x = us.add_parser(name)
        x.add_argument("--text")
        x.add_argument("--desc")
        x.add_argument("--id")
        x.add_argument("--any", help="cocokkan text atau content-desc (regex)")
        x.add_argument("--nth", type=int, default=0)
        if name == "tap":
            x.add_argument("--xy", help="koordinat X,Y")
        else:
            x.add_argument("--timeout", type=float, default=60)
            x.add_argument("--poll", type=float, default=2)
            x.add_argument("--gone", action="store_true")
    k = us.add_parser("key")
    k.add_argument("name", help="HOME, BACK, APP_SWITCH, POWER, VOLUME_UP, 26, ...")
    sw = us.add_parser("swipe")
    sw.add_argument("direction", help="up|down|left|right atau x1,y1,x2,y2[,ms]")
    sh = us.add_parser("shot")
    sh.add_argument("path")
    la = us.add_parser("launch")
    la.add_argument("package")
    tx = us.add_parser("text")
    tx.add_argument("value")
    us.add_parser("top", help="activity yang sedang di depan")
    fl = us.add_parser("flow", help="jalankan satu flow JSON tanpa monitoring penuh")
    fl.add_argument("flow")
    fl.add_argument("--shots")

    a = ap.parse_args(argv)
    handlers = {"doctor": cmd_doctor, "list": cmd_list, "run": cmd_run, "status": cmd_status,
                "report": cmd_report, "triage": cmd_triage, "compare": cmd_compare,
                "logs": cmd_logs, "selftest": cmd_selftest, "apks": cmd_apks, "ui": cmd_ui}
    try:
        return handlers[a.cmd](a)
    except AdbError as e:
        print("ERROR adb:", e)
        return 4
    except KeyboardInterrupt:
        return 130
