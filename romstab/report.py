"""Builds report.md and a self-contained report.html (inline SVG charts) from a run directory."""
from __future__ import annotations

import html
import json
import os
import time

SEV_RANK = {"info": 0, "warn": 1, "error": 2, "critical": 3}
STATUS_ICON = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌", "ERROR": "💥", "SKIP": "⏭️"}
COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4", "#f032e6", "#9a6324"]

HINTS = {
    "avc": "Tambahkan rule sepolicy di device tree (jangan permissive). audit2allow cukup dijadikan referensi, lalu rapikan dengan label/type yang benar.",
    "native_crash": "Lihat tombstone (folder dropbox/ di run ini atau /data/tombstones), lalu symbolize pakai `stack`/`ndk-stack` dengan out/target/product/<device>/symbols.",
    "java_crash": "Cari 'FATAL EXCEPTION' di logcat.txt untuk stacktrace lengkap.",
    "anr": "Cek dropbox *_anr / bugreport. Penyebab umum: binder call ke HAL yang hang atau main thread menunggu I/O.",
    "init_service": "Service vendor crash/restart. Cek blob yang tidak cocok, lib hilang (kategori linker), atau SELinux (avc) untuk service itu.",
    "linker": "Library hilang/symbol tidak cocok. Periksa proprietary-files.txt, shim, dan kecocokan versi blob dengan firmware/vendor.",
    "vintf": "HAL belum terdaftar atau belum dideklarasikan. Cek manifest.xml / compatibility_matrix dan pastikan servicenya benar-benar start.",
    "kernel_panic": "Ambil console-ramoops (dropbox SYSTEM_LAST_KMSG) lalu cek driver/kernel config. Ini blocker P0.",
    "kernel_bug": "BUG/lockup/hung task di kernel. Cek dmesg.txt di sekitar waktu event.",
    "kernel_warn": "WARN() kernel. Tidak selalu fatal, tapi sering menandakan driver bermasalah.",
    "storage": "Error filesystem/UFS: ada risiko korupsi data! Cek driver f2fs/ext4, flag fstab, dan firmware UFS/eMMC.",
    "subsystem_crash": "Firmware modem/ADSP/WLAN crash (SSR). Pastikan firmware base cocok dengan blob vendor.",
    "gpu_fault": "GPU fault/hang. Cek kecocokan driver GPU (blob) dengan KGSL/Mali di kernel.",
    "hal_died": "HAL mati. Cek tombstone & avc untuk proses HAL tersebut.",
    "binder": "Masalah binder (transaksi gagal / thread pool habis). Cari proses yang memblokir.",
    "watchdog": "system_server watchdog. Biasanya HAL/binder hang. Lihat dropbox system_server_watchdog.",
    "system_restart": "Soft reboot (system_server mati). Ini blocker P0.",
    "unexpected_reboot": "Reboot tak terduga. Lihat dropbox/unexpected_reboot_* (SYSTEM_LAST_KMSG) dan sys.boot.reason.",
    "device_offline": "Device hilang dari adb (reboot, hang, atau masalah USB).",
    "usb_disconnect": "Koneksi USB/adb sempat reset sesaat lalu pulih otomatis. Cek driver USB gadget kernel (dwc3/phy), drop VBUS saat beban tinggi, atau kabel USB.",
    "thermal_shutdown": "Shutdown karena suhu. Cek thermal config/HAL.",
    "rescue_party": "Rescue Party aktif karena crash berulang. Ini blocker P0.",
    "media_error": "Error codec/media. Cek media_codecs*.xml, blob Codec2/OMX, dan avc untuk mediacodec.",
    "camera_error": "Error kamera. Cek blob camera provider, avc kamera, dan versi firmware.",
    "audio_error": "Error audio HAL. Cek mixer_paths, audio_policy, dan blob audio.",
    "display_error": "Error SurfaceFlinger/HWC. Cek blob display/composer dan overlay config.",
    "ril_error": "Error RIL/IMS. Cek blob modem/IMS dan carrier config.",
    "lmk_kill": "Banyak LMK kill. Tuning ro.lmk.*, ukuran zram, atau swappiness.",
}


def _load(run_dir):
    def rj(name, default):
        p = os.path.join(run_dir, name)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        return default
    meta = rj("meta.json", {})
    results = rj("results.json", {"verdict": "?", "results": []})
    events = rj("events_summary.json", [])
    samples = []
    sp = os.path.join(run_dir, "samples.jsonl")
    if os.path.isfile(sp):
        with open(sp, encoding="utf-8") as f:
            for line in f:
                try:
                    samples.append(json.loads(line))
                except ValueError:
                    pass
    return meta, results, events, samples


