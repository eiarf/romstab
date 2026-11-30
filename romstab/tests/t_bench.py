"""Benchmark tests driven by JSON UI flows (3DMark, Geekbench, AnTuTu, or your own)."""
from __future__ import annotations

import os
import time

from ..apks import CATALOG, PKG_TO_KEY, ensure_package
from ..ui import load_flow, run_flow


def bench(ctx, res, p):
    raw_flows = p["flows"]
    flows = [f.strip() for f in raw_flows.split(",") if f.strip()] if isinstance(raw_flows, str) else list(raw_flows)
    ctx.refresh_installed()
    ctx.ensure_awake()
    ran, out = 0, {}
    fallback_added = False
    idx = 0
    while idx < len(flows):
        name = flows[idx]
        idx += 1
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
                if src == "play_or_cache" and ctx.auto_fetch and not fallback_added and "antutu" not in flows:
                    fallback_added = True
                    flows.append("antutu")
                    msg = "%s (%s) tidak tersedia & auto_fetch aktif -> fallback otomatis ke antutu" % (fname, pkg)
                    ctx.log("  [fallback] " + msg)
                    res.info(msg)
                    continue
                hint = ("jalankan `python -m romstab apks fetch --apps %s`" % key
                        if src == "official_direct"
                        else "simpan APK/bundle di folder `apks/` atau jalankan `romstab apks play-install --apps %s`" % key)
                res.info("%s: app %s belum terinstall (%s), dilewati" % (fname, pkg, hint))
                continue
        elif pkg:
            # Ensure hardware-matched companion plugins (e.g. antutu_3d_lite on zeroflte) are installed too.
            ensure_package(ctx, pkg, apks_dir=ctx.apks_dir,
                           auto_install=(ctx.install_apks != "off"),
                           auto_fetch=ctx.auto_fetch, allow_play=False)
        ran += 1
        ctx.ensure_awake()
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
            res.warn("%s: dihentikan lebih awal oleh safety guard (%s)" % (fname, r["thermal_cutoff"]))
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
            for wp in flow.get("alive_packages") or [pkg]:
                ctx.sh("am force-stop %s 2>/dev/null" % wp)
            time.sleep(2)
    res.metrics["flows"] = out
    if not ran:
        res.skip("Tidak ada app benchmark yang terinstall untuk flow: %s" % ", ".join(flows))
    res.metrics["summary"] = "; ".join(
        "%s %s %s" % (k, "EARLY-STOP" if v.get("thermal_cutoff") else ("OK" if v["ok"] else "GAGAL"),
                      " ".join("%s=%s" % kv for kv in v["extracted"].items()))
        for k, v in out.items())


TESTS = {
    "bench": {"func": bench, "defaults": {"flows": "3dmark_wildlife_stress", "stop_after": True},
              "desc": "Benchmark pihak ketiga lewat UI flow (3DMark Wild Life Stress, Geekbench, AnTuTu, flow custom)"},
}
