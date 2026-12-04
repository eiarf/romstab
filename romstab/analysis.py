"""AI-oriented post-run analysis: compact triage, run-to-run comparison, and log search."""
from __future__ import annotations

import json
import os
import re
from collections import deque

from .context import STATUS_ORDER
from .report import HINTS, SEV_RANK, _load, _rss_growth, _series


def _find_context(path, needle, ctx_lines=4):
    if not needle or not os.path.isfile(path):
        return []
    key = needle.strip()[:120]
    before = deque(maxlen=ctx_lines)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.rstrip("\r\n")
                if key in s:
                    out = list(before) + [">>> " + s]
                    for _ in range(ctx_lines):
                        nxt = f.readline()
                        if not nxt:
                            break
                        out.append(nxt.rstrip("\r\n"))
                    return out
                before.append(s)
    except OSError:
        pass
    return []


def triage(run_dir, max_events=25, context_lines=3):
    """Return a single token-efficient diagnostic dict for AI agents."""
    meta, res, events, samples = _load(run_dir)
    props = meta.get("props", {})
    results = res.get("results", [])
    verdict = res.get("verdict", "?")
    ser = _series(samples, meta.get("topology", {}))
    rss = _rss_growth(ser)

    blockers, majors = [], []
    sanity_m = next((r.get("metrics", {}) for r in results if r.get("test") == "sanity"), {})
    selinux = sanity_m.get("selinux")
    tags = props.get("ro.build.tags", "")
    if selinux and selinux.lower() != "enforcing":
        blockers.append("SELinux = %s (wajib Enforcing untuk rilis stabil)" % selinux)
    if sanity_m.get("services_restarting"):
        blockers.append("Init service restart-loop: " + ", ".join(sanity_m["services_restarting"]))
    if "test-keys" in tags:
        majors.append("Build masih menggunakan test-keys (%s), bukan release-keys" % tags)

    failed_tests = []
    for r in results:
        if r["status"] in ("FAIL", "ERROR", "WARN"):
            notes = [n for n in r.get("notes", []) if n["level"] != "info"]
            for n in notes:
                msg = "%s: %s" % (r["name"], n["msg"])
                if n["level"] == "fail" and msg not in blockers:
                    blockers.append(msg)
                elif n["level"] in ("warn", "error") and msg not in majors:
                    majors.append(msg)
            m = r.get("metrics", {})
            keep = {k: m[k] for k in ("summary", "restarted_processes", "dropbox_new", "thermal_window",
                                      "freq", "scenarios", "radios", "flows", "wake_fail", "integrity_mismatch",
                                      "sensors", "bluetooth", "gnss", "audio")
                    if k in m and m[k]}
            failed_tests.append({
                "name": r["name"], "test": r["test"], "status": r["status"],
                "duration_s": r.get("duration_s"), "notes": notes, "metrics": keep,
            })

    non_info = [e for e in events if SEV_RANK.get(e["sev"], 0) >= 1]
    non_info.sort(key=lambda e: (-SEV_RANK.get(e["sev"], 0), -e.get("count", 0)))
    top_events = []
    logcat_p = os.path.join(run_dir, "logcat.txt")
    dmesg_p = os.path.join(run_dir, "dmesg.txt")
    for idx, e in enumerate(non_info[:max_events]):
        ex = e["examples"][0] if e.get("examples") else ""
        ctx = []
        if idx < 10 and context_lines > 0 and ex:
            src_p = dmesg_p if os.path.isfile(dmesg_p) and ex.startswith("[") else logcat_p
            ctx = _find_context(src_p, ex, context_lines)
        top_events.append({
            "sev": e["sev"], "cat": e["cat"], "key": e["key"], "count": e["count"],
            "tests": e.get("tests", {}), "hint": HINTS.get(e["cat"], ""),
            "example": ex, "log_context": ctx,
        })

    max_temps = {k: round(max(v for _, v in pts), 1) for k, pts in ser["temp"].items() if pts}
    max_th = max((s.get("th_status") or 0 for s in samples if not s.get("offline")), default=0)

    shots_d = os.path.join(run_dir, "shots")
    db_d = os.path.join(run_dir, "dropbox")
    shots = [os.path.join(shots_d, f) for f in sorted(os.listdir(shots_d))] if os.path.isdir(shots_d) else []
    dbs = [os.path.join(db_d, f) for f in sorted(os.listdir(db_d))] if os.path.isdir(db_d) else []

    actions = []
    cats = {e["cat"] for e in non_info}
    if "avc" in cats:
        actions.append("Periksa tabel SELinux denials (`cat=avc`) dan tambahkan rule sepolicy yang tepat di device tree.")
    if cats & {"linker", "init_service", "vintf", "hal_died"}:
        actions.append("Cek kecocokan proprietary-files.txt / vendor blobs, shim libraries, dan VINTF manifest.")
    if cats & {"native_crash", "kernel_panic", "watchdog", "unexpected_reboot"} or dbs:
        actions.append("Inspeksi crash dump di folder dropbox/ dan konteks logcat/dmesg pada `top_events`.")
    if any(r["test"] == "bench" and r["status"] in ("WARN", "FAIL") for r in results):
        actions.append("Jika benchmark UI gagal klik tombol, lihat PNG & *_ui.json di shots/, lalu kalibrasi flow dengan `romstab ui dump --json`.")

    release_ready = (verdict == "PASS" and (selinux or "").lower() == "enforcing" and "test-keys" not in tags)
    return {
        "run_dir": os.path.abspath(run_dir),
        "verdict": verdict,
        "run_status": res.get("status", "?"),
        "release_ready": release_ready,
        "device": {
            "model": props.get("ro.product.model", "?"),
            "codename": props.get("ro.product.device", "?"),
            "fingerprint": props.get("ro.build.fingerprint", ""),
            "android": props.get("ro.build.version.release", ""),
            "security_patch": props.get("ro.build.version.security_patch", ""),
            "build_type": props.get("ro.build.type", ""),
            "tags": tags,
            "selinux": selinux,
            "root": meta.get("root") or "none",
            "transport": meta.get("transport", "?"),
        },
        "counts": {
            "tests_total": len(results),
            "tests_pass": sum(1 for r in results if r["status"] == "PASS"),
            "tests_warn": sum(1 for r in results if r["status"] == "WARN"),
            "tests_fail": sum(1 for r in results if r["status"] in ("FAIL", "ERROR")),
            "unique_critical": sum(1 for e in non_info if e["sev"] == "critical"),
            "unique_error": sum(1 for e in non_info if e["sev"] == "error"),
            "unique_avc": sum(1 for e in non_info if e["cat"] == "avc"),
            "unique_warn": sum(1 for e in non_info if e["sev"] == "warn" and e["cat"] != "avc"),
        },
        "blockers_p0": blockers[:25],
        "majors_p1": majors[:25],
        "failed_or_warned_tests": failed_tests,
        "top_events": top_events,
        "telemetry": {
            "max_temps_c": max_temps,
            "max_thermal_status": max_th,
            "core_rss_growth_mb_pct": {k: {"start_mb": a, "end_mb": b, "delta_pct": p} for k, (a, b, p) in rss.items()},
        },
        "artifacts": {
            "report_md": os.path.join(run_dir, "report.md"),
            "report_html": os.path.join(run_dir, "report.html"),
            "dropbox": dbs[:20],
            "screenshots": shots[:20],
        },
        "next_actions": actions,
    }


