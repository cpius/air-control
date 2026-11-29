#!/usr/bin/env python3
"""Grossly defocused SCT star field: at each EAF position, measure the brightest donut's outer diameter.
Diameter is linear in |EAF - focus|, so two positions on one side give direction and distance.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/donutsize.py --positions 24485,27485 --exp 4 --gain 250 \
        --outdir frames/2026-11-28/c8donut

Moves ONLY the EAF (every move arrives from above, lib/eaf.py). Never touches the mount.
"""
import argparse, os, sys, time
import numpy as np
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, save_png, move_to, focuser_pos, log
from recorder import rec

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--positions", required=True, help="comma list of EAF positions")
ap.add_argument("--exp", type=float, default=4.0); ap.add_argument("--gain", type=int, default=250)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--sigma", type=float, default=4.0, help="smoothing, px")
ap.add_argument("--nsig", type=float, default=6.0, help="threshold above sky, in smoothed-noise sigmas")
ap.add_argument("--outdir", required=True)
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)

def donut(img):
    g = ndimage.gaussian_filter(img.astype(np.float32), a.sigma)
    sky = np.median(g); noise = 1.4826 * np.median(np.abs(g - sky))
    lab, n = ndimage.label(ndimage.binary_fill_holes(g > sky + a.nsig * noise))
    if n == 0: return None
    areas = ndimage.sum(np.ones_like(g), lab, range(1, n + 1)); flux = ndimage.sum(g - sky, lab, range(1, n + 1))
    k = int(np.argmax(flux)) + 1; m = lab == k
    ys, xs = np.nonzero(m); touches = ys.min() == 0 or xs.min() == 0 or ys.max() == g.shape[0] - 1 or xs.max() == g.shape[1] - 1
    return dict(d=2 * np.sqrt(m.sum() / np.pi), cx=xs.mean(), cy=ys.mean(), flux=flux[k - 1], sky=sky, noise=noise,
                ncomp=n, touches=touches, surf=flux[k - 1] / m.sum())

p = Pipes()
p.setup("preview", a.exp, a.gain, a.bin)
rec.note("donutsize %s" % a.positions, device="focuser")
res = []
for pos in [int(x) for x in a.positions.split(",")]:
    got = move_to(p, pos)
    img, w, h, info = p.grab(timeout=a.exp + 30)
    img, w, h, info = p.grab(timeout=a.exp + 30)        # second frame: the first may have started mid-move
    r = donut(img)
    png = save_png(img, os.path.join(a.outdir, "eaf%d.png" % got))
    rec.artifact("preview", png, eaf=got)
    if r is None:
        log("EAF %d: no donut found" % got); continue
    res.append((got, r["d"]))
    log("EAF %d: brightest donut D = %.0f px (bin %d)  centre (%.0f,%.0f)  surface %.1f ADU  %s  [%d blobs]" % (
        got, r["d"], a.bin, r["cx"], r["cy"], r["surf"], "TOUCHES EDGE" if r["touches"] else "", r["ncomp"]))
try: p.c("stop_solve")
except Exception: pass
if len(res) >= 2:
    (p1, d1), (p2, d2) = res[0], res[-1]
    s = (d2 - d1) / (p2 - p1)
    if abs(s) > 1e-6:
        f = p1 - d1 / s
        log("slope %.4f px/step -> donut vanishes at EAF ~%.0f (if both points are on the same side of focus)" % (s, f))
