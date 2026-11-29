#!/usr/bin/env python3
"""Live sharpness meter for focusing BY HAND (FMA180 Pro helical focuser, any
manual focuser): you turn the ring, this prints one line per frame.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/manualfocus.py --page focus --bin 2 --exp 0.5 --gain 200

Never moves the mount or a focuser. Per frame it prints:
  sharp   contrast-normalised Sobel energy on the 2x2-folded, 3x3-median frame
          (daypipes.metrics 'tenengrad'): the fine-focus number, HIGHER = sharper
  coarse  the same on an 8x block-averaged frame: still moves when the blur is
          hundreds of pixels wide and 'sharp' is flat noise
  peak    p99.95 of the folded frame: lit windows / stars concentrate as focus
          improves, so this climbs too (until it saturates)
and a bar scaled to the best 'sharp' seen so far. An exposure change resets
the best (the numbers are not comparable across it).

Frames land as PNGs in --outdir (newest = latest.png) so the dashboard's
preview pane and anyone reading over the shoulder see the actual image.
"""
import argparse, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, metrics, superpix

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--page", default="focus", choices=["focus", "preview"], help="focus = fastest 16-bit path (centre crop)")
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--exp", type=float, default=0.5, help="seconds")
ap.add_argument("--gain", type=int, default=200)
ap.add_argument("--sat", type=float, default=50000.0, help="halve the exposure when peak exceeds this (16-bit ADU)")
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/FMA180/manualfocus-" + time.strftime("%Y-%m-%d_%H%M")))
ap.add_argument("--png-every", type=int, default=1)
ap.add_argument("--max-minutes", type=float, default=30.0)
ap.add_argument("--limb", action="store_true", help="Moon: report the limb edge width in arcsec (LOWER = sharper) as the main number")
ap.add_argument("--arcsec-px", type=float, default=3.32, help="bin-1 arcsec/px for --limb (FMA180 + 585: 3.32)")
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()


