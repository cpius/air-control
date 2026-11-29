#!/usr/bin/env python3
"""The rig dashboard: weather, focus, preview, commands out, messages in.

Reads what `recorder.py` writes and serves it as a page that refreshes itself.
Nothing here talks to the Air -- it is strictly a reader, so it can be left
running across an Air restart, a power cycle, or a crash of whatever tool was
driving, and it will simply pick the story back up. That separation is the
point: the dashboard must never be able to disturb the session it is watching.

/adc is a separate page for turning the ADC: the live colour error from
planetary/adclive.py (adc-<date>.jsonl in the data dir) and its Saturn crops.

Panes, in the order they matter at 2 a.m.:

    sky        conditions now, the 30-minute outlook, radar, Sun and Moon
    dew heater the corrector ring: dewctl's duty, watts, margin, and why it is blocked
    focus      the most recent sweep: V-curve, per-step measurements, closeups
    preview    the recent frames off the camera, newest first, paged
    air link   Wi-Fi signal, quality, band and frequency, reply round trips
    traffic    one timeline: every request sent to the Air (round trip, result or
               error) and every message it sent back, filterable by subsystem
    guiding    the guide graph and RMS, when rig/guidelog.py is recording

`--root` bounds what may be served. Image paths arrive from a log file and are
resolved against it, so a path outside the root is refused rather than read;
without that the page would be an arbitrary local-file reader on the LAN.

    python3 dashboard/dashboard.py                       # http://localhost:8765
    python3 dashboard/dashboard.py --port 9000 --bind 0.0.0.0    # reachable from the phone
    python3 dashboard/dashboard.py --once > state.json   # one state dump, no server
"""

import argparse
import datetime
import glob
import heapq
import http.server
import json
import mimetypes
import os
import socketserver
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from airlog import add_log_args, configure_logging, get_logger

log = get_logger("dash")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.expanduser("~/ASICAP")
DATA = os.path.join(ROOT, "dashboard", "data")

MAX_COMMANDS = 300         # newest kept; the log on disk stays complete
MAX_EVENTS_PER_DEVICE = 120
WEATHER_TTL = 300          # seconds; Open-Meteo updates on ~15-minute steps
DEVICE_ORDER = ["mount", "camera", "guide", "focuser", "solver", "system", "app", "other"]
# Hidden from the commands pane: the 4700 handshake every connection makes, and
# read-only status polls. Still in the log on disk.
POLL_METHODS = {"get_verify_str", "verify_client", "pi_is_verified",
                "get_power_supply", "get_camera_state", "get_app_state",
                "pi_station_state"}    # antennatest polls it; the link tiles show what it says
MAX_GUIDE_STEPS = 900      # ~1 h at one guide frame every 4 s
GUIDE_EVENTS = {"StartGuiding", "GuidingStopped", "StarLost", "StarSelected", "SettleBegin",
                "SettleDone", "StartCalibration", "CalibrationComplete", "CalibrationFailed",
                "LockPositionSet", "LockPositionLost", "GuidingDithered", "Paused", "Resumed", "Alert"}


# ---------------------------------------------------------------------------
# Reading the event log
# ---------------------------------------------------------------------------

def _logs(data_dir):
    return sorted(glob.glob(os.path.join(data_dir, "events-*.jsonl")))


def read_events(data_dir, tail_bytes=6_000_000):
    """Newest log file, last `tail_bytes` of it, parsed.

    Tailing rather than reading whole: a night of guiding at 2 Hz is a few
    hundred thousand lines, and the dashboard only ever shows the recent end.
    A partial first line from landing mid-record is dropped.
    """
    files = _logs(data_dir)
    if not files:
        return [], None
    path = files[-1]
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > tail_bytes:
            f.seek(size - tail_bytes)
            f.readline()
        raw = f.read()
    rows = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows, path


