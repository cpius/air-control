#!/usr/bin/env python3
"""Score a frame for a bright, round, Moon-sized disc -- to tell the daytime Moon from lit
cumulus in a finder search (moonfind's bright-area test fires on cloud and sky gradients).

    python3 pointing/discscore.py --png FMA180/moonsearch/step03.png --radius 72

Box filter: mean inside r < 0.8R minus mean of the annulus 1.15R..1.6R, divided by the
frame's robust spread. A disc brighter than everything around it scores high; a cloud edge
scores roughly half (only one side of the annulus is darker). Prints the best score and
where, in the PNG's pixel frame (moonfind's PNGs are superpixels, 960x540 at bin 2).
"""
import argparse
import numpy as np, cv2

ap = argparse.ArgumentParser()
ap.add_argument("--png", required=True)
ap.add_argument("--radius", type=float, default=72.0, help="disc radius in PNG pixels (Moon at 180 mm, bin 2 = ~72)")
a = ap.parse_args()

img = cv2.imread(a.png, cv2.IMREAD_GRAYSCALE).astype(np.float32)
f = 4                                                   # work at 1/4 scale
sm = cv2.resize(img, (img.shape[1] // f, img.shape[0] // f), interpolation=cv2.INTER_AREA)
R = a.radius / f
def disk(r):
    n = int(np.ceil(r)); y, x = np.mgrid[-n:n + 1, -n:n + 1]; return (x * x + y * y <= r * r).astype(np.float32)
inner = disk(0.8 * R); inner /= inner.sum()
outer = disk(1.6 * R); ring = disk(1.15 * R); pad = (outer.shape[0] - ring.shape[0]) // 2
ring = np.pad(ring, pad); ann = outer - ring; ann /= ann.sum()
mi = cv2.filter2D(sm, -1, inner, borderType=cv2.BORDER_REFLECT)
ma = cv2.filter2D(sm, -1, ann, borderType=cv2.BORDER_REFLECT)
spread = np.percentile(sm, 95) - np.percentile(sm, 5) + 1e-6
score = (mi - ma) / spread
m = int(np.ceil(R))                                     # disc centre at least one radius inside the frame
score[:m, :] = score[-m:, :] = -9; score[:, :m] = score[:, -m:] = -9
y, x = np.unravel_index(score.argmax(), score.shape)
print("DISCSCORE %.2f at (%d,%d) of (%d,%d)  [>0.5 = disc-like; cloud edges ~0.2-0.4]" % (
    score[y, x], x * f, y * f, img.shape[1], img.shape[0]))