def log(s):
    print("%s +%6.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)


def coarse_metric(img):
    sp = superpix(img)
    h, w = (sp.shape[0] // 8) * 8, (sp.shape[1] // 8) * 8
    b = sp[:h, :w].reshape(h // 8, 8, w // 8, 8).mean(axis=(1, 3)).astype(np.float64)
    m = max(b.mean(), 1.0)
    gx = b[:, 2:] - b[:, :-2]; gy = b[2:, :] - b[:-2, :]
    return float((gx[1:-1, :] ** 2 + gy[:, 1:-1] ** 2).mean()) / m ** 2 * 1e4


def limb_width(img, arcsec_px):
    """Moon limb sharpness: median 0-100% edge width (contrast / gradient at the half-contrast
    crossing, scanned in from the sky side) over the sharpest third of position angles -- the
    bright limb, not the terminator. Green superpixels (2x2 RGGB). Returns arcsec, or None.
    Works in daylight (sky up to ~0.6 of the disc), unlike limbfocus.py's dark-sky check."""
    from scipy import ndimage
    im = img.astype(np.float32)
    g = ndimage.gaussian_filter(0.5 * (im[0::2, 1::2] + im[1::2, 0::2]), 0.7)
    sky = float(np.percentile(g, 2)); plat = float(np.percentile(g, 99)); C = plat - sky
    if C < 1500:
        return None
    thr = sky + 0.5 * C; skylim = sky + 0.1 * C
    gy, gx = np.gradient(g); gm = np.hypot(gx, gy)
    m = g > thr
    if m.sum() < 500:
        return None
    yy, xx = np.nonzero(m); cy, cx = yy.mean(), xx.mean()
    w, pa = [], []
    for axis in (0, 1):
        L = g if axis == 0 else g.T; G = gm if axis == 0 else gm.T
        for i in range(0, L.shape[0], 2):
            pr0 = L[i]
            for rev in (False, True):
                pr = pr0[::-1] if rev else pr0
                if pr[0] > skylim or pr[1] > skylim:
                    continue
                k = int(np.argmax(pr > thr))
                if k == 0 or pr[k] <= thr or k > len(pr) - 3:
                    continue
                j = len(pr) - 1 - k if rev else k
                y, x = (i, j) if axis == 0 else (j, i)
                if G[i, j] > 0:
                    w.append(C / G[i, j]); pa.append(np.degrees(np.arctan2(y - cy, x - cx)))
    if len(w) < 30:
        return None
    w = np.array(w); b = np.round(np.array(pa) / 10) * 10
    med = sorted(np.median(w[b == v]) for v in np.unique(b) if (b == v).sum() > 4)
    if not med:
        return None
    return float(np.median(med[:max(3, len(med) // 3)])) * 2 * arcsec_px


def save_png(img, path):
    import cv2
    sp = superpix(img)
    lo, hi = np.percentile(sp, 0.5), np.percentile(sp, 99.9)
    x = np.clip((sp - lo) / max(hi - lo, 1.0), 0, 1)
    x = np.arcsinh(x * 10) / np.arcsinh(10)
    cv2.imwrite(path, (x * 255).astype(np.uint8))


p = Pipes(a.host)
exp = a.exp
log("setup: page %s bin %d exp %.3fs gain %d -> PNGs in %s" % (a.page, a.bin, exp, a.gain, a.outdir))
p.setup(a.page, exp, a.gain, a.bin)
best = None; best_n = 0; n = 0; prev = None
lbest = None; lbest_n = 0; lprev = None
try:
    while time.time() - T0 < a.max_minutes * 60:
        img, w, h, info = p.grab()
        n += 1
        full = (0, 0, img.shape[1] // 2, img.shape[0] // 2)
        mt = metrics(img, roi=full)
        sharp = mt["tenengrad"]; co = coarse_metric(img)
        peak = float(np.percentile(superpix(img), 99.95))
        if best is None or sharp > best:
            best, best_n = sharp, n
        trend = "" if prev is None else ("  up" if sharp > prev * 1.05 else ("  DOWN" if sharp < prev * 0.95 else "  ="))
        prev = sharp
        bar = "#" * int(round(40 * sharp / best)) if best else ""
        if a.limb:
            lw = limb_width(img, a.arcsec_px * a.bin)
            if lw is not None and (lbest is None or lw < lbest):
                lbest, lbest_n = lw, n
            ltr = "" if lw is None or lprev is None else ("  better" if lw < lprev * 0.95 else ("  WORSE" if lw > lprev * 1.05 else "  ="))
            if lw is not None: lprev = lw
            lbar = "#" * int(round(40 * lbest / lw)) if lw and lbest else ""
            log("#%-4d LIMB %s  (best %s @#%d)%-8s %s   sharp %.3f  peak %6.0f  [%dx%d %.1fs]" % (
                n, "%5.1f\"" % lw if lw else "  -- ", "%.1f\"" % lbest if lbest else "--", lbest_n, ltr, lbar, sharp, peak, w, h, info["dt"]))
        else:
            log("#%-4d sharp %8.3f  coarse %8.3f  peak %6.0f  (best %.3f @#%d)%-6s %s  [%dx%d %.1fs]" % (
                n, sharp, co, peak, best, best_n, trend, bar, w, h, info["dt"]))
        if n % a.png_every == 0:
            fn = os.path.join(a.outdir, "f%04d.png" % n)
            save_png(img, fn)
            try:
                import shutil
                shutil.copyfile(fn, os.path.join(a.outdir, "latest.png"))
            except Exception:
                pass
        if peak > a.sat and exp > 0.002:
            exp /= 2
            log("peak %.0f > %.0f: exposure -> %.4fs; best RESET (not comparable)" % (peak, a.sat, exp))
            p.setup(a.page, exp, a.gain, a.bin)
            best = None; prev = None
finally:
    p.close()
    log("stopped after %d frames; best sharp %s @#%s" % (n, best, best_n))