def build_commands(rows):
    """Pair each request with its reply. Unmatched requests are still in flight
    (or were never answered), which is exactly what you want to see."""
    out, index = [], {}
    for r in rows:
        k = r.get("kind")
        if k == "cmd":
            e = {"t": r.get("t"), "port": r.get("port"), "id": r.get("id"),
                 "method": r.get("method"), "params": r.get("params"),
                 "device": r.get("device"), "state": "pending",
                 "dt": None, "result": None, "error": None}
            index[(r.get("port"), r.get("id"))] = e
            out.append(e)
        elif k == "reply":
            e = index.get((r.get("port"), r.get("id")))
            if e is None:                     # reply whose request predates the tail
                e = {"t": r.get("t"), "port": r.get("port"), "id": r.get("id"),
                     "method": r.get("method"), "params": None,
                     "device": r.get("device")}
                out.append(e)
            e["dt"] = r.get("dt")
            e["state"] = "ok" if r.get("ok") else "error"
            e["result"] = r.get("result")
            e["error"] = r.get("error")
            e["code"] = r.get("code")
        elif k == "note":
            out.append({"t": r.get("t"), "device": r.get("device"), "state": "note",
                        "method": r.get("text"), "params": None, "dt": None})
    # Status polls (dewctl: 5 calls per 15 s tick) would otherwise push every
    # real command out of the newest MAX_COMMANDS. Errors stay visible.
    keep = [e for e in out if e.get("method") not in POLL_METHODS or e.get("state") == "error"]
    return keep[-MAX_COMMANDS:], len(out) - len(keep)


def build_feedback(rows):
    """Events grouped by subsystem, newest last, with the chatty ones counted."""
    by = {d: [] for d in DEVICE_ORDER}
    noise = {}
    for r in rows:
        if r.get("kind") != "event":
            continue
        d = r.get("device", "other")
        if r.get("event") == "Station":
            # The Air's Wi-Fi signal, every ~6 s. Older logs filed it under camera and not as
            # chatter; the link tiles show it now, so in the timeline it is routine system noise.
            d, r = "system", dict(r, noisy=True)
        by.setdefault(d, [])
        if r.get("noisy"):
            key = (d, r.get("event"))
            noise[key] = noise.get(key, 0) + 1
        by[d].append({"t": r.get("t"), "event": r.get("event"),
                      "data": r.get("data"), "noisy": bool(r.get("noisy")),
                      "port": r.get("port"), "air_time": r.get("air_time")})
    return ({d: v[-MAX_EVENTS_PER_DEVICE:] for d, v in by.items() if v},
            {"%s/%s" % k: v for k, v in noise.items()},
            {d: len(v) for d, v in by.items() if v})


# ---------------------------------------------------------------------------
# Wi-Fi link: how well the Air hears the router. A dropped scope_move ["none"]
# leaves the mount slewing, so this is a safety reading (see rig/wifi.py).
#   signal     the Air's own 4700 "Station" event, {"sig_lev": dBm}, every ~6 s
#              while anything holds a 4700 socket -- nothing has to ask for it
#   band/freq  only in a pi_station_state reply, so as fresh as the last tool
#              that asked (rig/wifi.py state, rig/antennatest.py). The band only
#              moves with pi_set_5g plus the phone step, so an old reading is
#              probably still right; the page prints when it was taken.
#   reply ms   round trips of every recorded reply, the link as the tools feel it
# ---------------------------------------------------------------------------

LINK_SERIES = 150          # ~15 min of Station events
LINK_WINDOW_S = 600        # reply latency and timeouts over the last 10 min
_station = {"key": None, "reply": None}


def _channel(freq):
    try:
        f = int(freq)
    except (TypeError, ValueError):
        return None
    if f == 2484:
        return 14
    if 2412 <= f <= 2472:
        return (f - 2407) // 5
    if 5000 <= f <= 5900:
        return (f - 5000) // 5
    return None


def _station_reply_before(data_dir, max_files=10):
    """Newest ok pi_station_state reply in the logs BEFORE today's, cached on their mtimes.
    Only lines naming the method are parsed, so a 17 MB guiding night costs a substring scan."""
    files = _logs(data_dir)[:-1][-max_files:]
    key = tuple((p, os.path.getmtime(p)) for p in files)
    if key == _station["key"]:
        return _station["reply"]
    found = None
    for p in reversed(files):
        with open(p, "rb") as f:
            for line in f:
                if b'"pi_station_state"' not in line or b'"reply"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("ok") and isinstance(r.get("result"), dict) and r["result"].get("freq"):
                    found = r
        if found:
            break
    _station["key"], _station["reply"] = key, found
    return found


