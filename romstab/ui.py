"""UI automation (uiautomator) and the JSON flow engine used to drive benchmark apps.

Everything here is non-interactive so an AI agent can drive any app step by step:
  dump -> find element -> tap -> wait -> screenshot -> extract text.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
import xml.etree.ElementTree as ET

from .adb import AdbError

FLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flows")
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


# ============================================================ low level helpers
def dump(adb, retries=3):
    """Return list of UI nodes, or None if uiautomator could not dump (e.g. busy 3D rendering)."""
    for _ in range(retries):
        try:
            out = adb.shell("rm -f /data/local/tmp/romstab_ui.xml; "
                            "uiautomator dump --compressed /data/local/tmp/romstab_ui.xml >/dev/null 2>&1; "
                            "cat /data/local/tmp/romstab_ui.xml 2>/dev/null", timeout=45)
        except AdbError:
            out = ""
        s = out.find("<?xml")
        if s < 0:
            s = out.find("<hierarchy")
        if s >= 0:
            try:
                return _parse(ET.fromstring(out[s:].strip()))
            except ET.ParseError:
                pass
        time.sleep(1.5)
    return None


def _parse(root):
    nodes = []
    for i, n in enumerate(root.iter("node")):
        a = n.attrib
        m = _BOUNDS.match(a.get("bounds", ""))
        b = tuple(int(x) for x in m.groups()) if m else (0, 0, 0, 0)
        nodes.append({"i": i, "text": a.get("text", ""), "desc": a.get("content-desc", ""),
                      "id": a.get("resource-id", ""), "cls": a.get("class", "").split(".")[-1],
                      "pkg": a.get("package", ""), "clickable": a.get("clickable") == "true",
                      "enabled": a.get("enabled") != "false", "scrollable": a.get("scrollable") == "true",
                      "checked": a.get("checked") == "true", "bounds": b,
                      "center": ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)})
    return nodes


def find(nodes, key, pattern, nth=0):
    rx = re.compile(pattern)
    hits = []
    for n in nodes or []:
        short_id = n["id"].split("/")[-1] if n.get("id") else ""
        vals = {"text": [n["text"]], "desc": [n["desc"]], "id": [n["id"]],
                "any": [n["text"], n["desc"], short_id]}[key]
        if any(v and rx.search(v) for v in vals):
            w = n["bounds"][2] - n["bounds"][0]
            h = n["bounds"][3] - n["bounds"][1]
            if w > 0 and h > 0:
                hits.append(n)
    return hits[nth] if len(hits) > nth else None


def compact(nodes, show_all=False):
    out = []
    for n in nodes or []:
        if show_all or n["text"] or n["desc"] or n["clickable"] or n["scrollable"]:
            out.append({"i": n["i"], "text": n["text"], "desc": n["desc"], "id": n["id"].split("/")[-1],
                        "cls": n["cls"], "click": n["clickable"], "xy": list(n["center"])})
    return out


def joined_text(nodes):
    return " | ".join(v for n in nodes or [] for v in (n["text"], n["desc"]) if v)


def tap_xy(adb, x, y):
    adb.shell("input tap %d %d" % (x, y), timeout=20)


def input_text(adb, value):
    adb.shell("input text " + shlex.quote(str(value).replace(" ", "%s")), timeout=20)


def resolve_xy(x, y, size):
    w, h = size
    fx, fy = float(x), float(y)
    if 0 < fx <= 1 and 0 < fy <= 1:
        return int(fx * w), int(fy * h)
    return int(fx), int(fy)


def key(adb, name):
    k = str(name)
    if not k.isdigit() and not k.startswith("KEYCODE_"):
        k = "KEYCODE_" + k.upper()
    adb.shell("input keyevent " + k, timeout=20)


def screenshot(adb, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return adb.screencap(path)


def launch(adb, pkg):
    out = adb.shell("monkey -p %s -c android.intent.category.LAUNCHER 1 2>&1" % pkg, timeout=30)
    return "Events injected: 1" in out


def top_activity(adb):
    out = adb.shell("dumpsys activity activities | grep -m1 -E 'topResumedActivity|mResumedActivity|ResumedActivity'",
                    timeout=30)
    m = re.search(r"u\d+ (\S+/\S+)", out)
    return m.group(1).rstrip("}") if m else ""


def screen_size(adb):
    out = adb.shell("wm size", timeout=15)
    m = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2340)


def swipe_dir(adb, direction, size, ms=300):
    w, h = size
    cx, cy = w // 2, h // 2
    d = {"up": (cx, int(h * .75), cx, int(h * .28)), "down": (cx, int(h * .28), cx, int(h * .75)),
         "left": (int(w * .85), cy, int(w * .15), cy), "right": (int(w * .15), cy, int(w * .85), cy)}[direction]
    adb.shell("input swipe %d %d %d %d %d" % (d + (ms,)), timeout=20)


def selector(st):
    for k in ("text", "desc", "id", "any"):
        if k in st:
            return k, st[k]
    return None, None


# =================================================================== flow engine
def list_flows(extra_dirs=()):
    names = {}
    for d in (FLOW_DIR,) + tuple(extra_dirs):
        if os.path.isdir(d):
            for f in sorted(os.listdir(d)):
                if f.endswith(".json"):
                    try:
                        with open(os.path.join(d, f), encoding="utf-8") as fh:
                            js = json.load(fh)
                        names[f[:-5]] = {"path": os.path.join(d, f), "package": js.get("package"),
                                         "description": js.get("description", "")}
                    except (OSError, ValueError):
                        pass
    return names


def load_flow(name_or_path):
    cands = [name_or_path, os.path.join("flows", name_or_path + ".json"), os.path.join(FLOW_DIR, name_or_path + ".json")]
    for c in cands:
        if os.path.isfile(c):
            with open(c, encoding="utf-8") as f:
                flow = json.load(f)
            flow.setdefault("name", os.path.splitext(os.path.basename(c))[0])
            flow["_path"] = os.path.abspath(c)
            return flow
    raise FileNotFoundError(name_or_path)


def _dismiss_usb_popup(adb, nodes):
    """Dismiss Android's modal 'Select USB mode' chooser if a transient USB reset popped it over the app."""
    if nodes and any(n.get("text") == "Select USB mode" for n in nodes):
        try:
            key(adb, "BACK")
            time.sleep(0.6)
            return dump(adb, retries=1)
        except AdbError:
            pass
    return nodes


