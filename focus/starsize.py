#!/usr/bin/env python3
"""Live star-size meter for focusing BY HAND through a narrowband filter (FMA180 helical focuser).

Through a 3 nm filter a defocused star is a faint ring and the contrast metrics of manualfocus.py are noise.
This finds the brightest star (after a light smooth, so a faint ring still wins), tracks it frame to frame,
and prints its half-flux diameter (HFD) in arcsec: LOWER = sharper. A ring shrinks steadily toward focus,
so the sign of the change tells which way to keep turning.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/starsize.py --exp 3 --gain 252

Never moves the mount or a focuser. One line per frame (a heartbeat), PNG crops of the star in --outdir.
"""
import argparse, os, sys, time
import numpy as np
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix, save_png
from recorder import rec

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=3.0, help="seconds")
ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--scale", type=float, default=13.29, help="arcsec per superpixel at bin 2 (FMA180 + 585)")
ap.add_argument("--radius", type=int, default=60, help="aperture radius, superpixels (a 9' ring is ~40 across)")
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/FMA180/starsize-" + time.strftime("%Y-%m-%d_%H%M")))
ap.add_argument("--max-minutes", type=float, default=30.0)
ap.add_argument("--near", default=None, help="X,Y superpixel to look for the star first (e.g. a known bright star's ring)")
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)

def measure(sp, prev):
    bg = np.median(sp)          # flat narrowband sky: a GLOBAL background -- a local median filter smaller than a
                                # 10' defocused disc subtracts the disc itself (Capella through 3 nm, 2026-11-21)
    d = ndimage.median_filter(sp - bg, size=3)                 # kill hot pixels before anything looks for a peak
    noise = 1.48 * np.median(np.abs(d))
    sm = ndimage.gaussian_filter(d, 4)
    e = 25; sm[:e, :] = sm[-e:, :] = sm[:, :e] = sm[:, -e:] = -1e9   # not at the frame edge
    if prev is not None:                        # stay on the same star: search near the last centroid first
        y0, x0 = int(prev[1]), int(prev[0]); r = 40
        win = sm[max(0, y0 - r):y0 + r, max(0, x0 - r):x0 + r]
        yy, xx = np.unravel_index(np.argmax(win), win.shape); py, px = yy + max(0, y0 - r), xx + max(0, x0 - r)
    else:
        py, px = np.unravel_index(np.argmax(sm), sm.shape)
    R = a.radius; H, W = d.shape
    smv = sm[sm > -1e8]; nsm = 1.48 * np.median(np.abs(smv - np.median(smv)))
    # fixed aperture: flux-weighted centroid in a box, then the half-flux radius inside r <= ap with the sky taken
    # from an annulus ap..ap+15 -- no thresholds, so the number does not jump when the ring flickers in the noise
    ap_r = min(R, 35); b = ap_r + 15
    y1, y2, x1, x2 = max(0, py - b), min(H, py + b + 1), max(0, px - b), min(W, px + b + 1)
    c = ndimage.gaussian_filter(d, 1.5)[y1:y2, x1:x2]; yy, xx = np.mgrid[y1:y2, x1:x2]
    for _ in range(3):                                              # recentre on the light
        r0 = np.hypot(yy - py, xx - px); inn = r0 <= ap_r
        sky = np.median(c[(r0 > ap_r) & (r0 <= b)]) if np.any((r0 > ap_r) & (r0 <= b)) else 0.0
        w = np.clip(c - sky, 0, None) * inn
        if w.sum() <= 0: return None
        cx, cy = (w * xx).sum() / w.sum(), (w * yy).sum() / w.sum(); py, px = int(round(cy)), int(round(cx))
    r0 = np.hypot(yy - cy, xx - cx); inn = r0 <= ap_r
    v = (c - sky)[inn]; rr = r0[inn]; o = np.argsort(rr); cum = np.cumsum(v[o]); tot = cum[-1]
    if tot <= 0: return None
    hfr = rr[o][np.searchsorted(cum, 0.5 * tot)]
    snr = sm[int(cy), int(cx)] / (nsm + 1e-6)
    global PEAK
    PEAK = float(sp[max(0, int(cy) - 6):int(cy) + 7, max(0, int(cx) - 6):int(cx) + 7].max())
    return cx, cy, 2 * hfr, snr, d[max(0, int(cy) - R):int(cy) + R, max(0, int(cx) - R):int(cx) + R]

p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 2)
best = None; prev = tuple(float(v) for v in a.near.split(",")) if a.near else None; last = None; n = 0
try:
    while time.time() - T0 < a.max_minutes * 60:
        img, w, h, info = p.grab(timeout=a.exp + 60)
        sp = superpix(img).astype(np.float32); n += 1
        r = measure(sp, prev)
        if r is None:
            log("#%d no star found" % n); continue
        cx, cy, hfd, snr, crop = r; prev = (cx, cy)
        hfd_as = hfd * a.scale
        trend = "" if last is None else ("  SMALLER, keep going" if hfd_as < last * 0.95 else ("  LARGER, turn back" if hfd_as > last * 1.05 else "  ~same"))
        if best is None or hfd_as < best: best = hfd_as
        bar = "#" * max(1, int(40 * best / hfd_as))
        log("#%-3d HFD %6.1f\" (%5.1f px)  best %6.1f\"  star at (%4.0f,%4.0f)  snr %5.1f  peak %5.0f%s%s  %s" % (n, hfd_as, hfd, best, cx, cy, snr, PEAK, " SATURATED" if PEAK > 60000 else "", trend, bar))
        last = hfd_as
        try:
            fn = os.path.join(a.outdir, "star_%03d.png" % n); save_png(crop, fn)
            rec.artifact("preview", fn, device="camera", meta={"what": "starsize", "hfd_arcsec": round(hfd_as, 1),
                         "best_arcsec": round(best, 1), "snr": round(float(snr), 1), "exposure": a.exp, "gain": a.gain})
        except Exception: pass
finally:
    p.close(); log("done; best HFD %.1f\"" % (best or 0))
