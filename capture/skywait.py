#!/usr/bin/env python3
"""Wait for a clear gap: every --every s take one preview frame and count real stars (2x2-summed, smoothed, >10 sigma
peaks) plus the brightest star's strength. Prints one line per frame; 'CLEAR' after --need consecutive frames with
>= --min-stars. Announces each frame to the dashboard preview. Never moves anything.

    ASIAIR_HOST=192.168.1.40 python3 -u capture/skywait.py --exp 20 --gain 252 --min-stars 35 --need 2 --every 120
"""
import argparse, os, sys, time
import numpy as np
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, save_png
from recorder import rec
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=20); ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--min-stars", type=int, default=35); ap.add_argument("--need", type=int, default=2)
ap.add_argument("--every", type=float, default=120); ap.add_argument("--hours", type=float, default=6)
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/air-control/frames/skywait"))
a = ap.parse_args(); daypipes.HOST = a.host; os.makedirs(a.outdir, exist_ok=True)
T0 = time.time(); ok = 0
p = Pipes(); p.setup("preview", a.exp, a.gain, 2)
while time.time() - T0 < a.hours * 3600:
    t = time.time()
    img, w, h, info = p.grab(timeout=a.exp + 40)
    f = img.astype(np.float32); L = f[:-1:2, :-1:2] + f[1::2, :-1:2] + f[:-1:2, 1::2] + f[1::2, 1::2]
    bg = ndimage.median_filter(L[::4, ::4], 9).repeat(4, 0).repeat(4, 1)[:L.shape[0], :L.shape[1]]
    sm = ndimage.gaussian_filter(L - bg, 1.5); s = 1.4826 * np.median(np.abs(sm - np.median(sm)))
    pk = (sm == ndimage.maximum_filter(sm, 15)) & (sm > 10 * s); n = int(pk.sum()); top = float(sm[pk].max() / s) if n else 0
    ok = ok + 1 if n >= a.min_stars else 0
    png = save_png(L, os.path.join(a.outdir, time.strftime("%H%M%S") + ".png"))
    try: rec.artifact("preview", png, stars=n)
    except Exception: pass
    print("%s  stars %3d  brightest %6.0f sigma  sky %6.0f  %s" % (time.strftime("%H:%M:%S"), n, top, float(np.median(L)),
          "CLEAR" if ok >= a.need else ("clear-ish %d/%d" % (ok, a.need) if ok else "cloud")), flush=True)
    time.sleep(max(0, a.every - (time.time() - t)))