def _matches_cond(adb, nodes, cond):
    if not cond:
        return False
    if "top" in cond:
        top = top_activity(adb)
        if top and re.search(cond["top"], top):
            return True
    ck, cpat = selector(cond)
    if ck and nodes is not None and find(nodes, ck, cpat) is not None:
        return True
    return False


def _scroll_container(adb, nodes, size, direction="up"):
    """Scroll inside a UIAutomator scrollable container if present, otherwise full-screen swipe."""
    scr = next((n for n in (nodes or []) if n.get("scrollable") and (n["bounds"][3] - n["bounds"][1]) > 200), None)
    if scr:
        x1, y1, x2, y2 = scr["bounds"]
        cx = (x1 + x2) // 2
        if direction == "down":
            sy1, sy2 = int(y1 + (y2 - y1) * 0.24), int(y1 + (y2 - y1) * 0.78)
        else:
            sy1, sy2 = int(y1 + (y2 - y1) * 0.78), int(y1 + (y2 - y1) * 0.22)
        adb.shell("input swipe %d %d %d %d 300" % (cx, sy1, cx, sy2), timeout=20)
    else:
        swipe_dir(adb, direction, size, 300)


def _guarded_sleep(ctx, sec, res, watch_pkgs=()):
    t0 = time.time()
    last_hb = res.get("_last_hb", t0)
    gstate = res.setdefault("_guard_state", {})
    while time.time() - t0 < sec:
        if watch_pkgs:
            hot, reason = ctx.check_safety_guard(gstate)
            if hot:
                res["thermal_cutoff"] = reason
                for wp in watch_pkgs:
                    ctx.adb.shell("am force-stop %s 2>/dev/null" % wp, timeout=15)
                return False, "safety guard (%s)" % reason
            now = time.time()
            if now - last_hb >= 20.0:
                last_hb = now
                res["_last_hb"] = now
                ctx.heartbeat("bench:%s" % res.get("name", "flow"), now - res.get("_t0", now))
                ctx.ensure_awake()
        rem = sec - (time.time() - t0)
        time.sleep(min(2.5, max(0.05, rem)))
    return True, None


