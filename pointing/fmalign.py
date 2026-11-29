#!/usr/bin/env python3
"""Live finder-alignment readout: with the target centred in the MAIN scope's eyepiece (mount
untouched, tracking on), print where it sits in the FMA frame every frame while you nudge the
FMA in its clamp. Goal: the distance to --goal shrinks (default = frame centre).

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/fmalign.py --exp 0.0005 --gain 0          # Moon
    ASIAIR_HOST=192.168.1.40 python3 -u pointing/fmalign.py --point --exp 0.05 --gain 0    # star/planet

Never moves the mount or a focuser. Moon: disc centroid, or the uncut limb + radius when the disc
runs off the frame edge. --point: strongest point source. Frames land as PNGs (latest.png) for the
dashboard. 2026-11-21: the FMA was knocked against the balcony ledge and the C8's aim point ended
up 1.9 deg outside the FMA frame.
"""
import argparse, os, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=0.0005); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--point", action="store_true", help="track the strongest point source instead of the Moon's disc")
ap.add_argument("--min-snr", type=float, default=12.0, help="--point: ignore sources weaker than this (Saturn: use ~200 so faint stars don't count)")
ap.add_argument("--radius", type=float, default=72.0, help="Moon radius, superpx (FMA180 bin 2)")
ap.add_argument("--goal", default=None, help="X,Y superpx to aim for (default: frame centre)")
ap.add_argument("--minutes", type=float, default=15.0)
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/FMA180/fmalign-" + time.strftime("%Y-%m-%d_%H%M")))
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)

def moon_xy(sp):
    g = cv2.GaussianBlur(sp, (0, 0), 3); bg = np.median(g); m = g > bg + 0.5 * (g.max() - bg)
    if m.sum() < 50: return None
    ys, xs = np.nonzero(m); c = np.array([xs.mean(), ys.mean()]); R = a.radius
    if m[-2:, :].any() and not m[:2, :].any(): c[1] = ys.min() + R
    elif m[:2, :].any() and not m[-2:, :].any(): c[1] = ys.max() - R
    if m[:, -2:].any() and not m[:, :2].any(): c[0] = xs.min() + R
    elif m[:, :2].any() and not m[:, -2:].any(): c[0] = xs.max() - R
    return c

def point_xy(sp):
    hp = cv2.GaussianBlur(sp, (0, 0), 1.5) - cv2.GaussianBlur(sp, (0, 0), 25)
    hp[:8, :] = hp[-8:, :] = 0; hp[:, :8] = hp[:, -8:] = 0
    mad = float(np.median(np.abs(hp - np.median(hp)))) * 1.4826 + 1e-6
    y, x = np.unravel_index(hp.argmax(), hp.shape); snr = hp[y, x] / mad
    point_xy.snr = snr
    return np.array([x, y], float) if snr > a.min_snr else None

p = Pipes(a.host); p.setup("preview", a.exp, a.gain, a.bin)
prev = None; n = 0
try:
    while time.time() - T0 < a.minutes * 60:
        img, w, h, info = p.grab(); n += 1
        sp = superpix(img).astype(np.float32); H, W = sp.shape
        goal = np.array([float(v) for v in a.goal.split(",")]) if a.goal else np.array([W / 2, H / 2])
        c = point_xy(sp) if a.point else moon_xy(sp)
        if c is None:
            log("#%-3d target NOT in the FMA frame%s" % (n, " (strongest point only %.0f sigma)" % point_xy.snr if a.point else ""))
        else:
            d = c - goal; dist = float(np.hypot(*d))
            trend = "" if prev is None else ("  CLOSER" if dist < prev - 5 else ("  farther" if dist > prev + 5 else "  ="))
            prev = dist
            inside = 0 <= c[0] < W and 0 <= c[1] < H
            log("#%-3d at (%4.0f,%4.0f)  %s of goal by %+4.0f x, %+4.0f y  -> %4.0f superpx = %4.0f'%s%s" % (
                n, c[0], c[1], "  " if inside else "OFF-FRAME,", d[0], d[1], dist, dist * 13.3 / 60, trend,
                "   <<< ALIGNED" if dist < 20 else "") + ("  [%.0f sigma]" % point_xy.snr if a.point else ""))
        lo, hi = np.percentile(sp, 0.5), np.percentile(sp, 99.9)
        png = (np.clip((sp - lo) / max(hi - lo, 1), 0, 1) ** 0.5 * 255).astype(np.uint8)
        cv2.circle(png, (int(goal[0]), int(goal[1])), 10, 255, 1)
        cv2.imwrite(os.path.join(a.outdir, "latest.png"), png)
        if n % 5 == 0: cv2.imwrite(os.path.join(a.outdir, "f%04d.png" % n), png)
finally:
    p.close(); log("stopped after %d frames" % n)
