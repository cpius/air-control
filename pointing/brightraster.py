#!/usr/bin/env python3
"""Raster a small alt/az grid with the MAIN camera and report where the field is brightest --
for putting a narrow-field camera (C8 + ASI664, ~20' x 11') on lit windows when its offset
from the finder is unknown. Each point: goto (mount LST + latitude), tracking OFF, one frame.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/brightraster.py --alt 2.63 --az 68.55 \
        --dalt=-0.25,0,0.25,0.5,0.75 --daz=-0.5,-0.25,0,0.25,0.5 --exp 0.5 --gain 300 --bin 2

Ends at the point with the highest p99.9 (or stays at the last point with --stay).
"""
import argparse, json, math, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--alt", type=float, required=True); ap.add_argument("--az", type=float, required=True)
ap.add_argument("--dalt", default="-0.25,0,0.25"); ap.add_argument("--daz", default="-0.25,0,0.25")
ap.add_argument("--exp", type=float, default=0.5); ap.add_argument("--gain", type=int, default=300)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--floor", type=float, default=0.5)
ap.add_argument("--stay", action="store_true")
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/telemetry/brightraster-" + time.strftime("%Y-%m-%d_%H%M")))
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()
def log(s): print("%s +%6.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)

m = [Air(a.host, 4400, timeout=15)]
def mcall(method, params=None, timeout=10):
    for k in range(3):
        try:
            return m[0].call(method, params or [], timeout=timeout)
        except Exception as e:
            log("   4400 %s failed (%r) -- reconnecting" % (method, e)); time.sleep(1); m[0] = Air(a.host, 4400, timeout=15)
    return m[0].call(method, params or [], timeout=timeout)

def goto_altaz(alt, az):
    if alt < a.floor: raise SystemExit("alt %.2f below --floor" % alt)
    i = mcall("scope_get_info")["result"]
    lat = math.radians(i["Lat"]); h = math.radians(alt); A = math.radians(az)
    sd = math.sin(lat) * math.sin(h) + math.cos(lat) * math.cos(h) * math.cos(A); dec = math.asin(sd)
    ch = (math.sin(h) - math.sin(lat) * sd) / (math.cos(lat) * math.cos(dec))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, ch)))) / 15.0
    if math.sin(A) > 0: ha = -ha
    ra = (i["sidereal_time"] + 3.0 / 3600 - ha) % 24
    m[0].drain_events()
    r = mcall("scope_goto", [ra, math.degrees(dec)], timeout=15)
    if r.get("code") != 0: raise RuntimeError("scope_goto -> %s" % r)
    t = time.time()
    while time.time() - t < 60:
        time.sleep(0.5)
        if any(ev.get("Event") == "ScopeGoto" and ev.get("state") == "complete" for ev in m[0].drain_events()): break
    mcall("scope_set_track_state", [False])
    return mcall("scope_get_info")["result"]

def save_png(img, path):
    import cv2
    sp = superpix(img); lo, hi = np.percentile(sp, 0.5), np.percentile(sp, 99.95)
    x = np.clip((sp - lo) / max(hi - lo, 1.0), 0, 1)
    cv2.imwrite(path, (np.arcsinh(x * 10) / np.arcsinh(10) * 255).astype(np.uint8))

pts = [(a.alt + da, a.az + dz) for da in [float(x) for x in a.dalt.split(",")] for dz in [float(x) for x in a.daz.split(",")]]
p = Pipes(a.host); p.setup("preview", a.exp, a.gain, a.bin)
res = []
try:
    for k, (alt, az) in enumerate(pts):
        s = goto_altaz(alt, az); time.sleep(0.8)
        img, w, h, info = p.grab()
        sp = superpix(img)
        r = dict(alt=alt, az=az, median=float(np.median(sp)), p999=float(np.percentile(sp, 99.9)), mx=float(sp.max()))
        res.append(r)
        save_png(img, os.path.join(a.outdir, "alt%.2f_az%.2f.png" % (alt, az)))
        log("%2d/%d alt %.2f az %.2f  median %6.0f  p99.9 %6.0f  max %6.0f" % (k + 1, len(pts), alt, az, r["median"], r["p999"], r["mx"]))
        json.dump(res, open(os.path.join(a.outdir, "raster.json"), "w"), indent=1)
    best = max(res, key=lambda r: r["p999"])
    log("brightest: alt %.2f az %.2f (p99.9 %.0f)" % (best["alt"], best["az"], best["p999"]))
    if not a.stay:
        s = goto_altaz(best["alt"], best["az"]); log("parked there (mount alt %.2f az %.2f, tracking %s)" % (s["Alt"], s["Az"], s["is_enable_track"]))
finally:
    p.close()