def _wait_for(ctx, st, pkg, res, require_alive=False, alive_pkgs=None):
    adb = ctx.adb
    k, pat = selector(st)
    timeout = float(st.get("timeout", 30))
    pollv = float(st.get("poll", 3))
    gone = bool(st.get("gone"))
    home_pkg = ctx.home_package() if require_alive else None
    watch_pkgs = list(alive_pkgs or ([pkg] if pkg else []))
    gstate = res.setdefault("_guard_state", {})
    home_hits = 0
    t0 = time.time()
    last_hb = res.get("_last_hb", t0)
    while True:
        if require_alive:
            hot, reason = ctx.check_safety_guard(gstate)
            if hot:
                res["thermal_cutoff"] = reason
                for wp in watch_pkgs:
                    adb.shell("am force-stop %s 2>/dev/null" % wp, timeout=15)
                return False, "safety guard (%s)" % reason
            now = time.time()
            if now - last_hb >= 20.0:
                last_hb = now
                res["_last_hb"] = now
                ctx.heartbeat("bench:%s" % res.get("name", "flow"), now - res.get("_t0", t0), timeout)
                ctx.ensure_awake()
        nodes = _dismiss_usb_popup(adb, dump(adb, retries=1))
        hit = find(nodes, k, pat, int(st.get("nth", 0))) if nodes is not None else None
        if nodes is not None and (bool(hit) != gone):
            return True, "ditemukan setelah %.0fs" % (time.time() - t0)
        if require_alive and watch_pkgs:
            if not any(adb.shell("pidof %s" % wp, timeout=15).strip() for wp in watch_pkgs):
                res["crashed"] = True
                return False, "proses %s mati (crash?)" % "/".join(watch_pkgs)
            if home_pkg:
                top = top_activity(adb)
                if top and top.split("/")[0] == home_pkg:
                    home_hits += 1
                    if home_hits >= 3:
                        res["crashed"] = True
                        return False, "app kembali ke launcher (%s) sebelum selesai (crash/exit?)" % home_pkg
                else:
                    home_hits = 0
        if time.time() - t0 > timeout:
            return False, "timeout %.0fs menunggu %s=%r" % (timeout, k, pat)
        time.sleep(pollv)


