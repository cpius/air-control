#!/usr/bin/env python3
"""Feed the dashboard's PREVIEW pane with the autorun subs: watch the local session folders that capture/nightwatch.py
copies subs into, render each new .fit as an auto-stretched, debayered PNG (shrunk 4x) and announce it with
rec.artifact("preview", ...). Read-only on the subs; never talks to the Air.

    python3 -u capture/subpreview.py --session "~/ASICAP/2026-11-28 Session/Light" --poll 10
"""
import argparse, glob, os, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from recorder import rec

ap = argparse.ArgumentParser()
ap.add_argument("--session", required=True, help="folder holding <target>/ subfolders of .fit subs")
ap.add_argument("--out", default=None, help="PNG folder (default: <session>/../Preview)")
ap.add_argument("--poll", type=float, default=10.0)
ap.add_argument("--shrink", type=int, default=4)
ap.add_argument("--backfill", type=int, default=3, help="also render the newest N existing subs at start")
a = ap.parse_args()
SES = os.path.expanduser(a.session)
OUT = os.path.expanduser(a.out or os.path.join(os.path.dirname(SES.rstrip("/")), "Preview")); os.makedirs(OUT, exist_ok=True)
def say(*x): print(time.strftime("%H:%M:%S"), *x, flush=True)

def readfits(f):
    raw = open(f, "rb").read(); i = 0; hdr = {}
    while True:
        blk = raw[i:i + 2880]; i += 2880; done = False
        for k in range(0, 2880, 80):
            card = blk[k:k + 80].decode("ascii", "replace")
            if card.startswith("END"): done = True; break
            if "=" in card[:10]: hdr[card[:8].strip()] = card[10:].split("/")[0].strip()
        if done: break
    w, h, bz = int(hdr["NAXIS1"]), int(hdr["NAXIS2"]), float(hdr.get("BZERO", 0))
    n = w * h * 2
    if len(raw) < i + n: raise ValueError("incomplete file")
    return (np.frombuffer(raw[i:i + n], dtype=">i2").astype(np.int32) + int(bz)).astype(np.uint16).reshape(h, w)

def render(f):
    img = readfits(f)
    rgb = cv2.cvtColor(img, cv2.COLOR_BayerBG2RGB).astype(np.float32)       # RGGB = cv2 BayerBG
    rgb = cv2.resize(rgb, (rgb.shape[1] // a.shrink, rgb.shape[0] // a.shrink), interpolation=cv2.INTER_AREA)
    out = np.empty_like(rgb)
    for c in range(3):                                                    # per-channel stretch = rough colour balance
        ch = rgb[:, :, c]; lo, hi = np.percentile(ch, 25), np.percentile(ch, 99.8)
        out[:, :, c] = np.clip((ch - lo) / max(hi - lo, 1), 0, 1) ** 0.5
    png = os.path.join(OUT, os.path.splitext(os.path.basename(f))[0] + ".png")
    cv2.imwrite(png, (out[:, :, ::-1] * 255).astype(np.uint8))
    return png

seen = set()
files = sorted(glob.glob(os.path.join(SES, "*", "*.fit")), key=os.path.getmtime)
seen.update(files[:-a.backfill] if a.backfill else files)
say("watching %s -> %s (%d existing subs, backfilling %d)" % (SES, OUT, len(files), min(a.backfill, len(files))))
while True:
    for f in sorted(glob.glob(os.path.join(SES, "*", "*.fit")), key=os.path.getmtime):
        if f in seen: continue
        if time.time() - os.path.getmtime(f) < 3: continue          # still being copied
        try:
            png = render(f); seen.add(f)
            rec.artifact("preview", png, target=os.path.basename(os.path.dirname(f)), sub=os.path.basename(f))
            say("preview", os.path.basename(png))
        except Exception as e:
            say("skip %s: %s" % (os.path.basename(f), e)); seen.add(f)
    time.sleep(a.poll)
