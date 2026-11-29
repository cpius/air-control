#!/usr/bin/env python3
"""Find the Moon in the C8 (585) using the FMA's measured sky mapping (boresight.py JSON).

Candidates are FMA (664) pixel positions for the Moon; for each, the 664 model from boresight.py
(m = a + K u + b tau) gives the register RA/Dec that puts the Moon there NOW; guarded goto; one 585
frame; report the fraction of the frame on lunar surface. Stops at the first hit.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/c8find.py --model frames/boresight_east.json \
        --centre 362,157 --radius 75 --n 8 --side east --out frames/c8find
"""
import argparse, datetime as dt, json, math, os, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session
import planetephem as pe

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--model", required=True); ap.add_argument("--fma", default="ZWO ASI664MC")
ap.add_argument("--centre", required=True, help="x,y FMA cells"); ap.add_argument("--radius", type=float, default=75)
ap.add_argument("--n", type=int, default=8); ap.add_argument("--include-centre", action="store_true")
ap.add_argument("--side", required=True, choices=["west", "east"]); ap.add_argument("--ha-margin", type=float, default=0.05)
ap.add_argument("--exp", type=float, default=0.005); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--out", required=True)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.out, exist_ok=True)
KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)

md = json.load(open(a.model))["cams"][a.fma]
K = np.array(md["K"]); av = np.array(md["a"]); bv = np.array(md["b"]); t0 = md["t0"]; Ki = np.linalg.inv(K)

m = Air(a.host, 4400, timeout=15)
def mcall(n, p=None):
    global m
    for k in range(3):
        try: return m.call(n, p or [], timeout=15)
        except Exception as e:
            time.sleep(0.5); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
info = lambda: mcall("scope_get_info")["result"]

def goto(ra, dec):
    i = info()
    if i["pier_side"] != a.side: raise SystemExit("ABORT: pier_side %r != %r" % (i["pier_side"], a.side))
    ha = ((i["sidereal_time"] - ra + 12) % 24) - 12
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin):
        raise SystemExit("ABORT: target HA %+.3f h too close to / across the register meridian" % ha)
    m.drain_events(); mcall("scope_goto", [ra % 24, dec]); t1 = time.time()
    while time.time() - t1 < 40:
        time.sleep(0.6); st = info()
        done = any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events())
        near = abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02
        if done or (near and time.time() - t1 > 1.5): break
    mcall("scope_set_track_mode", ["Lunar"]); mcall("scope_set_track_state", [True]); time.sleep(0.8)
    if info()["pier_side"] != a.side: raise SystemExit("ABORT: pier side changed during the goto")

def register_for_pixel(p, t):
    mo = pe.body("moon", dt.datetime.fromtimestamp(t, dt.timezone.utc))
    u = Ki @ (np.array(p) - av - bv * (t - t0))           # Moon - register, sky deg (dRA cos dec, dDec)
    dec = mo["dec"] - u[1]
    ra = mo["ra_h"] - u[0] / math.cos(math.radians(mo["dec"])) / 15.0
    return ra, dec

s = Session(a.host, KEY, with_mount=False)
try:
    st = s.c("get_camera_state")
    if not (isinstance(st, dict) and st.get("name") == "ZWO ASI585MC Air" and st.get("state") != "close"):
        s.c("stop_exposure"); s.c("close_camera"); time.sleep(1.5); s.c("get_connected_cameras")
        say("open 585 ->", s.c("open_camera", ["ZWO ASI585MC Air"])); time.sleep(2)
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8)
    s.c("set_camera_bin", [2]); s.set_exp(a.exp, a.gain)
    cx, cy = [float(v) for v in a.centre.split(",")]
    cands = ([(cx, cy)] if a.include_centre else []) + [(cx + a.radius * math.cos(2 * math.pi * k / a.n), cy + a.radius * math.sin(2 * math.pi * k / a.n)) for k in range(a.n)]
    for k, p in enumerate(cands):
        ra, dec = register_for_pixel(p, time.time() + 6)
        goto(ra, dec)
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time()
        while time.time() - t < 20:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): break
            time.sleep(0.25)
        time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
        raw = next(iter(files.values())); w, h = hdr["width"], hdr["height"]
        img = np.frombuffer(raw, dtype=np.uint16).reshape(h, w).astype(np.float64)
        bias = np.percentile(img, 1); frac = float((img - bias > 5000).mean())
        lo, hi = np.percentile(img, 1), np.percentile(img, 99.9)
        fn = os.path.join(a.out, "c8find_%02d.png" % k)
        cv2.imwrite(fn, cv2.resize((np.clip((img - lo) / max(hi - lo, 1), 0, 1) * 255).astype(np.uint8), (w // 2, h // 2)))
        say("cand %d: Moon at FMA (%.0f,%.0f) -> reg RA %.5f Dec %+.4f | C8 lunar fraction %.3f  p99.9 %.0f  -> %s" % (
            k, p[0], p[1], ra, dec, frac, hi - bias, os.path.basename(fn)))
        if frac > 0.05:
            say("FOUND: Moon in the C8 with the Moon at FMA cell (%.0f,%.0f)" % p); break
finally:
    s.close()