def _step(ctx, pkg, st, shots_dir, res):
    adb = ctx.adb
    act = st.get("action")
    if act == "launch":
        ctx.ensure_awake()
        p = st.get("package", pkg)
        ok = launch(adb, p)
        return ok, p
    if act == "stop":
        adb.shell("am force-stop %s" % st.get("package", pkg))
        return True, None
    if act == "sleep":
        sec = float(st.get("sec", 1))
        if sec > 10:
            return _guarded_sleep(ctx, sec, res, res.get("_alive_pkgs") or ([pkg] if pkg else []))
        time.sleep(sec)
        return True, None
    if act == "key":
        key(adb, st["key"])
        time.sleep(float(st.get("after", 0.8)))
        return True, st["key"]
    if act == "swipe":
        swipe_dir(adb, st.get("dir", "up"), ctx.screen, int(st.get("ms", 300)))
        time.sleep(float(st.get("after", 0.8)))
        return True, None
    if act == "tap_xy":
        x, y = resolve_xy(st["x"], st["y"], ctx.screen)
        tap_xy(adb, x, y)
        time.sleep(float(st.get("after", 1)))
        return True, "%d,%d" % (x, y)
    if act == "text":
        input_text(adb, st["value"])
        return True, None
    if act == "tap":
        ctx.ensure_awake()
        k, pat = selector(st)
        timeout = float(st.get("timeout", 20))
        max_sc = int(st.get("max_scroll", 4))
        scrolls = 0
        t0 = time.time()
        while True:
            nodes = _dismiss_usb_popup(adb, dump(adb, retries=1))
            if st.get("skip_if") and _matches_cond(adb, nodes, st["skip_if"]):
                return True, "dilewati (skip_if terpenuhi)"
            n = find(nodes, k, pat, int(st.get("nth", 0))) if nodes else None
            if n:
                tap_xy(adb, *n["center"])
                time.sleep(float(st.get("after", 1.5)))
                return True, "tap %r @%s" % (n["text"] or n["desc"] or n["id"], n["center"])
            if time.time() - t0 > timeout:
                if "fallback_xy" in st:
                    fx, fy = resolve_xy(st["fallback_xy"][0], st["fallback_xy"][1], ctx.screen)
                    tap_xy(adb, fx, fy)
                    time.sleep(float(st.get("after", 1.5)))
                    return True, "fallback_xy @(%d,%d) setelah selector %s=%r timeout" % (fx, fy, k, pat)
                return False, "elemen %s=%r tidak ditemukan" % (k, pat)
            if st.get("scroll") and nodes is not None and scrolls < max_sc * 2:
                sdir = "up" if scrolls < max_sc else "down"
                _scroll_container(adb, nodes, ctx.screen, sdir)
                scrolls += 1
            time.sleep(float(st.get("poll", 1.5)))
    if act == "wait":
        return _wait_for(ctx, st, pkg, res)
    if act == "monitor_until":
        return _wait_for(ctx, st, pkg, res, require_alive=True, alive_pkgs=res.get("_alive_pkgs"))
    if act == "screenshot":
        path = os.path.join(shots_dir, "%s.png" % st.get("name", "shot_%d" % int(time.time())))
        if screenshot(adb, path):
            res["screenshots"].append(path)
            return True, path
        return False, "screencap gagal"
    if act == "extract":
        nodes = dump(adb)
        text = joined_text(nodes)
        res["final_text"] = text[:3000]
        got = 0
        for name, rx in st.get("fields", {}).items():
            m = re.search(rx, text)
            if m:
                res["extracted"][name] = m.group(1).replace(",", "")
                got += 1
        return (got > 0 or not st.get("require")), "%d field" % got
    return False, "action tidak dikenal: %s" % act


def run_flow(ctx, flow, shots_dir):
    pkg = flow.get("package")
    now = time.time()
    res = {"name": flow.get("name"), "package": pkg, "ok": True, "steps": [], "extracted": {},
           "screenshots": [], "crashed": False, "_alive_pkgs": flow.get("alive_packages"),
           "_t0": now, "_last_hb": now, "_guard_state": {}}
    os.makedirs(shots_dir, exist_ok=True)
    for i, st in enumerate(flow.get("steps", [])):
        act = st.get("action")
        opt = bool(st.get("optional"))
        t0 = time.time()
        try:
            ok, info = _step(ctx, pkg, st, shots_dir, res)
        except AdbError as e:
            ok, info = False, "adb: %s" % e
        except (KeyError, re.error) as e:
            ok, info = False, "flow salah tulis: %s" % e
        res["steps"].append({"i": i, "action": act, "ok": ok, "info": info, "sec": round(time.time() - t0, 1)})
        ctx.log("  flow[%d] %s: %s %s" % (i, act, "ok" if ok else ("lewati" if opt else "GAGAL"), info or ""))
        if not ok and not opt:
            res["ok"] = False
            res["failed_step"] = i
            res["error"] = info
            p = os.path.join(shots_dir, "%s_fail_step%d.png" % (res["name"], i))
            if screenshot(ctx.adb, p):
                res["screenshots"].append(p)
            nodes = dump(ctx.adb)
            if nodes is not None:
                up = os.path.join(shots_dir, "%s_fail_step%d_ui.json" % (res["name"], i))
                with open(up, "w", encoding="utf-8") as f:
                    json.dump(compact(nodes), f, ensure_ascii=False, indent=1)
                res["ui_dump"] = up
            break
    return res