def _dur(s):
    s = int(s or 0)
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return "%dj%02dm" % (h, m) if h else "%dm%02ds" % (m, s)


def _ts(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"


def _md_escape(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


# ================================================================== series
def _series(samples, topology):
    out = {"temp": {}, "freq": {}, "gpu": {}, "bat": {}, "mem": {}, "rss": {}}
    for s in samples:
        if s.get("offline"):
            continue
        t = s["t"]
        for k, v in (s.get("temps") or {}).items():
            if k in ("battery", "skin", "cpu", "gpu"):
                out["temp"].setdefault(k, []).append((t, v))
        for name, cl in (topology or {}).items():
            vals = [s["cpu"][c] for c in cl["cpus"] if c in s.get("cpu", {}) and s.get("online", {}).get(c, True)]
            if vals:
                out["freq"].setdefault(name, []).append((t, sum(vals) / len(vals) / 1000.0))
        if "gpu_busy" in s:
            out["gpu"].setdefault("gpu busy %", []).append((t, s["gpu_busy"]))
        if "gpu_clk" in s:
            v = s["gpu_clk"]
            out["gpu"].setdefault("gpu MHz", []).append((t, v / 1e6 if v > 1e5 else v))
        lv = (s.get("bat") or {}).get("level")
        if lv is not None:
            out["bat"].setdefault("battery %", []).append((t, lv))
        ma = (s.get("mem") or {}).get("MemAvailable")
        if ma:
            out["mem"].setdefault("MemAvailable MB", []).append((t, ma / 1024.0))
        for k, v in (s.get("rss") or {}).items():
            out["rss"].setdefault(k, []).append((t, v / 1024.0))
    return out


def svg_chart(title, series, t0, phases, unit=""):
    series = [(n, pts) for n, pts in series.items() if pts]
    if not series:
        return ""
    W, H, ml, mr, mt, mb = 980, 250, 58, 14, 28, 34
    tmax = max(max(p[0] for p in pts) for _, pts in series) - t0
    tmax = max(tmax, 1)
    vals = [p[1] for _, pts in series for p in pts]
    vmin, vmax = min(vals), max(vals)
    if vmax - vmin < 1e-9:
        vmin, vmax = vmin - 1, vmax + 1
    pad = (vmax - vmin) * 0.08
    vmin, vmax = vmin - pad, vmax + pad

    def X(t):
        return ml + (t - t0) / tmax * (W - ml - mr)

    def Y(v):
        return mt + (1 - (v - vmin) / (vmax - vmin)) * (H - mt - mb)

    o = ['<svg viewBox="0 0 %d %d" class="chart" xmlns="http://www.w3.org/2000/svg">' % (W, H)]
    for j, (a, b, name, st) in enumerate(phases):
        x1, x2 = X(max(a, t0)), X(b)
        if x2 - x1 < 0.5:
            continue
        fill = "#fde2e2" if st == "FAIL" else ("#fff4d6" if st in ("WARN", "ERROR") else ("#f4f4f4" if j % 2 == 0 else "#eaf0f8"))
        o.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="%s"><title>%s (%s)</title></rect>'
                 % (x1, mt, x2 - x1, H - mt - mb, fill, html.escape(name), st))
        if x2 - x1 > 34:
            o.append('<text x="%.1f" y="%d" font-size="9" fill="#777">%s</text>' % (x1 + 2, mt + 10, html.escape(name[:14])))
    for k in range(5):
        v = vmin + (vmax - vmin) * k / 4
        y = Y(v)
        o.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#ddd"/>' % (ml, y, W - mr, y))
        o.append('<text x="%d" y="%.1f" font-size="10" text-anchor="end" fill="#555">%.0f</text>' % (ml - 4, y + 3, v))
    mins = tmax / 60.0
    step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 240) if mins / s <= 12), 480)
    m = 0
    while m <= mins:
        x = X(t0 + m * 60)
        o.append('<text x="%.1f" y="%d" font-size="10" text-anchor="middle" fill="#555">%dm</text>' % (x, H - mb + 14, m))
        m += step
    for idx, (name, pts) in enumerate(series):
        pts = sorted(pts)
        color = COLORS[idx % len(COLORS)]
        seg = []
        segs = [seg]
        for i, (t, v) in enumerate(pts):
            if i and t - pts[i - 1][0] > 60:
                seg = []
                segs.append(seg)
            seg.append("%.1f,%.1f" % (X(t), Y(v)))
        for sg in segs:
            if len(sg) > 1:
                o.append('<polyline fill="none" stroke="%s" stroke-width="1.6" points="%s"/>' % (color, " ".join(sg)))
        o.append('<rect x="%d" y="%d" width="10" height="10" fill="%s"/>' % (ml + 6 + idx * 150, H - 14, color))
        o.append('<text x="%d" y="%d" font-size="11">%s</text>' % (ml + 20 + idx * 150, H - 5, html.escape(name[:20])))
    o.append('<text x="%d" y="16" font-size="13" font-weight="bold">%s%s</text>'
             % (ml, html.escape(title), (" (" + unit + ")") if unit else ""))
    o.append("</svg>")
    return "\n".join(o)


