#!/usr/bin/env python3
"""Push every new sub in a run folder to the dashboard's preview pane, without touching the camera or the run.

Watches DIR for new sub_XXXX.npy (raw RGGB uint16, as capture/fmarun.py saves them), writes a stretched JPEG
(superpixel; --channel R for H-alpha) and records it as a dashboard 'preview' artifact with the sub's stats.

    python3 -u capture/previewwatch.py --dir ~/ASICAP/FMA180/california-ha-2026-11-21-run2 --channel R
"""
import argparse, glob, json, os, sys, time
import numpy as np, cv2
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from recorder import rec

ap = argparse.ArgumentParser()
ap.add_argument("--dir", required=True); ap.add_argument("--channel", default="all", choices=["all", "R", "G", "B"])
ap.add_argument("--poll", type=float, default=3.0); ap.add_argument("--max-hours", type=float, default=4.0)
a = ap.parse_args()
d = os.path.expanduser(a.dir); T0 = time.time(); seen = set(glob.glob(os.path.join(d, "sub_*.npy")))
def log(s): print("%s +%5.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
def show(fn):
    raw = np.load(fn).astype(np.float32)
    if a.channel == "R": im = raw[0::2, 0::2]
    elif a.channel == "G": im = 0.5 * (raw[0::2, 1::2] + raw[1::2, 0::2])
    elif a.channel == "B": im = raw[1::2, 1::2]
    else: im = 0.25 * (raw[0::2, 0::2] + raw[0::2, 1::2] + raw[1::2, 0::2] + raw[1::2, 1::2])
    im = ndimage.gaussian_filter(im, 0.7)                     # light smooth -- never a median (it erases focused stars)
    lo, hi = np.percentile(im, 5), np.percentile(im, 99.7)
    out = fn.replace(".npy", "_preview.jpg")
    cv2.imwrite(out, (np.clip((im - lo) / max(hi - lo, 1), 0, 1) ** 0.5 * 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 85])
    meta = {"what": os.path.basename(d), "sub": os.path.basename(fn), "channel": a.channel}
    try:
        recs = [json.loads(l) for l in open(os.path.join(d, "subs.jsonl"))]
        r = [x for x in recs if x.get("file") == fn]
        if r: meta.update({k: r[-1].get(k) for k in ("exp", "gain", "median", "p999")})
    except Exception: pass
    rec.artifact("preview", out, device="camera", meta=meta); return out
log("watching %s (%d subs already there)" % (d, len(seen)))
for fn in sorted(seen)[-1:]:
    log("published %s" % os.path.basename(show(fn)))
while time.time() - T0 < a.max_hours * 3600:
    now = set(glob.glob(os.path.join(d, "sub_*.npy")))
    for fn in sorted(now - seen):
        time.sleep(1.0)                                       # let np.save finish
        try: log("published %s" % os.path.basename(show(fn)))
        except Exception as e: log("failed on %s: %s" % (fn, e))
    seen = now; time.sleep(a.poll)