def build_link(rows, data_dir=DATA):
    sys.path.insert(0, os.path.join(HERE, "..", "rig"))
    from wifi import band, quality          # the one copy of the dBm thresholds

    series, reply = [], None
    for r in rows:
        if r.get("kind") == "event" and r.get("event") == "Station":
            s = (r.get("data") or {}).get("sig_lev")
            if s is not None:
                series.append([r.get("t"), s])
        elif (r.get("kind") == "reply" and r.get("method") == "pi_station_state" and r.get("ok")
              and isinstance(r.get("result"), dict)):
            reply = r
            if r["result"].get("sig_lev") is not None:
                series.append([r.get("t"), r["result"]["sig_lev"]])
    series.sort(key=lambda p: p[0] or "")
    reply = reply or _station_reply_before(data_dir)
    if not series and not reply:
        return None

    st = (reply or {}).get("result") or {}
    freq = st.get("freq")
    sig_t, sig = series[-1] if series else (None, None)

    # Round trips and timeouts over the last LINK_WINDOW_S, per port.
    cut = time.time() - LINK_WINDOW_S
    rtt, timeouts = {}, 0
    for r in rows:
        if r.get("kind") != "reply" or (_epoch(r.get("t")) or 0) < cut:
            continue
        if r.get("ok") and r.get("dt") is not None:
            rtt.setdefault(str(r.get("port")), []).append(r["dt"])
        elif "timeout" in str(r.get("error") or "").lower():
            timeouts += 1
    med = {p: {"ms": round(1000 * sorted(v)[len(v) // 2]), "n": len(v)} for p, v in rtt.items()}

    return {
        "sig": sig, "sig_t": sig_t, "sig_age_s": _age(sig_t),
        "grade": quality(sig, freq) if sig is not None else "",
        "series": series[-LINK_SERIES:],
        "freq": freq, "band": band(freq) if freq else None, "channel": _channel(freq),
        "ssid": st.get("ssid"), "ip": st.get("ip"),
        "station_t": (reply or {}).get("t"),
        "rtt": med, "timeouts": timeouts, "window_s": LINK_WINDOW_S,
    }


# ---------------------------------------------------------------------------
# Guiding: the Air's PHD2-style GuideStep events (rig/guidelog.py keeps a 4400
# connection open while it guides so they reach the log). Distances are ARCSEC.
# ---------------------------------------------------------------------------

def _rms(xs):
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return (sum((x - m) ** 2 for x in xs) / len(xs)) ** 0.5


def build_guide(rows):
    """Guide steps (newest MAX_GUIDE_STEPS), RMS over the last 50 and 200 steps, and the guide events
    that matter (start/stop, star lost, settle, calibration) -- the app's guide graph and log, from the
    event log. A new run starts wherever the frame counter goes backwards."""
    steps, events, state, run = [], [], None, 0
    last_frame = None
    for r in rows:
        k = r.get("kind")
        if k == "reply" and r.get("method") == "get_app_state" and isinstance(r.get("result"), str):
            state = {"t": r.get("t"), "state": r["result"]}
            continue
        if k != "event":
            continue
        ev, d = r.get("event"), r.get("data") or {}
        if ev == "GuideStep":
            fr = d.get("Frame")
            if last_frame is not None and fr is not None and fr < last_frame:
                run += 1
            last_frame = fr
            rd, dd = d.get("RADirection") or "", d.get("DECDirection") or ""
            steps.append({"t": r.get("t"), "frame": fr, "run": run,
                          "ra": d.get("RADistanceRaw"), "dec": d.get("DECDistanceRaw"),
                          "ra_ms": (d.get("RADuration") or 0) * (-1 if rd.startswith("W") else 1) if rd and rd != "null" else 0,
                          "dec_ms": (d.get("DECDuration") or 0) * (-1 if dd.startswith("S") else 1) if dd and dd != "null" else 0,
                          "snr": d.get("SNR"), "mass": d.get("StarMass"),
                          "settle": bool(d.get("IsSettle")), "dither": bool(d.get("IsDither"))})
        elif ev in GUIDE_EVENTS:
            events.append({"t": r.get("t"), "event": ev, "data": d})
    steps = steps[-MAX_GUIDE_STEPS:]

    def stats(n):
        cur = [s for s in steps[-n:] if s["run"] == (steps[-1]["run"] if steps else 0)
               and not s["settle"] and not s["dither"] and s["ra"] is not None and s["dec"] is not None]
        ra, de = [s["ra"] for s in cur], [s["dec"] for s in cur]
        if len(cur) < 3:
            return None
        r, d = _rms(ra), _rms(de)
        snr = [s["snr"] for s in cur if s["snr"] is not None]
        return {"n": len(cur), "ra_rms": r, "dec_rms": d, "tot_rms": (r * r + d * d) ** 0.5,
                "ra_mean": sum(ra) / len(ra), "dec_mean": sum(de) / len(de),
                "ra_peak": max(abs(x) for x in ra), "dec_peak": max(abs(x) for x in de),
                "snr": sum(snr) / len(snr) if snr else None}
    return {"steps": steps, "events": events[-40:], "state": state,
            "stats50": stats(50), "stats200": stats(200),
            "last_t": steps[-1]["t"] if steps else None}


# ---------------------------------------------------------------------------
# Focus
# ---------------------------------------------------------------------------

def find_focus_run(rows, roots):
    """Most recent sweep: an explicit artifact record wins, else newest on disk."""
    for r in reversed(rows):
        if r.get("kind") == "artifact" and r.get("artifact") == "focus_run":
            if os.path.isdir(r.get("path", "")):
                return r["path"]
    best, best_m = None, -1
    for root in roots:
        for j in glob.glob(os.path.join(root, "**", "step*.json"), recursive=True):
            d = os.path.dirname(j)
            m = os.path.getmtime(j)
            if m > best_m:
                best, best_m = d, m
    return best


def read_focus_run(d):
    """Star sweeps (focus.py: star_width_px, smaller is better) and planet sweeps (lib/focusrun.py: a generic
    `score` + `higher_is_better`, e.g. planetfocus sharpness) alike. Each step gets `value` -- the number the pane
    plots -- and the run says which way is better; two rounds at one position are averaged for the curve."""
    if not d or not os.path.isdir(d):
        return None
    steps = []
    for j in sorted(glob.glob(os.path.join(d, "step*.json"))):
        try:
            rec = json.load(open(j))
        except Exception:
            continue
        png = j[:-5] + ".png"
        score = rec.get("score")
        steps.append({
            "step": rec.get("step"), "label": rec.get("label"),
            "position": rec.get("focuser", rec.get("requested")),
            "requested": rec.get("requested"),
            "width_px": rec.get("star_width_px"), "peak": rec.get("peak"),
            "flux": rec.get("flux"), "score": score,
            "value": score if "higher_is_better" in rec else rec.get("star_width_px"),
            "higher_is_better": rec.get("higher_is_better"),
            "metric": rec.get("metric"), "unit": rec.get("unit"),
            "jump_px": rec.get("jump_px"), "rejected": rec.get("rejected"),
            "exposure_s": rec.get("exposure_s"), "gain": rec.get("gain"),
            "star": [rec.get("star_x"), rec.get("star_y")],
            "time": rec.get("time"),
            "png": png if os.path.exists(png) else None,
        })
    steps.sort(key=lambda s: (s["position"] is None, s["position"] or 0, s["step"] or 0))
    generic = next((s for s in steps if s["higher_is_better"] is not None), None)
    higher = bool(generic["higher_is_better"]) if generic else False
    metric = (generic["metric"] or "score") if generic else "star width"
    unit = (generic["unit"] or "") if generic else "px"
    good = [s for s in steps if isinstance(s["value"], (int, float)) and not s["rejected"]]
    best = (max if higher else min)(good, key=lambda s: s["value"]) if good else None
    byp = {}
    for s in good:
        byp.setdefault(s["position"], []).append(s["value"])
    curve = [[p, sum(v) / len(v)] for p, v in sorted(byp.items()) if p is not None]
    summary = {}
    try:
        summary = json.load(open(os.path.join(d, "summary.json")))
    except Exception:
        pass
    sheet = next((p for p in (os.path.join(d, "sweep.jpg"),
                              os.path.join(d, "sweep.png")) if os.path.exists(p)), None)
    vertex = _vertex([(p, -v if higher else v) for p, v in curve])
    return {
        "dir": d, "name": os.path.basename(d.rstrip("/")),
        "mtime": datetime.datetime.fromtimestamp(os.path.getmtime(d)).isoformat(
            timespec="seconds"),
        "steps": steps, "n": len(steps),
        "rejected": sum(1 for s in steps if s["rejected"]),
        "best": best, "contact_sheet": sheet, "curve": curve,
        "metric": metric, "unit": unit, "higher_is_better": higher,
        "metric_label": "%s, %s is better" % (metric, "higher" if higher else "smaller"),
        "vertex": summary.get("vertex") if summary.get("vertex") is not None else vertex,
        "parked": summary.get("parked"), "finished": summary.get("finished", bool(summary)),
    }


def _vertex(pts):
    """Parabola through the minimum and its neighbours -- the same estimate
    focus.py makes, recomputed here so the pane is readable on its own."""
    pts = sorted(p for p in pts if p[0] is not None and p[1] is not None)
    if len(pts) < 3:
        return None
    i = min(range(len(pts)), key=lambda k: pts[k][1])
    i = max(1, min(len(pts) - 2, i))
    (x1, y1), (x2, y2), (x3, y3) = pts[i - 1], pts[i], pts[i + 1]
    d = (x1 - x2) * (x1 - x3) * (x2 - x3)
    if d == 0:
        return None
    a = (x3 * (y2 - y1) + x2 * (y1 - y3) + x1 * (y3 - y2)) / d
    b = (x3 * x3 * (y1 - y2) + x2 * x2 * (y3 - y1) + x1 * x1 * (y2 - y3)) / d
    if a == 0:
        return None
    return round(-b / (2 * a), 1)


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

PREVIEW_EXT = (".jpg", ".jpeg", ".png")
MAX_PREVIEWS = 300         # newest first; the pane pages back through these


def find_previews(rows, roots, limit=MAX_PREVIEWS):
    """Preview frames, newest first. The pane shows as many as fit and pages
    back through the rest.

    Two sources, merged by time: frames a tool announced with
    rec.artifact("preview", ...), which carry its meta, and the newest images
    anywhere under the roots, which catch every tool that does not announce.
    An announced frame replaces its own glob hit; a path announced twice is
    one frame, since the file on disk only holds the later one.
    """
    announced = {}
    for r in rows:                        # oldest first: the last announcement wins
        if r.get("kind") == "artifact" and r.get("artifact") == "preview":
            announced[os.path.abspath(r.get("path", ""))] = r
    found = {}
    for root in roots:
        for ext in PREVIEW_EXT:
            for p in glob.glob(os.path.join(root, "**", "*" + ext), recursive=True):
                # Skip the log directory only -- dashboard/demo is legitimate
                # sample data and must stay findable.
                if os.path.join("dashboard", "data") + os.sep in p:
                    continue
                try:
                    found[os.path.abspath(p)] = os.path.getmtime(p)
                except OSError:
                    continue      # deleted between the glob and the stat
    for p, r in announced.items():        # may sit outside the roots' glob
        if p in found or os.path.exists(p):
            found[p] = _epoch(r.get("t")) or found.get(p) or 0
    out = []
    for p, m in heapq.nlargest(limit, found.items(), key=lambda kv: kv[1]):
        r = announced.get(p)
        out.append({"path": p, "meta": r.get("meta") if r else None,
                    "t": r.get("t") if r else
                    datetime.datetime.fromtimestamp(m).isoformat(timespec="seconds")})
    return out


def _epoch(iso):
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Weather, cached so the page can poll freely without hammering the API
# ---------------------------------------------------------------------------

_wx = {"at": 0, "data": None}
_wx_lock = threading.Lock()


def weather(force=False):
    with _wx_lock:
        if not force and _wx["data"] and time.time() - _wx["at"] < WEATHER_TTL:
            return _wx["data"]
    try:
        import weather as wx
        d = wx.snapshot(with_radar=True)
    except Exception as e:
        log.warn("weather fetch failed: %s", e)
        d = (_wx["data"] or {}) | {"error": str(e), "stale": True}
    with _wx_lock:
        _wx["at"], _wx["data"] = time.time(), d
    return d


# ---------------------------------------------------------------------------
# Dew heater: what ~/ASICAP/tools/dewctl.py logs, one line per 15 s tick
# ---------------------------------------------------------------------------

DEW_GLOB = os.path.join(ROOT, "telemetry", "*", "dew.jsonl")
DEW_RUN_GAP_S = 120        # a longer gap between ticks starts a new dewctl run
DEW_POINTS = 400           # chart points; a night of 15 s ticks is ~1700 rows
_dew = {"key": None, "data": None}


def read_dew(pattern=DEW_GLOB, tail_bytes=1_500_000):
    """The latest dewctl run: its newest record plus a thinned series for the chart.

    dewctl names the file by the date the run STARTED, so after midnight the
    newest file by mtime is still tonight's. --dry-run rows are skipped: they
    never reached the Shelly.
    """
    files = glob.glob(pattern)
    if not files:
        return None
    path = max(files, key=os.path.getmtime)
    st = os.stat(path)
    if _dew["key"] == (path, st.st_mtime, st.st_size):
        return _dew["data"]
    with open(path, "rb") as f:
        f.seek(max(0, st.st_size - tail_bytes))
        lines = f.read().splitlines()[1 if st.st_size > tail_bytes else 0:]
    rows = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not r.get("dry_run") and _epoch(r.get("t")) is not None:
            rows.append(r)
    start = 0
    for i in range(len(rows) - 1, 0, -1):
        if _epoch(rows[i]["t"]) - _epoch(rows[i - 1]["t"]) > DEW_RUN_GAP_S:
            start = i
            break
    rows = rows[start:]
    data = None
    if rows:
        step = max(1, -(-len(rows) // DEW_POINTS))
        data = {"file": path, "last": rows[-1],
                "age_s": round(time.time() - _epoch(rows[-1]["t"]), 1),
                "run_start": rows[0]["t"], "ticks": len(rows),
                "series": [{k: r.get(k) for k in ("t", "duty", "want", "apower", "margin")}
                           for r in rows[::step] + ([rows[-1]] if (len(rows) - 1) % step else [])]}
    _dew["key"], _dew["data"] = (path, st.st_mtime, st.st_size), data
    return data


# ---------------------------------------------------------------------------

def build_state(data_dir=DATA, roots=(ROOT,), with_weather=True):
    rows, path = read_events(data_dir)
    fb, noise, counts = build_feedback(rows)
    commands, polls_hidden = build_commands(rows)
    focus_dir = find_focus_run(rows, roots)
    previews = find_previews(rows, roots)
    last = rows[-1].get("t") if rows else None
    return {
        "now": datetime.datetime.now().isoformat(timespec="seconds"),
        "log": {"file": path, "rows": len(rows), "last_record": last,
                "age_s": _age(last)},
        "weather": weather() if with_weather else None,
        "dew": read_dew(),
        "commands": commands, "polls_hidden": polls_hidden,
        "feedback": fb, "noise": noise, "event_counts": counts,
        "device_order": DEVICE_ORDER,
        "link": build_link(rows, data_dir),
        "focus": read_focus_run(focus_dir),
        "guide": build_guide(rows),
        "preview": previews[0] if previews else None,     # snapshot.py reads this
        "previews": previews,
        "sessions": [r for r in rows if r.get("kind") == "session"][-5:],
    }


# ---------------------------------------------------------------------------
# ADC page: planetary/adclive.py appends one row per reading to adc-<date>.jsonl
# ---------------------------------------------------------------------------

MAX_ADC_ROWS = 3000        # ~3 h at one reading every 4 s


def read_adc(data_dir, date=None):
    """Readings and status lines from adc-<date>.jsonl (default: today, else the newest file)."""
    files = sorted(glob.glob(os.path.join(data_dir, "adc-*.jsonl")))
    if date:
        path = os.path.join(data_dir, "adc-%s.jsonl" % date)
    else:
        path = os.path.join(data_dir, "adc-%s.jsonl" % datetime.date.today().isoformat())
        if not os.path.exists(path) and files:
            path = files[-1]
    out = {"date": os.path.basename(path)[4:-6], "dates": [os.path.basename(f)[4:-6] for f in files],
           "readings": [], "status": None}
    if not os.path.exists(path):
        return out
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue                     # a half-written last line while adclive appends
    out["readings"] = [r for r in rows if r.get("kind") == "reading"][-MAX_ADC_ROWS:]
    st = [r for r in rows if r.get("kind") == "status"]
    out["status"] = st[-1] if st else None
    return out


def _age(iso):
    if not iso:
        return None
    try:
        return round((datetime.datetime.now()
                      - datetime.datetime.fromisoformat(iso)).total_seconds(), 1)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    data_dir = DATA
    roots = (ROOT,)
    server_version = "asicap-dashboard/1"

    def log_message(self, fmt, *a):
        log.trace("http %s", fmt % a)

    def _send(self, code, body, ctype="application/json", extra=None,
              cache="no-store"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass          # the page navigated away mid-response; not a fault

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            f = os.path.join(HERE, "dashboard.html")
            if not os.path.exists(f):
                return self._send(500, "dashboard.html missing next to dashboard.py",
                                  "text/plain")
            return self._send(200, open(f, "rb").read(), "text/html; charset=utf-8")
        if u.path == "/api/state":
            try:
                return self._send(200, json.dumps(
                    build_state(self.data_dir, self.roots), default=str))
            except Exception as e:
                log.warn("state build failed: %s", e)
                return self._send(500, json.dumps({"error": str(e)}))
        if u.path == "/img":
            q = urllib.parse.parse_qs(u.query)
            return self._image(q.get("p", [""])[0], versioned="t" in q)
        if u.path in ("/adc", "/adc.html"):
            f = os.path.join(HERE, "adc.html")
            if not os.path.exists(f):
                return self._send(500, "adc.html missing next to dashboard.py", "text/plain")
            return self._send(200, open(f, "rb").read(), "text/html; charset=utf-8")
        if u.path == "/api/adc":
            date = urllib.parse.parse_qs(u.query).get("date", [""])[0]
            if date and not (len(date) == 10 and date[4] == date[7] == "-"
                             and date.replace("-", "").isdigit()):
                return self._send(400, json.dumps({"error": "date must be YYYY-MM-DD"}))
            try:
                return self._send(200, json.dumps(read_adc(self.data_dir, date or None), default=str))
            except Exception as e:
                log.warn("adc read failed: %s", e)
                return self._send(500, json.dumps({"error": str(e)}))
        return self._send(404, json.dumps({"error": "not found"}))

    def _image(self, p, versioned=False):
        """Serve a local image, but only from inside a configured root.

        The paths come out of a log file, so they are not trusted input. Both
        the root and the target are realpath'd before comparison so a symlink
        or a ../ cannot walk out.

        `versioned` means the page put the frame's timestamp in the URL, so a
        rewrite of the file is a new URL and the browser may keep this one --
        paging the preview strip then does not re-download every frame.
        """
        if not p:
            return self._send(400, json.dumps({"error": "no path"}))
        real = os.path.realpath(p)
        if not any(real.startswith(os.path.realpath(r) + os.sep) for r in self.roots):
            log.warn("refused image outside root: %s", real)
            return self._send(403, json.dumps({"error": "outside root"}))
        if not os.path.isfile(real):
            return self._send(404, json.dumps({"error": "no such file"}))
        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        if not ctype.startswith("image/"):
            return self._send(415, json.dumps({"error": "not an image"}))
        with open(real, "rb") as f:
            return self._send(200, f.read(), ctype,
                              cache="private, max-age=86400" if versioned else "no-store")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--bind", default="127.0.0.1",
                   help="0.0.0.0 to reach it from the phone on the balcony")
    p.add_argument("--data", default=DATA, help="where recorder.py writes")
    p.add_argument("--root", action="append", default=None,
                   help="directory images may be served from (repeatable)")
    p.add_argument("--once", action="store_true", help="dump one state as JSON and exit")
    p.add_argument("--no-weather", action="store_true")
    add_log_args(p)
    a = p.parse_args()
    configure_logging(a)
    roots = tuple(os.path.realpath(os.path.expanduser(r)) for r in (a.root or [ROOT]))

    if a.once:
        print(json.dumps(build_state(a.data, roots, not a.no_weather),
                         indent=1, default=str))
        return 0

    Handler.data_dir, Handler.roots = a.data, roots
    if not a.no_weather:                 # warm the cache before the first request
        threading.Thread(target=weather, daemon=True).start()
    with Server((a.bind, a.port), Handler) as srv:
        log.info("dashboard on http://%s:%d  (data %s, roots %s)",
                 a.bind if a.bind != "0.0.0.0" else "localhost", a.port,
                 a.data, ", ".join(roots))
        if a.bind == "127.0.0.1":
            log.info("bind 0.0.0.0 to open it to the phone on the LAN")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
