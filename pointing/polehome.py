#!/usr/bin/env python3
"""Coarse polar alignment by moving the whole tripod: with the mount at HOME (it points along its RA axis), plate-solve
the main camera (FMA) in a loop and print how far its centre sits from the true celestial pole, in azimuth and
altitude, with which way to turn. Never moves the mount. Good to ~the camera's cone/index error (tens of arcmin):
finish with pointing/pa3p.py + paadjust.py.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/polehome.py --exp 2 --gain 250 --scale 13.35 --minutes 20
"""
import argparse, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix, save_png
HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=2.0); ap.add_argument("--gain", type=int, default=250)
ap.add_argument("--scale", type=float, default=13.35, help="arcsec per 2x2 cell of the bin-2 frame")
ap.add_argument("--minutes", type=float, default=20)
ap.add_argument("--lat", type=float, default=55.689444); ap.add_argument("--lon", type=float, default=12.555278)
ap.add_argument("--npy", default=os.path.expanduser("~/ASICAP/air-control/frames/polehome_latest.npy"))
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
try:
    from recorder import rec
except Exception:
    rec = None
def jd(t): return t / 86400.0 + 2440587.5
def lst_deg(t): return ((18.697374558 + 24.06570982441908 * (jd(t) - 2451545.0)) * 15 + a.lon) % 360
def precess(ra, dec, t):          # J2000 -> of date, rigorous rotation
    T = (jd(t) - 2451545.0) / 36525.0; s = math.pi / 180 / 3600
    z1, z2, th = 2306.2181 * T * s, 2306.2181 * T * s + 1.09468 * T * T * s, 2004.3109 * T * s
    r, d = math.radians(ra), math.radians(dec)
    A = math.cos(d) * math.sin(r + z1); B = math.cos(th) * math.cos(d) * math.cos(r + z1) - math.sin(th) * math.sin(d)
    C = math.sin(th) * math.cos(d) * math.cos(r + z1) + math.cos(th) * math.sin(d)
    return (math.degrees(math.atan2(A, B) + z2)) % 360, math.degrees(math.asin(C))
def altaz(ra, dec, t):
    h = math.radians(lst_deg(t) - ra); d = math.radians(dec); p = math.radians(a.lat)
    alt = math.asin(math.sin(d) * math.sin(p) + math.cos(d) * math.cos(p) * math.cos(h))
    az = math.atan2(-math.cos(d) * math.sin(h), math.sin(d) * math.cos(p) - math.cos(d) * math.sin(p) * math.cos(h))
    return math.degrees(alt), (math.degrees(az) + 180) % 360 - 180
p = Pipes()
p.setup("preview", a.exp, a.gain, 2)
say("readout: FMA centre vs the true pole. az: + = axis EAST of north -> turn the north end WEST; alt: + = too high")
hint = (2.5, 89.0)
while time.time() - T0 < a.minutes * 60:
    img, w, h, info = p.grab(timeout=a.exp + 30); tmid = time.time() - a.exp / 2
    sp = superpix(img).astype(np.float32); np.save(a.npy, sp)
    if rec is not None:
        try: rec.artifact("preview", save_png(sp, a.npy[:-4] + ".png"), tag="polehome")
        except Exception: pass
    out = subprocess.run([sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", a.npy, "--ra", "%.4f" % hint[0], "--dec", "%.3f" % hint[1],
                          "--radius", "35", "--fov", "%.4f" % (sp.shape[0] * a.scale / 3600)], capture_output=True, text=True, timeout=300).stdout
    m = re.search(r"RA ([0-9.]+) deg .* Dec ([-+0-9.]+) ;", out)
    if not m: say("no solve (moving? cloud?) -- hold still for one frame"); continue
    ra, dec = float(m.group(1)), float(m.group(2)); hint = (ra / 15, dec)
    rn, dn = precess(ra, dec, tmid); alt, az = altaz(rn, dn, tmid)
    dalt, daz = alt - a.lat, az
    say("FMA centre Dec %.2f -> %.2f deg from the pole | az %+6.2f deg (%s) | alt %+6.2f deg (%s)" % (
        dn, 90 - dn, daz, "EAST of N -> turn north end WEST" if daz > 0 else "WEST of N -> turn north end EAST", dalt, "HIGH -> lower" if dalt > 0 else "LOW -> raise"))
