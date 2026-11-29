#!/usr/bin/env python3
"""Live FIELD-STAR FWHM for focusing by hand -- the honest number, from many ordinary stars, not one bright one.

A single bright star through a narrowband filter carries a halo that keeps its half-flux diameter near ~50"
however good the focus is (Capella through the L-Ultimate, 2026-11-21: the meter bottomed out at 52" while field
stars were 42" FWHM, i.e. 5x out). This fits a Gaussian to the brightest ~40 unsaturated stars in one Bayer
channel at full resolution and prints their median FWHM; LOWER = sharper. Focused FMA180 stars are ~8".

    ASIAIR_HOST=192.168.1.40 python3 -u focus/fieldfwhm.py --exp 10 --gain 252 --channel R

--channel R for H-alpha / S-II (red pixels), G for O-III or broadband. Never moves the mount or a focuser.
"""
import argparse, os, sys, time
import numpy as np
from scipy import ndimage
from scipy.optimize import least_squares
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=10.0); ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--channel", default="R", choices=["R", "G", "B"])
ap.add_argument("--scale", type=float, default=3.32, help="arcsec per full-res px (channel px = 2x this)")
ap.add_argument("--nstars", type=int, default=40)
ap.add_argument("--max-minutes", type=float, default=30.0)
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
OFF = {"R": (0, 0), "G": (0, 1), "B": (1, 1)}[a.channel]
PX = 2 * a.scale
yy, xx = np.mgrid[-7:8, -7:8]

def measure(raw):
    c = raw[OFF[0]::2, OFF[1]::2].astype(np.float32)
    d = c - ndimage.median_filter(c, 25); mad = 1.48 * np.median(np.abs(d))
    sm = ndimage.gaussian_filter(ndimage.median_filter(d, 3), 1)
    pk = (sm == ndimage.maximum_filter(sm, 15)) & (sm > 4 * mad)
    ys, xs = np.nonzero(pk); o = np.argsort(-sm[ys, xs])
    fw, el = [], []
    for i in o[:3 * a.nstars]:
        if len(fw) >= a.nstars: break
        y, x = ys[i], xs[i]
        if not (8 < y < c.shape[0] - 8 and 8 < x < c.shape[1] - 8): continue
        if c[y - 2:y + 3, x - 2:x + 3].max() > 60000: continue
        st = d[y - 7:y + 8, x - 7:x + 8]
        f = lambda p: (p[0] * np.exp(-0.5 * (((xx - p[1]) / p[3]) ** 2 + ((yy - p[2]) / p[4]) ** 2)) + p[5] - st).ravel()
        try: s = least_squares(f, [max(st.max(), 1), 0, 0, 1.5, 1.5, 0]).x
        except Exception: continue
        sx, sy = abs(s[3]), abs(s[4])
        if 0.3 < sx < 6.5 and 0.3 < sy < 6.5 and abs(s[1]) < 3 and abs(s[2]) < 3:
            fw.append(2.355 * np.sqrt(sx * sy) * PX); el.append(max(sx, sy) / min(sx, sy))
    return np.array(fw), np.array(el)

p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 1)
best = None; last = None; n = 0
try:
    while time.time() - T0 < a.max_minutes * 60:
        img, w, h, info = p.grab(timeout=a.exp + 90); n += 1
        fw, el = measure(np.clip(img, 0, 65535))
        if len(fw) < 5:
            log("#%d only %d stars fitted -- too defocused or cloud?" % (n, len(fw))); continue
        m = float(np.median(fw))
        trend = "" if last is None else ("  SMALLER" if m < last * 0.93 else ("  LARGER" if m > last * 1.07 else "  ~same"))
        best = m if best is None else min(best, m)
        log("#%-3d FWHM %5.1f\"  (%d stars, p25 %.1f p75 %.1f, ratio %.2f)  best %5.1f\"%s" % (
            n, m, len(fw), np.percentile(fw, 25), np.percentile(fw, 75), np.median(el), best, trend))
        last = m
finally:
    p.close(); log("done; best FWHM %.1f\"" % (best or 0))