def _extract_kpis(run_dir):
    meta, res, events, samples = _load(run_dir)
    ser = _series(samples, meta.get("topology", {}))
    k = {
        "critical_events": sum(e["count"] for e in events if e["sev"] == "critical"),
        "error_events": sum(e["count"] for e in events if e["sev"] == "error"),
        "avc_unique": sum(1 for e in events if e["cat"] == "avc"),
        "avc_total": sum(e["count"] for e in events if e["cat"] == "avc"),
    }
    for tname, pts in ser["temp"].items():
        if pts:
            k["max_%s_c" % tname] = round(max(v for _, v in pts), 1)
    for r in res.get("results", []):
        t, m = r.get("test"), r.get("metrics", {})
        if t == "io":
            for f in ("seq_write_mb_s", "seq_read_mb_s"):
                if m.get(f) is not None:
                    k["io_" + f] = m[f]
        elif t == "memory":
            if m.get("retention_pct") is not None:
                k["memory_retention_pct"] = m["retention_pct"]
            if m.get("min_mem_available_mb") is not None:
                k["min_mem_available_mb"] = m["min_mem_available_mb"]
        elif t == "sleep":
            if m.get("drain_pct_per_h") is not None:
                k["sleep_drain_pct_per_h"] = m["drain_pct_per_h"]
        elif t == "ui_render":
            for sname, sd in (m.get("scenarios") or {}).items():
                if sd.get("jank_pct") is not None:
                    k["jank_pct:" + sname] = sd["jank_pct"]
        elif t == "cpu":
            for cl, fd in (m.get("freq") or {}).items():
                if fd.get("sustained_pct") is not None:
                    k["cpu_sustained_pct:" + cl.split("@")[0]] = fd["sustained_pct"]
        elif t == "thermal_loop":
            if m.get("stability_pct") is not None:
                k["thermal_loop_stability_pct"] = m["stability_pct"]
        elif t == "bench":
            for fn, fd in (m.get("flows") or {}).items():
                for ek, ev in (fd.get("extracted") or {}).items():
                    try:
                        k["bench:%s.%s" % (fn, ek)] = float(ev)
                    except (TypeError, ValueError):
                        pass
    return meta, res, k


