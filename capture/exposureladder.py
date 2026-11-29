#!/usr/bin/env python3
"""Star-shape vs exposure length: grab subs at several exposures (no slewing, guiding left as it is) and fit every star
on the raw Bayer pixels. Elongation that is already there at 2 s is optics/vibration; elongation that grows with
exposure is the mount/guiding.

    ASIAIR_HOST=192.168.1.40 python3 -u capture/exposureladder.py --exps 2,2,2,2,2,10,10,10,30,30 --gain 100 \
        --outdir ~/ASICAP/FMA180/ladder-2026-11-21
"""
import argparse, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools"))
import daypipes
from daypipes import Pipes
import bayerstarfit as B

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exps", required=True, help="comma list of exposures, seconds")
ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--scale", type=float, default=3.32, help="arcsec per full-res px")
ap.add_argument("--outdir", required=True)
a = ap.parse_args()
daypipes.HOST = a.host
out = os.path.expanduser(a.outdir); os.makedirs(out, exist_ok=True)
T0 = time.time()
def log(s): print("%s +%5.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
exps = [float(v) for v in a.exps.split(",")]
p = None; cur = None
try:
    for i, e in enumerate(exps):
        if e != cur:
            if p: p.close()
            p = Pipes(a.host); p.setup("preview", e, a.gain, 1); cur = e
            log("exposure %.1f s, discarding the first frame" % e); p.grab(timeout=e + 90)
        img, w, h, info = p.grab(timeout=e + 90)
        raw = np.clip(img, 0, 65535).astype(np.uint16); fn = os.path.join(out, "ladder_%02d_%gs.npy" % (i, e)); np.save(fn, raw)
        S = B.fit_frame(raw, scale=a.scale)
        log("#%d %5.1f s  " % (i, e) + B.summary(S))
finally:
    if p: p.close()
    log("LADDER DONE")