# ================================================================== builders
def _issues(events, sevs):
    return [e for e in events if e["sev"] in sevs and e["cat"] not in ("frame_skip",)]


def _rss_growth(series):
    out = {}
    for k, pts in series["rss"].items():
        if len(pts) >= 4:
            n = max(1, len(pts) // 10)
            a = sum(v for _, v in pts[:n]) / n
            b = sum(v for _, v in pts[-n:]) / n
            out[k] = (round(a), round(b), round(100 * (b - a) / a, 1) if a else 0)
    return out


def generate(run_dir):
    meta, res, events, samples = _load(run_dir)
    props = meta.get("props", {})
    results = res.get("results", [])
    verdict = res.get("verdict", "?")
    topo = meta.get("topology", {})
    ser = _series(samples, topo)
    t0 = meta.get("start") or (samples[0]["t"] if samples else time.time())
    t_end = meta.get("end") or (samples[-1]["t"] if samples else time.time())
    phases = [(r["start"], r["end"], r["name"], r["status"]) for r in results if r.get("start") and r.get("end")]
    crit = _issues(events, ("critical",))
    errs = _issues(events, ("error",))
    warns = [e for e in _issues(events, ("warn",)) if e["cat"] != "avc"]
    avcs = [e for e in events if e["cat"] == "avc"]
    rss = _rss_growth(ser)
    cats = sorted({e["cat"] for e in crit + errs + warns + avcs})
    title = "%s %s (%s)" % (props.get("ro.product.manufacturer", ""), props.get("ro.product.model", "?"),
                            props.get("ro.product.device", "?"))

    # ------------------------------------------------------------- markdown
    L = ["# ROM Stability Report: %s" % title, ""]
    L.append("**VERDICT: %s %s**  (status run: %s)" % (STATUS_ICON.get(verdict, ""), verdict, res.get("status", "?")))
    L.append("")
    L.append("| Item | Nilai |\n|---|---|")
    for k, lbl in (("ro.build.fingerprint", "Fingerprint"), ("ro.build.version.release", "Android"),
                   ("ro.build.version.security_patch", "Security patch"), ("ro.build.type", "Build type"),
                   ("ro.build.tags", "Tags"), ("ro.boot.verifiedbootstate", "Verified boot"),
                   ("gsm.version.baseband", "Baseband")):
        if props.get(k):
            L.append("| %s | `%s` |" % (lbl, _md_escape(props[k])))
    L.append("| Suite | %s |" % (meta.get("suite") or meta.get("tests") or "-"))
    L.append("| Mulai / durasi | %s / %s |" % (_ts(t0), _dur(t_end - t0)))
    L.append("| Root / transport | %s / %s |" % (meta.get("root") or "none", meta.get("transport", "?")))
    L.append("")
    L.append("## Hasil per tes\n")
    L.append("| Tes | Status | Durasi | Ringkasan | C/E/W |\n|---|---|---|---|---|")
    for r in results:
        bs = (r.get("metrics", {}).get("events") or {}).get("by_sev", {})
        L.append("| %s | %s %s | %s | %s | %d/%d/%d |" % (
            r["name"], STATUS_ICON.get(r["status"], ""), r["status"], _dur(r.get("duration_s")),
            _md_escape(r.get("metrics", {}).get("summary", ""))[:160], bs.get("critical", 0), bs.get("error", 0),
            bs.get("warn", 0)))
    L.append("")
    flagged = [(r["name"], n) for r in results for n in r.get("notes", []) if n["level"] != "info"]
    if flagged:
        L.append("## Temuan\n")
        for name, n in flagged:
            L.append("- **%s** [%s] %s" % (name, n["level"], n["msg"]))
        L.append("")

    def issue_table(title_, items, limit=40):
        if not items:
            return
        L.append("## %s (%d unik)\n" % (title_, len(items)))
        L.append("| Sev | Kategori | Key | Jumlah | Tes | Contoh |\n|---|---|---|---|---|---|")
        for e in items[:limit]:
            tests = ", ".join("%s:%d" % kv for kv in sorted(e.get("tests", {}).items(), key=lambda x: -x[1])[:3])
            ex = e["examples"][0] if e.get("examples") else ""
            L.append("| %s | %s | %s | %d | %s | `%s` |" % (e["sev"], e["cat"], _md_escape(e["key"])[:100], e["count"],
                                                         tests, _md_escape(ex)[:160].replace("`", "'")))
        L.append("")

    issue_table("Masalah critical", crit)
    issue_table("Masalah error", errs)
    issue_table("SELinux denials", avcs, 80)
    issue_table("Warning lain", warns, 30)
    th_rows = [(r["name"], r.get("metrics", {}).get("thermal_window", {})) for r in results]
    if any(t for _, t in th_rows):
        L.append("## Thermal per tes\n")
        L.append("| Tes | CPU °C | GPU °C | Skin °C | Battery °C | Status max |\n|---|---|---|---|---|---|")
        for name, t in th_rows:
            L.append("| %s | %s | %s | %s | %s | %s |" % (name, t.get("max_cpu_c", "-"), t.get("max_gpu_c", "-"),
                                                       t.get("max_skin_c", "-"), t.get("max_battery_c", "-"),
                                                       t.get("max_status", "-")))
        L.append("")
    cpu_rows = [(r["name"], r["metrics"].get("freq")) for r in results if r["test"] == "cpu" and r["metrics"].get("freq")]
    if cpu_rows:
        L.append("## CPU sustained (stress)\n")
        L.append("| Tes | Cluster | Max MHz | Awal MHz | Akhir MHz | Sustained % |\n|---|---|---|---|---|---|")
        for name, fq in cpu_rows:
            for cl, f in fq.items():
                L.append("| %s | %s | %s | %s | %s | %s |" % (name, cl, f["max_mhz"], f["first_mhz"], f["last_mhz"],
                                                             f["sustained_pct"]))
        L.append("")
    if rss:
        L.append("## Memori proses inti (indikasi leak)\n")
        L.append("| Proses | RSS awal MB | RSS akhir MB | Perubahan |\n|---|---|---|---|")
        for k, (a, b, pct) in rss.items():
            L.append("| %s | %s | %s | %+.1f%% |" % (k, a, b, pct))
        L.append("")
    hints = [(c, HINTS[c]) for c in cats if c in HINTS]
    if hints:
        L.append("## Saran tindak lanjut\n")
        for c, h in hints:
            L.append("- **%s**: %s" % (c, h))
        L.append("")
    L.append("## File di run ini\n")
    L.append("`logcat.txt`, `dmesg.txt` (kalau root), `samples.jsonl` (telemetri), `events.jsonl`, "
             "`events_summary.json`, `results.json`, `dropbox/` (tombstone/ANR/last_kmsg), `shots/` (screenshot benchmark), "
             "`report.html` (grafik).")
    md = "\n".join(L) + "\n"
    md_path = os.path.join(run_dir, "report.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)

    # ----------------------------------------------------------------- html
    charts = [
        svg_chart("Suhu", ser["temp"], t0, phases, "°C"),
        svg_chart("Frekuensi CPU rata-rata per cluster", ser["freq"], t0, phases, "MHz"),
        svg_chart("GPU", ser["gpu"], t0, phases),
        svg_chart("Baterai", ser["bat"], t0, phases, "%"),
        svg_chart("MemAvailable", ser["mem"], t0, phases, "MB"),
        svg_chart("RSS proses inti", ser["rss"], t0, phases, "MB"),
    ]
    vcol = {"PASS": "#1a7f37", "WARN": "#b58100", "FAIL": "#cf222e", "ERROR": "#8250df"}.get(verdict, "#555")
    H = ["<!doctype html><html><head><meta charset='utf-8'><title>romstab: %s</title>" % html.escape(title),
         "<style>body{font-family:Segoe UI,Roboto,sans-serif;margin:24px;max-width:1040px;color:#222}"
         "table{border-collapse:collapse;width:100%;margin:8px 0 18px;font-size:13px}"
         "td,th{border:1px solid #ddd;padding:4px 6px;vertical-align:top;text-align:left}th{background:#f6f8fa}"
         ".v{display:inline-block;padding:6px 14px;border-radius:6px;color:#fff;font-weight:bold;font-size:20px}"
         ".PASS{color:#1a7f37}.WARN{color:#b58100}.FAIL{color:#cf222e}.ERROR{color:#8250df}.SKIP{color:#777}"
         ".chart{width:100%;height:auto;border:1px solid #eee;margin:6px 0 14px}code{font-size:11px;word-break:break-all}"
         "h2{border-bottom:1px solid #eee;padding-bottom:4px;margin-top:28px}</style></head><body>",
         "<h1>ROM Stability Report</h1><h3>%s</h3>" % html.escape(title),
         "<span class='v' style='background:%s'>%s</span> &nbsp; <small>run: %s, mulai %s, durasi %s</small>"
         % (vcol, verdict, html.escape(str(res.get("status"))), _ts(t0), _dur(t_end - t0)),
         "<table>"]
    for k in ("ro.build.fingerprint", "ro.build.version.release", "ro.build.version.security_patch", "ro.build.type",
              "ro.build.tags", "ro.boot.verifiedbootstate", "gsm.version.baseband"):
        if props.get(k):
            H.append("<tr><th>%s</th><td><code>%s</code></td></tr>" % (k, html.escape(props[k])))
    H.append("<tr><th>suite</th><td>%s</td></tr><tr><th>root / transport</th><td>%s / %s</td></tr></table>"
             % (html.escape(str(meta.get("suite") or meta.get("tests"))), meta.get("root") or "none", meta.get("transport")))
    H.append("<h2>Hasil per tes</h2><table><tr><th>Tes</th><th>Status</th><th>Durasi</th><th>Ringkasan</th><th>C/E/W</th></tr>")
    for r in results:
        bs = (r.get("metrics", {}).get("events") or {}).get("by_sev", {})
        notes = "".join("<br><small class='%s'>[%s] %s</small>" % ("FAIL" if n["level"] == "fail" else "WARN",
                                                                  n["level"], html.escape(n["msg"]))
                        for n in r.get("notes", []) if n["level"] != "info")
        H.append("<tr><td>%s</td><td class='%s'><b>%s</b></td><td>%s</td><td>%s%s</td><td>%d/%d/%d</td></tr>" % (
            html.escape(r["name"]), r["status"], r["status"], _dur(r.get("duration_s")),
            html.escape(r.get("metrics", {}).get("summary", "")), notes, bs.get("critical", 0), bs.get("error", 0),
            bs.get("warn", 0)))
    H.append("</table><h2>Telemetri</h2><p><small>Latar belakang berwarna = fase tes (merah = FAIL, kuning = WARN).</small></p>")
    H.extend(c for c in charts if c)

    def html_issues(title_, items, limit=60):
        if not items:
            return
        H.append("<h2>%s (%d unik)</h2><table><tr><th>Sev</th><th>Kategori</th><th>Key</th><th>#</th><th>Tes</th><th>Contoh</th></tr>"
                 % (html.escape(title_), len(items)))
        for e in items[:limit]:
            tests = ", ".join("%s:%d" % kv for kv in sorted(e.get("tests", {}).items(), key=lambda x: -x[1])[:3])
            ex = e["examples"][0] if e.get("examples") else ""
            H.append("<tr><td class='%s'>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%s</td><td><code>%s</code></td></tr>" % (
                "FAIL" if e["sev"] == "critical" else "WARN", e["sev"], e["cat"], html.escape(e["key"]), e["count"],
                html.escape(tests), html.escape(ex[:300])))
        H.append("</table>")

    html_issues("Masalah critical", crit)
    html_issues("Masalah error", errs)
    html_issues("SELinux denials", avcs, 120)
    html_issues("Warning lain", warns, 40)
    if rss:
        H.append("<h2>Memori proses inti</h2><table><tr><th>Proses</th><th>Awal MB</th><th>Akhir MB</th><th>Δ</th></tr>")
        for k, (a, b, pct) in rss.items():
            H.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%+.1f%%</td></tr>" % (html.escape(k), a, b, pct))
        H.append("</table>")
    if hints:
        H.append("<h2>Saran tindak lanjut</h2><ul>")
        for c, h in hints:
            H.append("<li><b>%s</b>: %s</li>" % (c, html.escape(h)))
        H.append("</ul>")
    H.append("<p><small>Dibuat oleh romstab %s pada %s</small></p></body></html>" % (meta.get("version", ""), _ts(time.time())))
    html_path = os.path.join(run_dir, "report.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(H))
    return md_path, html_path
