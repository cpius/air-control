#!/usr/bin/env python3
"""Narrowband focus sweep on the BRIGHTEST real stars. Through a 3 nm filter fieldsweep.py is fooled by hot pixels
(1.67 px 'stars' everywhere, 2026-11-22 and -28). Here: preview page bin 2, 2x2-summed luminance, hot pixels removed
first (a pixel far above ALL 8 neighbours is replaced by their median -- a real star, even sharp, has a wing), then
the N brightest peaks that survive a 1.5 px smooth are measured with Gaussian-weighted adaptive moments. Interleaved
rounds, every move arrives from above (daypipes.move_to). Parks at the best, or --park.

    EAF_MIN=0 EAF_MAX=100000 ASIAIR_HOST=192.168.1.40 python3 -u focus/nbfocus.py --pos 9750,9850,9950,10050,10150 \
        --exp 20 --gain 252 --scale 0.939 --rounds 2
"""
import argparse, math, os, sys, time
import numpy as np
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, move_to, focuser_pos, log, save_png

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--pos", required=True); ap.add_argument("--rounds", type=int, default=2)
ap.add_argument("--exp", type=float, default=20); ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--scale", type=float, default=0.939, help="arcsec per bin-2 px")
ap.add_argument("--nstars", type=int, default=12); ap.add_argument("--hot-k", type=float, default=6.0)
ap.add_argument("--park", default="best")
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/air-control/frames/nbfocus"))
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
POS = [int(x) for x in a.pos.split(",")]
BOX = 12

def dehot(L, k):
    nb = [np.roll(np.roll(L, dy, 0), dx, 1) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    mx = np.max(nb, axis=0); med = np.median(nb, axis=0)
    sig = 1.4826 * np.median(np.abs(L - np.median(L)))
    hot = L > mx + k * sig
    out = L.copy(); out[hot] = med[hot]
    return out, int(hot.sum())

def moments(cut):
    n = cut.shape[0]; c = (n - 1) / 2; yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    x0, y0, sxx, syy, sxy = c, c, 4.0, 4.0, 0.0
    for _ in range(15):
        det = sxx * syy - sxy * sxy
        if det <= 1e-6: return None
        dx, dy = xx - x0, yy - y0
        w = cut * np.exp(-0.5 * np.clip((syy * dx * dx - 2 * sxy * dx * dy + sxx * dy * dy) / det, 0, 40)); s = w.sum()
        if s <= 0: return None
        x0, y0 = float((w * xx).sum() / s), float((w * yy).sum() / s); dx, dy = xx - x0, yy - y0
        sxx, syy, sxy = (float((w * q).sum() / s) * 2 for q in (dx * dx, dy * dy, dx * dy))
        if sxx <= 0 or syy <= 0: return None
    if abs(x0 - c) > 3 or abs(y0 - c) > 3: return None
    tr, dif = sxx + syy, sxx - syy; r = math.sqrt(max(dif * dif + 4 * sxy * sxy, 0)); v1, v2 = (tr + r) / 2, (tr - r) / 2
    if v2 <= 0.05: return None
    return 2.3548 * math.sqrt(math.sqrt(v1 * v2)), math.sqrt(v1 / v2)

def measure(img):
    f = img.astype(np.float32); L = f[:-1:2, :-1:2] + f[1::2, :-1:2] + f[:-1:2, 1::2] + f[1::2, 1::2]  # 2x2 superpixels
    L, nhot = dehot(L, a.hot_k)
    bg = ndimage.median_filter(L[::8, ::8], 9); bg = np.kron(bg, np.ones((8, 8)))[:L.shape[0], :L.shape[1]]
    d = L - bg; sm = ndimage.gaussian_filter(d, 1.5)
    pk = (sm == ndimage.maximum_filter(sm, 15)); pk[:BOX + 1] = pk[-BOX - 1:] = False; pk[:, :BOX + 1] = pk[:, -BOX - 1:] = False
    ys, xs = np.nonzero(pk); o = np.argsort(-sm[ys, xs])
    out = []
    for y, x in zip(ys[o], xs[o]):
        if L[y, x] > 4 * 62000: continue                      # saturated (summed)
        r = moments(np.clip(d[y - BOX:y + BOX + 1, x - BOX:x + BOX + 1], 0, None))
        if r: out.append(r)
        if len(out) >= a.nstars: break
    if len(out) < 3: return None, nhot
    S = np.array(out)
    return (float(np.median(S[:, 0])) * a.scale * 2, float(np.median(S[:, 1])), len(S)), nhot   # superpixel = 2 bin-2 px

p = Pipes(); p.setup("preview", a.exp, a.gain, 2)
res = {q: [] for q in POS}
for rnd in range(a.rounds):
    seq = POS if rnd % 2 == 0 else POS[::-1]
    for q in seq:
        move_to(p, q); img, w, h, info = p.grab(timeout=a.exp + 40); got = focuser_pos(p)
        m, nhot = measure(img)
        np.save(os.path.join(a.outdir, "%s_r%d_eaf%d.npy" % (time.strftime("%H%M%S"), rnd, got)), img.astype(np.uint16))
        if m:
            res[q].append(m[0]); log("  EAF %6d  brightest %2d stars: FWHM %.2f\"  ecc %.2f   (%d hot px removed)" % (got, m[2], m[0], m[1], nhot))
        else:
            log("  EAF %6d  too few real stars (%d hot px removed)" % (got, nhot))
xs = [q for q in POS if res[q]]; ys = [float(np.median(res[q])) for q in xs]
for q, v in zip(xs, ys): log("  EAF %6d  median FWHM %.2f\"  %s" % (q, v, " ".join("%.2f" % x for x in res[q])))
best = xs[int(np.argmin(ys))] if xs else None; vert = None
if len(xs) >= 3:
    i = int(np.argmin(ys)); lo, hi = max(0, i - 2), min(len(xs), i + 3)
    if hi - lo >= 3:
        cf = np.polyfit(xs[lo:hi], ys[lo:hi], 2)
        if cf[0] > 0: vert = -cf[1] / (2 * cf[0])
log("best measured %s ; parabola vertex %s" % (best, "%.0f" % vert if vert else "n/a"))
park = None if a.park == "none" else (best if a.park == "best" else int(a.park))
if park: move_to(p, park); log("parked EAF at %d (arrived from above)" % focuser_pos(p))
p.close()