def compare(base_dir, cand_dir):
    """Compare baseline vs candidate run directories (e.g. Stock ROM vs Custom ROM, or Build N-1 vs N)."""
    b_meta, b_res, b_kpi = _extract_kpis(base_dir)
    c_meta, c_res, c_kpi = _extract_kpis(cand_dir)
    b_map = {r["name"]: r for r in b_res.get("results", [])}
    c_map = {r["name"]: r for r in c_res.get("results", [])}
    regressions, improvements, table = [], [], []
    for name in dict.fromkeys(list(b_map) + list(c_map)):
        br, cr = b_map.get(name), c_map.get(name)
        bs = br["status"] if br else "-"
        cs = cr["status"] if cr else "-"
        table.append({
            "name": name, "base_status": bs, "cand_status": cs,
            "base_summary": (br or {}).get("metrics", {}).get("summary", ""),
            "cand_summary": (cr or {}).get("metrics", {}).get("summary", ""),
        })
        if bs in STATUS_ORDER and cs in STATUS_ORDER and bs != "SKIP" and cs != "SKIP":
            bi, ci = STATUS_ORDER.index(bs), STATUS_ORDER.index(cs)
            if ci > bi:
                regressions.append({"name": name, "from": bs, "to": cs})
            elif ci < bi:
                improvements.append({"name": name, "from": bs, "to": cs})
    deltas = {}
    for key in sorted(set(b_kpi) | set(c_kpi)):
        bv, cv = b_kpi.get(key), c_kpi.get(key)
        d = round(cv - bv, 2) if isinstance(bv, (int, float)) and isinstance(cv, (int, float)) else None
        deltas[key] = {"base": bv, "cand": cv, "delta": d}
    return {
        "baseline": {"run_dir": os.path.abspath(base_dir), "verdict": b_res.get("verdict"),
                     "fingerprint": b_meta.get("props", {}).get("ro.build.fingerprint", "")},
        "candidate": {"run_dir": os.path.abspath(cand_dir), "verdict": c_res.get("verdict"),
                      "fingerprint": c_meta.get("props", {}).get("ro.build.fingerprint", "")},
        "regressions": regressions,
        "improvements": improvements,
        "tests": table,
        "metrics": deltas,
    }


def search_logs(run_dir, pattern=None, cat=None, source="all", context=2, limit=30):
    """Cross-platform log/event search so AI agents don't struggle with shell quoting or huge files."""
    hits = []
    rx = re.compile(pattern, re.I) if pattern else None
    if cat or not rx:
        ep = os.path.join(run_dir, "events.jsonl")
        if os.path.isfile(ep):
            with open(ep, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if cat and e.get("cat") != cat:
                        continue
                    if rx and not rx.search(e.get("msg", "") + " " + e.get("key", "")):
                        continue
                    hits.append({"source": "events.jsonl", "test": e.get("test"), "sev": e.get("sev"),
                                 "cat": e.get("cat"), "line": e.get("msg", "")})
                    if len(hits) >= limit:
                        return {"count": len(hits), "hits": hits}
        if not rx:
            return {"count": len(hits), "hits": hits}

    files = []
    if source in ("all", "logcat"):
        files.append(("logcat.txt", os.path.join(run_dir, "logcat.txt")))
    if source in ("all", "dmesg"):
        files.append(("dmesg.txt", os.path.join(run_dir, "dmesg.txt")))
    for label, path in files:
        if not os.path.isfile(path):
            continue
        before = deque(maxlen=max(0, context))
        with open(path, encoding="utf-8", errors="replace") as f:
            for lineno, raw in enumerate(f, 1):
                s = raw.rstrip("\r\n")
                if rx.search(s):
                    after = []
                    for _ in range(max(0, context)):
                        nxt = f.readline()
                        if not nxt:
                            break
                        after.append(nxt.rstrip("\r\n"))
                    hits.append({"source": label, "lineno": lineno, "line": s,
                                 "before": list(before), "after": after})
                    before.clear()
                    if len(hits) >= limit:
                        return {"count": len(hits), "hits": hits}
                else:
                    before.append(s)
    return {"count": len(hits), "hits": hits}
