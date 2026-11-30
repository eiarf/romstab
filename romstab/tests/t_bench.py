"""Benchmark tests driven by JSON UI flows (3DMark, Geekbench, AnTuTu, or your own)."""
from __future__ import annotations

import os
import time

from ..apks import CATALOG, PKG_TO_KEY, ensure_package
from ..ui import load_flow, run_flow


def bench(ctx, res, p):
    flows = p["flows"]
    if isinstance(flows, str):
        flows = [f.strip() for f in flows.split(",") if f.strip()]
    ctx.refresh_installed()
    ran, out = 0, {}
    for name in flows:
        try:
            flow = load_flow(name)
        except FileNotFoundError:
            res.warn("Flow %s tidak ditemukan" % name)
            continue
        fname = flow.get("name") or os.path.splitext(os.path.basename(name))[0]
        pkg = flow.get("package")
        if pkg and pkg not in ctx.installed:
            ensured = ensure_package(
                ctx, pkg, apks_dir=ctx.apks_dir,
                auto_install=(ctx.install_apks != "off"),
                auto_fetch=ctx.auto_fetch,
                allow_play=ctx.play_install,
            )
            if ensured:
                pkg = ensured
            else:
                key = PKG_TO_KEY.get(pkg, pkg)
                src = CATALOG.get(key, {}).get("source")
                hint = ("jalankan `python -m romstab apks fetch --apps %s`" % key
                        if src == "official_direct"
                        else "simpan APK/bundle di folder `apks/` atau jalankan `romstab apks play-install --apps %s`" % key)
                res.info("%s: app %s belum terinstall (%s), dilewati" % (fname, pkg, hint))
                continue
        elif pkg:
            # Ensure companion plugins (e.g. AnTuTu 3D) are also installed if cached locally.
            key = PKG_TO_KEY.get(pkg, pkg)
            for comp in CATALOG.get(key, {}).get("companion", ()):
                ensure_package(ctx, comp, apks_dir=ctx.apks_dir,
                               auto_install=(ctx.install_apks != "off"),
                               auto_fetch=ctx.auto_fetch, allow_play=False)
        ran += 1
        ctx.log("  flow %s (%s)" % (fname, flow.get("description", "")[:80]))
        t0 = time.time()
        with ctx.stress_power_guard():
            r = run_flow(ctx, flow, os.path.join(ctx.run_dir, "shots"))
        samples = ctx.samples_between(t0, time.time())
        r["thermal"] = ctx.thermal_summary(samples)
        r["freq"] = ctx.freq_analysis(samples)
        r["duration_s"] = round(time.time() - t0)
        out[fname] = r
        if r.get("thermal_cutoff"):
            res.fail("%s: dihentikan oleh rem darurat suhu (%s)" % (fname, r["thermal_cutoff"]))
        elif r.get("crashed"):
            res.fail("%s: app benchmark mati di tengah jalan (crash/GPU driver?)" % fname)
        elif not r["ok"]:
            res.warn("%s: flow gagal di step %s (%s). Kalibrasi: `python -m romstab ui dump`, lalu edit %s"
                     % (fname, r.get("failed_step"), r.get("error"), flow.get("_path")))
        for field, th in (flow.get("thresholds") or {}).items():
            v = r["extracted"].get(field)
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if "warn_below" in th and v < float(th["warn_below"]):
                res.warn("%s: %s = %s (< %s)" % (fname, field, v, th["warn_below"]))
            if "fail_below" in th and v < float(th["fail_below"]):
                res.fail("%s: %s = %s (< %s)" % (fname, field, v, th["fail_below"]))
        if pkg and p.get("stop_after", True):
            ctx.sh("am force-stop %s" % pkg)
            time.sleep(2)
    res.metrics["flows"] = out
    if not ran:
        res.skip("Tidak ada app benchmark yang terinstall untuk flow: %s" % ", ".join(flows))
    res.metrics["summary"] = "; ".join(
        "%s %s %s" % (k, "OK" if v["ok"] else "GAGAL", " ".join("%s=%s" % kv for kv in v["extracted"].items()))
        for k, v in out.items())


TESTS = {
    "bench": {"func": bench, "defaults": {"flows": "3dmark_wildlife_stress", "stop_after": True},
              "desc": "Benchmark pihak ketiga lewat UI flow (3DMark Wild Life Stress, Geekbench, AnTuTu, flow custom)"},
}
