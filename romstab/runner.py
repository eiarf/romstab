"""Executes a suite: setup, per-test bookkeeping/verdicts, teardown, reporting."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback

from . import __version__
from .adb import Adb, AdbError
from .context import CORE3, Ctx, Result, SkipTest
from .detect import dropbox_sev
from .report import generate
from .suites import SUITES
from .tests import REGISTRY

HEAVY_TESTS = {"cpu", "thermal_loop", "bench", "monkey", "camera", "video"}
EXIT = {"PASS": 0, "SKIP": 0, "WARN": 1, "FAIL": 2, "ERROR": 3}


def _coerce(v):
    try:
        return json.loads(v)
    except ValueError:
        return v


def parse_sets(sets):
    out = {}
    for s in sets or []:
        if "=" not in s or "." not in s.split("=", 1)[0]:
            raise ValueError("--set harus format test.param=value, dapat: %s" % s)
        k, v = s.split("=", 1)
        test, param = k.split(".", 1)
        out.setdefault(test, {})[param] = _coerce(v)
    return out


def plan_iter(args):
    """Yields (test, params). For soak suites it loops until the deadline."""
    suite = SUITES.get(args.suite) if args.suite else None
    if args.suite and not suite:
        raise ValueError("Suite tidak dikenal: %s (pilihan: %s)" % (args.suite, ", ".join(SUITES)))
    only = [t.strip() for t in (args.tests or "").split(",") if t.strip()]
    skip = {t.strip() for t in (args.skip or "").split(",") if t.strip()}
    for t in only + list(skip):
        if t not in REGISTRY:
            raise ValueError("Test tidak dikenal: %s (pilihan: %s)" % (t, ", ".join(REGISTRY)))
    sets = parse_sets(args.set)
    if args.flows:
        sets.setdefault("bench", {})["flows"] = args.flows

    def finalize(items):
        for t, prm in items:
            if t in skip or (only and t not in only):
                continue
            p = dict(prm)
            p.update(sets.get(t, {}))
            yield t, p

    if suite is None or (only and not args.suite):
        yield from finalize([(t, {}) for t in only])
        return
    if "loop" in suite:
        hours = float(args.hours or suite.get("hours", 8))
        deadline = time.time() + hours * 3600
        yield from finalize(suite.get("start", []))
        while time.time() < deadline:
            yield from finalize(suite["loop"])
        yield from finalize(suite.get("end", []))
    else:
        if only and not any(t in only for t, _ in suite["plan"]):
            yield from finalize([(t, {}) for t in only])
        else:
            yield from finalize(suite["plan"])


def run_one(ctx, label, test, params):
    spec = REGISTRY[test]
    p = dict(spec["defaults"])
    p.update(params)
    r = Result(label, test, p)
    ctx.set_test(label)
    ctx.log("=== %s === %s" % (label, spec["desc"]))
    ctx.write_state(current_started=time.time())
    r.start = time.time()
    pids0 = None if spec.get("reboot") else ctx.core_pids()
    db0 = ctx.dropbox_snapshot()
    try:
        if spec.get("ui", True):
            ctx.wake_unlock()
        spec["func"](ctx, r, p)
    except SkipTest:
        pass
    except KeyboardInterrupt:
        r.error("Dibatalkan user")
        r.aborted = True
    except AdbError as e:
        r.error("adb: %s" % e)
    except Exception as e:  # keep the run going
        r.error("%s: %s" % (type(e).__name__, e))
        r.metrics["traceback"] = traceback.format_exc()
    r.end = time.time()
    time.sleep(2)
    try:
        if ctx.adb.online():
            new = ctx.dropbox_diff(db0, ctx.dropbox_snapshot())
            if new:
                r.metrics["dropbox_new"] = dict(new)
                bad = [t for t in new if dropbox_sev(t) != "info"]
                if bad:
                    ctx.save_dropbox(bad, label.replace("#", "_"))
                for tag, n in new.items():
                    sev = dropbox_sev(tag)
                    if sev == "critical":
                        r.fail("dropbox: %s x%d" % (tag, n))
                    elif sev in ("error", "warn") and "dropbox" not in ctx.ignore:
                        r.warn("dropbox: %s x%d" % (tag, n))
            if pids0:
                pids1 = ctx.core_pids()
                changed = ctx.pid_diff(pids0, pids1)
                if changed:
                    r.metrics["restarted_processes"] = changed
                for name in changed:
                    if name in CORE3:
                        r.fail("%s restart (PID berubah) -> crash/soft reboot" % name)
                    elif "pid" not in ctx.ignore:
                        r.warn("%s restart (PID berubah)" % name)
    except AdbError:
        pass
    ev = ctx.events.summary_for(label)
    r.metrics["events"] = ev
    crit = [u for u in ev["unique"] if u["sev"] == "critical" and u["cat"] not in ctx.ignore]
    errs = [u for u in ev["unique"] if u["sev"] in ("error", "warn") and u["cat"] not in ctx.ignore]
    if crit:
        r.fail("Event critical: " + "; ".join("%s x%d" % (u["key"], u["count"]) for u in crit[:5]))
    if errs:
        r.warn("Event error/warn: " + "; ".join("%s x%d" % (u["key"][:80], u["count"]) for u in errs[:5]))
    th = ctx.thermal_summary(ctx.samples_between(r.start, r.end))
    r.metrics["thermal_window"] = th
    hot = [(k, v) for k, v in th.items() if k in ("max_battery_c", "max_skin_c") and v >= ctx.temp_warn]
    if hot and "thermal" not in ctx.ignore:
        r.warn("Suhu tinggi: " + ", ".join("%s=%.1f°C" % kv for kv in hot))
    if th.get("max_status", 0) >= 6:
        r.fail("Thermal status SHUTDOWN (%d)" % th["max_status"])
    elif th.get("max_status", 0) >= 4 and "thermal" not in ctx.ignore:
        r.warn("Thermal status CRITICAL/EMERGENCY (%d) - throttling berat" % th["max_status"])
    ctx.log("--- %s: %s (%.0fs) %s" % (label, r.status, r.end - r.start, r.metrics.get("summary", "")))
    for n in r.notes:
        if n["level"] != "info":
            ctx.log("    [%s] %s" % (n["level"], n["msg"]))
    ctx.set_test("idle")
    return r


def _save(run_dir, results, verdict, status):
    with open(os.path.join(run_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump({"verdict": verdict, "status": status, "results": [r.to_dict() for r in results]},
                  f, ensure_ascii=False, indent=1, default=str)


def _verdict(results):
    v = "PASS"
    order = ["PASS", "SKIP", "WARN", "ERROR", "FAIL"]
    for r in results:
        st = "PASS" if r.status == "SKIP" else r.status
        if order.index(st) > order.index(v):
            v = st
    return v


def run(args):
    adb = Adb(args.serial, args.root)
    try:
        adb.resolve_serial()
    except AdbError as e:
        print("ERROR:", e)
        return 4
    if not adb.online():
        print("ERROR: device %s tidak online" % adb.serial)
        return 4
    try:
        is_soak = bool(args.suite and "loop" in SUITES.get(args.suite, {}))
        if is_soak:
            next(plan_iter(args), None)  # validate arguments only
            plan = None
        else:
            plan = list(plan_iter(args))
            if not plan:
                print("ERROR: rencana tes kosong (cek --suite/--tests/--skip)")
                return 5
    except ValueError as e:
        print("ERROR:", e)
        return 5
    adb.detect_root()
    props = adb.getprop()
    dev = re.sub(r"[^\w.-]", "_", props.get("ro.product.device", "device"))
    run_dir = os.path.abspath(os.path.join(args.out, "%s_%s" % (time.strftime("%Y%m%d_%H%M%S"), dev)))
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(args.out, "latest.txt"), "w", encoding="utf-8") as f:
        f.write(run_dir)
    ignore = [x.strip() for x in (args.ignore or "").split(",") if x.strip()]
    apks_dir = getattr(args, "apks_dir", "apks")
    install_apks = getattr(args, "install_apks", "auto")
    auto_fetch = not getattr(args, "no_auto_fetch", False)
    play_inst = not getattr(args, "no_play_install", False)
    ctx = Ctx(adb, run_dir, interval=args.interval, temp_warn=args.temp_warn,
              max_bat_temp=getattr(args, "max_bat_temp", 46.0),
              max_cpu_temp=getattr(args, "max_cpu_temp", 98.0),
              max_th_status=getattr(args, "max_th_status", 5),
              cooldown_cpu_c=getattr(args, "cooldown_cpu", 65.0),
              pause_charging=getattr(args, "pause_charging", False),
              ignore=ignore, use_dmesg=not args.no_dmesg,
              log_stream=sys.stderr if getattr(args, "json", False) else sys.stdout,
              apks_dir=apks_dir, install_apks=install_apks,
              auto_fetch=auto_fetch, play_install=play_inst)
    ctx.log("romstab %s | device %s (%s) | run dir: %s" % (__version__, props.get("ro.product.model", "?"),
                                                           adb.serial, run_dir))
    ctx.log("root: %s | koneksi: %s" % (adb.root_kind or "tidak ada", "Wi-Fi" if adb.is_tcp() else "USB"))
    ctx.log("safety guard: th>=%s | cpu>=%.1f°C (>30s) / %.1f°C (instan) | bat>=%.1f°C | bat>=%d%% | cooldown<%.1f°C" % (
        ctx.max_th_status if ctx.max_th_status > 0 else "off",
        ctx.max_cpu_temp, min(103.0, ctx.max_cpu_temp + 5.0),
        ctx.max_bat_temp, ctx.min_bat_pct, ctx.cooldown_cpu_c))
    ctx.collect_topology()
    ctx.screen_size()
    ctx.refresh_installed()
    from .apks import provision_for_plan
    preview_items = plan if plan is not None else SUITES.get(args.suite, {}).get("loop", [])
    provision_for_plan(ctx, preview_items)
    meta = {"version": __version__, "serial": adb.serial, "suite": args.suite, "tests": args.tests,
            "sets": args.set, "hours": args.hours, "start": time.time(), "root": adb.root_kind,
            "safety_guard": {"max_th_status": ctx.max_th_status, "max_cpu_temp": ctx.max_cpu_temp,
                             "max_cpu_crit": min(103.0, ctx.max_cpu_temp + 5.0), "max_bat_temp": ctx.max_bat_temp,
                             "max_skin_temp": ctx.max_skin_temp, "min_bat_pct": ctx.min_bat_pct,
                             "cooldown_cpu_c": ctx.cooldown_cpu_c},
            "transport": "tcp" if adb.is_tcp() else "usb", "topology": ctx.topology, "screen": ctx.screen,
            "props": {k: v for k, v in props.items() if k.startswith(("ro.product.", "ro.build.", "ro.boot.verified",
                                                                     "ro.vendor.build.security", "ro.soc", "ro.board",
                                                                     "ro.hardware", "gsm.version.baseband",
                                                                     "ro.lineage", "ro.modversion"))}}
    with open(os.path.join(run_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    ctx.guard.save()
    ctx.guard.prepare()
    ctx.dropbox_start = ctx.dropbox_snapshot()
    ctx.write_state(status="running", run_dir=run_dir, pid=os.getpid(), started=time.time(), suite=args.suite,
                    tests_total=len(plan) if plan is not None else None, tests_done=0, results=[])
    ctx.start_monitors()
    time.sleep(3)
    results, counts, aborted = [], {}, False
    try:
        for test, params in (plan if plan is not None else plan_iter(args)):
            counts[test] = counts.get(test, 0) + 1
            label = test if counts[test] == 1 else "%s#%d" % (test, counts[test])
            if ctx.device_lost or not ctx.adb.online():
                if ctx.ensure_online(timeout=25.0):
                    ctx.log("  [adb-recover] koneksi device pulih -> melanjutkan tes %s" % label)
                    try:
                        ctx.guard.prepare()
                        ctx.wake_unlock()
                    except AdbError:
                        pass
                else:
                    ctx.device_lost = True
                    r = Result(label, test, params)
                    r.status = "SKIP"
                    r.note("Dilewati: device hilang dari adb (auto-recover gagal)", "skip")
                    r.start = r.end = time.time()
                    results.append(r)
                    continue
            r = run_one(ctx, label, test, params)
            results.append(r)
            ctx.write_state(tests_done=len(results),
                            results=[{"name": x.name, "status": x.status, "summary": x.metrics.get("summary", "")}
                                     for x in results])
            _save(run_dir, results, _verdict(results), "running")
            if r.aborted:
                aborted = True
                break
            if test in HEAVY_TESTS and (plan is None or len(results) < len(plan)):
                ctx.cooldown_if_hot(max_wait_s=120.0)
    except KeyboardInterrupt:
        aborted = True
        ctx.log("Dihentikan user (Ctrl+C)")
    finally:
        ctx.set_test("teardown")
        try:
            if adb.online():
                ctx.guard.restore()
                ctx.wake_unlock()
        except AdbError:
            pass
        ctx.stop_monitors()
        ctx.events.dump(os.path.join(run_dir, "events_summary.json"))
        verdict = _verdict(results) if results else "ERROR"
        status = "aborted" if aborted else "finished"
        _save(run_dir, results, verdict, status)
        meta["end"] = time.time()
        meta["verdict"] = verdict
        with open(os.path.join(run_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        try:
            md, html = generate(run_dir)
        except Exception as e:
            md = html = None
            ctx.log("Gagal membuat report: %s" % e)
        ctx.write_state(status=status, verdict=verdict, finished=time.time(), report_md=md, report_html=html)
        ctx.log("=" * 60)
        ctx.log("VERDICT: %s  (%s)" % (verdict, status))
        for r in results:
            ctx.log("  %-12s %-5s %s" % (r.name, r.status, r.metrics.get("summary", "")[:110]))
        ctx.log("Report: %s" % (html or md or run_dir))
        ctx.close()
        if getattr(args, "json", False):
            from .analysis import triage
            print(json.dumps(triage(run_dir), ensure_ascii=False, indent=1, default=str))
    if aborted:
        return 3
    return EXIT.get(verdict, 3)
