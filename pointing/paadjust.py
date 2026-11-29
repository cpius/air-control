#!/usr/bin/env python3
"""Live polar-alignment readout while you turn the AM5N knobs. Start from a pa3p.py result (axis + last
solved point); the mount stays where pa3p left it, tracking on. Every frame is plate-solved (ASTAP); the
field's motion beyond what tracking about the current axis predicts is a knob rotation
(alpha about the vertical = azimuth knobs, beta about the east-west horizontal = altitude knob),
which moves the RA axis by the same rotation. Prints the remaining error and which way to turn.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/paadjust.py --pa frames/pa3p_r2/pa3p.json --exp 6 --gain 250 \
        --scale 13.25 --log frames/paadjust.log

Never moves the mount. Turn knobs BETWEEN frames (the line says EXPOSING while the shutter is open).
"""
import argparse, json, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from session import Session

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--pa", required=True, help="pa3p.json with 'axis' and 'points'")
ap.add_argument("--exp", type=float, default=6.0); ap.add_argument("--gain", type=int, default=250)
ap.add_argument("--scale", type=float, required=True, help="arcsec per 2x2 cell of the bin-2 frame")
ap.add_argument("--minutes", type=float, default=30)
ap.add_argument("--lon", type=float, default=12.555278); ap.add_argument("--lat", type=float, default=55.689444)
ap.add_argument("--outdir", default=None)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
outdir = a.outdir or os.path.dirname(os.path.abspath(a.pa))
KEY = os.path.join(HERE, "..", "embedded_key.pem")
T0 = time.time()
try:
    from recorder import rec            # every readout line also lands on the dashboard timeline (watch from the knobs)
except Exception:
    rec = None
def say(*x):
    print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
    if rec is not None:
        try: rec.note("PA " + " ".join(str(v) for v in x), device="mount")
        except Exception: pass

def jd(t): return t / 86400.0 + 2440587.5
def lst_h(t): return ((18.697374558 + 24.06570982441908 * (jd(t) - 2451545.0)) + a.lon / 15.0) % 24
def vec(lon_deg, lat_deg):
    r, d = math.radians(lon_deg), math.radians(lat_deg); return np.array([math.cos(d) * math.cos(r), math.cos(d) * math.sin(r), math.sin(d)])
def Rz(x): c, s = math.cos(x), math.sin(x); return np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]])
def Ry(x): c, s = math.cos(x), math.sin(x); return np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
def precess(ra_deg, dec_deg, t):
    T = (jd(t) - 2451545.0) / 36525.0; as2r = math.pi / 180 / 3600
    zeta = (2306.2181 * T + 0.30188 * T * T) * as2r; z = (2306.2181 * T + 1.09468 * T * T) * as2r; th = (2004.3109 * T - 0.42665 * T * T) * as2r
    v = Rz(-z) @ Ry(th) @ Rz(-zeta) @ vec(ra_deg, dec_deg)
    return math.degrees(math.atan2(v[1], v[0])) % 360, math.degrees(math.asin(v[2]))
def earth_vec(ra_j, dec_j, t):              # Earth-fixed: x = meridian/equator, y = east, z = pole
    ra_d, dec_d = precess(ra_j, dec_j, t)
    ha_deg = (lst_h(t) * 15 - ra_d + 180) % 360 - 180
    return vec(-ha_deg, dec_d)
def rot(axis, ang):                         # Rodrigues, right-handed
    k = axis / np.linalg.norm(axis); K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(ang) * K + (1 - math.cos(ang)) * K @ K
phi = math.radians(a.lat)
U = np.array([math.cos(phi), 0, math.sin(phi)]); E = np.array([0, 1.0, 0]); N = np.array([-math.sin(phi), 0, math.cos(phi)])
W_SID = 2 * math.pi / 86164.0905
def axis_err(ax):
    alt = math.degrees(math.asin(ax @ U)); az = math.degrees(math.atan2(ax @ E, ax @ N))
    return (alt - a.lat) * 60, az * 60                     # arcmin: + = too high / + = east of north

