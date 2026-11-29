#!/usr/bin/env python3
"""Live star-FWHM meter for focusing BY HAND on a star field (FMA180 helical ring, guide knob...): bin-1 raw
Bayer frames, elliptical-Gaussian fits straight on the RGGB pixels (~/ASICAP/tools/bayerstarfit.py, validated
2026-11-21), one line per frame: median FWHM (LOWER = sharper), elongation, star count, best so far.
Every frame goes to --outdir as PNG + the dashboard preview pane. Never moves the mount or a focuser.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/starmeter.py --exp 2 --gain 250 --scale 3.32 \
        --outdir frames/2026-11-28/fmafocus

Turn the ring BETWEEN frames; the frame after a turn is marked so you can discard a smeared one.
"""
import argparse, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.path.insert(0, os.path.expanduser("~/ASICAP/tools"))
import daypipes
from daypipes import Pipes, save_png
from recorder import rec
from bayerstarfit import fit_frame, summary

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=2.0); ap.add_argument("--gain", type=int, default=250)
ap.add_argument("--bin", type=int, default=1)
ap.add_argument("--scale", type=float, default=3.32, help="arcsec per full-res px (FMA180 + 664/585: 3.32)")
ap.add_argument("--nmax", type=int, default=80, help="brightest unsaturated stars to fit per frame")
ap.add_argument("--outdir", required=True)
ap.add_argument("--max-minutes", type=float, default=30.0)
ap.add_argument("--save-npy", action="store_true")
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()
def say(*x): print("%s +%6.1fs" % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
p = Pipes()
p.setup("preview", a.exp, a.gain, a.bin)
rec.note("starmeter %.1fs g%d bin%d -> %s" % (a.exp, a.gain, a.bin, a.outdir), device="camera")
best = None; n = 0
try:
    while time.time() - T0 < a.max_minutes * 60:
        t = time.time()
        img, w, h, info = p.grab(timeout=a.exp + 30)
        n += 1
        S = fit_frame(img, nmax=a.nmax, scale=a.scale * a.bin)
        fw = float(np.median(S[:, 3])) if len(S) >= 5 else float("nan")
        if len(S) >= 5 and (best is None or fw < best[0]): best = (fw, n)
        bar = "#" * int(min(60, max(0, 60 * (best[0] / fw)))) if best and fw == fw else ""
        say("#%03d  %s  | best %.1f\" (#%d)  %s%s" % (n, summary(S), best[0] if best else float("nan"), best[1] if best else 0,
                                               bar, "" if info.get("fresh", True) else "  STALE"))
        png = save_png(img, os.path.join(a.outdir, "f%03d.png" % n), shrink=2)
        if a.save_npy: np.save(os.path.join(a.outdir, "f%03d.npy" % n), img.astype(np.uint16))
        rec.artifact("preview", png, exp=a.exp, gain=a.gain, fwhm=round(fw, 2), stars=int(len(S)))
except KeyboardInterrupt:
    say("stopped")
finally:
    try: p.c("stop_exposure")
    except Exception: pass
