#!/usr/bin/env python3
"""Short burst of full-resolution frames from the MAIN camera (any camera), aligned by phase
correlation on the green plane and averaged; saves a 16-bit FITS of the mean raw mosaic... no:
saves the aligned MEAN as a 16-bit debayered PNG plus a gently stretched JPEG, and each raw frame
as .npy for reprocessing.

    ASIAIR_HOST=192.168.1.40 python3 -u capture/moonburst.py --exp 0.002 --gain 0 --frames 8 \
        --auto --out ~/ASICAP/FMA180/moon_fma
--auto adjusts the exposure once so the 99.99th percentile sits near --target.
"""
import argparse, os, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--exp", type=float, default=0.002); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--frames", type=int, default=8)
ap.add_argument("--auto", action="store_true"); ap.add_argument("--target", type=float, default=42000.0)
ap.add_argument("--rot180", action="store_true", help="rotate the output 180 deg (refractor/SCT inversion)")
ap.add_argument("--out", required=True, help="path prefix")
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
os.makedirs(os.path.dirname(a.out), exist_ok=True)

p = Pipes(a.host); exp = a.exp
p.setup("preview", exp, a.gain, 1)
try:
    if a.auto:
        img, w, h, info = p.grab()
        lvl = np.percentile(img, 99.99) - np.percentile(img, 5)
        if lvl > 100:
            exp = float(np.clip(exp * a.target / lvl, 0.0001, 2.0))
            log("auto: p99.99-bg %.0f at %.4fs -> %.4fs" % (lvl, a.exp, exp))
            p.setup("preview", exp, a.gain, 1)
    frames = []
    for k in range(a.frames):
        img, w, h, info = p.grab()
        frames.append(img.astype(np.float32))
        np.save("%s_raw%02d.npy" % (a.out, k), img.astype(np.uint16))
        log("frame %d/%d %dx%d  max %.0f  p99.99 %.0f" % (k + 1, a.frames, w, h, img.max(), np.percentile(img, 99.99)))
finally:
    p.close()

# align on the green plane (2x2-binned, so shifts stay on whole Bayer quads)
def green(f):
    g = cv2.GaussianBlur((f[0::2, 1::2] + f[1::2, 0::2]) / 2, (0, 0), 1.5)
    return np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))   # edges: limb + craters
ref = green(frames[0]); win = cv2.createHanningWindow(ref.shape[::-1], cv2.CV_32F)
acc = np.zeros_like(frames[0]); n = 0
for k, f in enumerate(frames):
    (dx, dy), resp = cv2.phaseCorrelate(ref * win, green(f) * win)
    sx, sy = -int(round(dx)) * 2, -int(round(dy)) * 2          # whole quads
    acc += np.roll(np.roll(f, sy, axis=0), sx, axis=1); n += 1
    log("  frame %d shift (%+.1f, %+.1f) quads, response %.2f" % (k + 1, dx, dy, resp))
mean = acc / n
u16 = np.clip(mean, 0, 65535).astype(np.uint16)
rgb = cv2.cvtColor(u16, cv2.COLOR_BayerRG2BGR)
if a.rot180: rgb = cv2.rotate(rgb, cv2.ROTATE_180)
cv2.imwrite(a.out + "_mean16.png", rgb)
f = rgb.astype(np.float32); bg = np.percentile(f, 5, axis=(0, 1)); top = np.percentile(f, 99.995, axis=(0, 1))
g = (f - bg) / np.maximum(top - bg, 1); g = g / g.max(axis=(0, 1)).max() if g.max() > 1 else g
# neutral balance on the bright lunar surface
lit = g[g.mean(axis=2) > 0.3]
if len(lit): g = g * (lit.mean() / np.maximum(lit.mean(axis=0), 1e-6))
g = np.clip(g, 0, 1) ** (1 / 1.8)
# light unsharp mask
blur = cv2.GaussianBlur(g, (0, 0), 2.0); g = np.clip(g + 0.6 * (g - blur), 0, 1)
cv2.imwrite(a.out + ".jpg", (g * 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 93])
log("wrote %s.jpg and %s_mean16.png (%d frames, exp %.4fs, gain %d)" % (a.out, a.out, n, exp, a.gain))