P = json.load(open(a.pa)); ax = None
h = math.radians
A = P["axis"]; alt0, az0 = h(A["alt"]), h(A["az"])
ax = math.cos(alt0) * math.cos(az0) * N + math.cos(alt0) * math.sin(az0) * E + math.sin(alt0) * U
last = P["points"][-1]
v_prev, t_prev = earth_vec(last["ra_j2000"], last["dec_j2000"], last["t"]), last["t"]
ra_hint, dec_hint = last["ra_j2000"] / 15, last["dec_j2000"]
dalt, daz = axis_err(ax)
say("start: axis %+.1f' %s, %+.1f' %s (from %s)" % (abs(daz), "EAST" if daz > 0 else "WEST", abs(dalt), "HIGH" if dalt > 0 else "LOW", a.pa))

s = Session(a.host, KEY, with_mount=False)
log = []
try:
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8)
    s.c("set_camera_bin", [2]); s.set_exp(a.exp, a.gain)
    n = 0
    while time.time() - T0 < a.minutes * 60:
        n += 1
        say("#%d EXPOSING %.0fs -- hands off" % (n, a.exp))
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time(); ready = False
        while time.time() - t < a.exp + 30:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): ready = True; break
            s.c("get_camera_state"); time.sleep(0.3)
        if not ready:
            say("  exposure did not complete -- retry"); s.c("stop_exposure"); time.sleep(1); continue
        tmid = t + a.exp / 2
        say("#%d done -- knobs free while solving" % n)
        time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
        raw = next(iter(files.values())); w, hh = hdr["width"], hdr["height"]
        img = np.frombuffer(raw, dtype=np.uint16).reshape(hh, w).astype(np.float32)
        sp = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]
        npy = os.path.join(outdir, "paadj_latest.npy"); np.save(npy, sp)
        cmd = [sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", npy, "--ra", "%.4f" % ra_hint, "--dec", "%.3f" % dec_hint,
               "--fov", "%.4f" % (sp.shape[0] * a.scale / 3600), "--radius", "8", "--s1", "1", "--s2", "4"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=300).stdout
        mm = re.search(r"SOLVED centre ICRS RA ([0-9.]+) deg .* Dec ([-+0-9.]+) ;", out)
        if not mm:
            ns = re.search(r"(\d+) stars detected", out)
            say("  NO SOLVE (%s stars) -- cloud or dew? keeping the last axis" % (ns.group(1) if ns else "?")); continue
        ra_j, dec_j = float(mm.group(1)), float(mm.group(2))
        v = earth_vec(ra_j, dec_j, tmid)
        v_pred = rot(ax, -W_SID * (tmid - t_prev)) @ v_prev         # tracking about the CURRENT axis
        d = v - v_pred
        M = np.column_stack([np.cross(U, v_pred), np.cross(E, v_pred)])
        (alpha, beta), *_ = np.linalg.lstsq(M, d, rcond=None)
        resid = np.linalg.norm(d - M @ [alpha, beta])
        ax = rot(E, beta) @ rot(U, alpha) @ ax; ax /= np.linalg.norm(ax)
        v_prev, t_prev = v, tmid; ra_hint, dec_hint = ra_j / 15, dec_j
        dalt, daz = axis_err(ax); tot = math.hypot(dalt, daz * math.cos(phi))
        moved = math.hypot(alpha, beta) * 180 / math.pi * 60
        say("#%d AXIS %5.1f' %s | %5.1f' %s | total %5.1f'   (this step: az knob %+.1f', alt knob %+.1f'; fit resid %.0f\")" % (
            n, abs(daz), "EAST -> turn north end WEST " if daz > 0 else "WEST -> turn north end EAST ", abs(dalt),
            "HIGH -> lower" if dalt > 0 else "LOW -> raise", tot, math.degrees(alpha) * 60, math.degrees(beta) * 60, resid * 206265))
        log.append(dict(t=tmid, ra=ra_j, dec=dec_j, dalt=dalt, daz=daz, total=tot))
        json.dump(log, open(os.path.join(outdir, "paadjust.json"), "w"), indent=1)
finally:
    s.close()
