#!/usr/bin/env python3
"""Defocus meter for MANUAL focusing on faint stars (narrowband): stack every real star's image and measure the
stack's half-flux diameter. A defocused refractor star is a disc/donut whose diameter grows LINEARLY with the
distance from focus (D = defocus / f-ratio), so two readings a known ring step apart predict where focus is.

Why not FWHM fits: through 3 nm only a few stars per frame clear the noise, single hot pixels outnumber them and
fit as tiny 'stars', and a Gaussian fitted to a donut means little (2026-11-21, California + L-Ultimate).
Stars here must be EXTENDED after a 1.5 px smooth (hot pixels are not), and the stack sums 10-30 of them.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/donutstack.py --exp 10 --gain 252
    python3 -u focus/donutstack.py --npy frame.npy          # offline, one saved raw frame

Prints HFD in arcsec (superpixel, all channels) and the implied defocus in um at f/4.5. Never moves anything.
"""
import argparse, os, sys, time
import numpy as np
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"))
ap.add_argument("--npy", default=None, help="measure a saved raw frame instead of the camera")
ap.add_argument("--exp", type=float, default=10.0); ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--scale", type=float, default=6.64, help="arcsec per superpixel at bin 1 (FMA180 + 585)")
ap.add_argument("--fratio", type=float, default=4.5); ap.add_argument("--pixel-um", type=float, default=5.8, help="superpixel size, um")
ap.add_argument("--max-minutes", type=float, default=30.0)
a = ap.parse_args()
T0 = time.time()
def log(s): print("%s +%5.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
R = 24

def dehot(img):
    """Remove ISOLATED hot pixels only: a pixel far above all 8 neighbours. NEVER a median filter -- a focused FMA
    star is ~1 superpixel and a 3x3 median erases it exactly like a hot pixel (that hid focus for an hour, 11-21)."""
    fp = np.ones((3, 3), bool); fp[1, 1] = False
    nmax = ndimage.maximum_filter(img, footprint=fp); nmed = ndimage.median_filter(img, footprint=fp)
    hot = (img - nmed) > 4 * (nmax - nmed) + 1e-6                         # peak with no lit neighbour at all
    out = img.copy(); out[hot] = nmed[hot]; return out


def measure(raw):
    sp = 0.25 * (raw[0::2, 0::2].astype(np.float32) + raw[0::2, 1::2] + raw[1::2, 0::2] + raw[1::2, 1::2])
    import cv2 as _cv2                                  # fast background: 8x down, median, back up (median_filter 41 took ~10 s)
    small = _cv2.resize(sp, (sp.shape[1] // 8, sp.shape[0] // 8), interpolation=_cv2.INTER_AREA)
    d = sp - _cv2.resize(ndimage.median_filter(small, 7), (sp.shape[1], sp.shape[0]), interpolation=_cv2.INTER_LINEAR)
    d = dehot(d)                                        # isolated hot pixels out (keeps 1 px stars)
    mad = 1.48 * np.median(np.abs(d))
    sm = ndimage.gaussian_filter(d, 2.0)
    smad = 1.48 * np.median(np.abs(sm))
    e = R + 2; sm[:e] = sm[-e:] = 0; sm[:, :e] = sm[:, -e:] = 0
    pk = (sm == ndimage.maximum_filter(sm, 2 * R)) & (sm > 6 * smad)
    ys, xs = np.nonzero(pk)
    stack = np.zeros((2 * R + 1, 2 * R + 1), np.float32); n = 0
    yy, xx = np.mgrid[-R:R + 1, -R:R + 1]
    for y, x in zip(ys, xs):
        c = d[y - R:y + R + 1, x - R:x + R + 1]
        if c.max() > 0.6 * (60000 - np.median(sp)): continue            # saturated
        w = np.clip(c, 0, None) * (np.hypot(yy, xx) < R - 6)
        if w.sum() <= 0: continue
        cx, cy = (w * xx).sum() / w.sum(), (w * yy).sum() / w.sum()
        c = ndimage.shift(c, (-cy, -cx), order=1)                          # centre on the light
        rr0 = np.hypot(yy, xx); sky0 = np.median(c[(rr0 > R - 6) & (rr0 <= R)])
        ap = rr0 <= R - 6; flux = (c - sky0)[ap].sum(); err = mad * np.sqrt(ap.sum())
        if flux < 15 * err: continue                                       # noise bumps and faint wisps: out
        stack += (c - sky0) / flux; n += 1                                 # equal weight per REAL star
    if n < 3: return None, n
    r = np.hypot(yy, xx); sky = np.median(stack[(r > R - 6) & (r <= R)])   # ~0 already (per-star sky removed)
    v = (stack - sky)[r <= R - 6]; rr = r[r <= R - 6]; o = np.argsort(rr); cum = np.cumsum(v[o])
    hfd = 2 * float(np.interp(0.5, cum / cum[-1], rr[o]))              # interpolated: no sqrt(integer) steps
    return hfd, n

if a.npy:
    hfd, n = measure(np.load(a.npy)); print("%s: %d stars stacked, HFD %.2f superpx = %.1f\"  -> defocus ~%.0f um" % (
        a.npy, n, hfd or 0, (hfd or 0) * a.scale, (hfd or 0) * 1.41 * a.pixel_um * a.fratio)); sys.exit(0)

import daypipes, cv2
from daypipes import Pipes
from recorder import rec
daypipes.HOST = a.host
OUT = os.path.expanduser("~/ASICAP/FMA180/donutstack-" + time.strftime("%Y-%m-%d_%H%M")); os.makedirs(OUT, exist_ok=True)

def publish(raw, n, meta):
    sp = 0.25 * (raw[0::2, 0::2].astype(np.float32) + raw[0::2, 1::2] + raw[1::2, 0::2] + raw[1::2, 1::2])
    sp = dehot(sp); lo, hi = np.percentile(sp, 2), np.percentile(sp, 99.8)
    fn = os.path.join(OUT, "frame_%03d.jpg" % n)
    cv2.imwrite(fn, (np.clip((sp - lo) / max(hi - lo, 1), 0, 1) ** 0.5 * 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 85])
    rec.artifact("preview", fn, device="camera", meta=meta)                # -> the dashboard's preview pane
p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 1); n = 0
try:
    while time.time() - T0 < a.max_minutes * 60:
        img, w, h, info = p.grab(timeout=a.exp + 90); n += 1
        raw = np.clip(img, 0, 65535); hfd, k = measure(raw)
        try: publish(raw, n, {"what": "donutstack focus", "exposure": a.exp, "gain": a.gain,
                              "hfd_arcsec": round(hfd * a.scale, 1) if hfd else None, "stars": k})
        except Exception as ex: log("  (dashboard publish failed: %s)" % ex)
        if hfd is None: log("#%d only %d stars -- cloud, or too defocused to see" % (n, k)); continue
        log("#%-3d HFD %5.1f\"  (%.2f superpx, %d stars)  defocus ~%4.0f um" % (n, hfd * a.scale, hfd, k, hfd * 1.41 * a.pixel_um * a.fratio))
finally:
    p.close(); log("done")
