#!/usr/bin/env python3
"""EAF focus scan on whatever the MAIN camera sees (any camera, any page), one frame
per position, scored for structure. For finding focus from scratch on a terrestrial
or blurred target with a new camera/spacer train.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/eafscan.py --pos 38000,34500,31000 --exp 1.5 --gain 300 --bin 2 \
        --limits 5000,60000 --outdir ~/ASICAP/FMA180/eafscan

Per position: median, p99.9, sharp (2x2-folded, median-filtered Sobel energy / mean^2, the
fine metric), coarse (same on an 8x block-averaged frame), contrast (std/mean of the
4x-binned frame -- what a smooth defocused field lacks). Positions are visited in the order
given; every move arrives going DOWN (lib/eaf.py). Leaves the EAF at --park if given,
otherwise at the best-'coarse' position.
"""
import argparse, json, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, metrics, superpix, move_to, focuser_pos

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--pos", required=True, help="comma list of EAF positions, visited in order")
ap.add_argument("--page", default="preview", choices=["preview", "focus"])
ap.add_argument("--exp", type=float, default=1.0); ap.add_argument("--gain", type=int, default=200)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--frames", type=int, default=1, help="frames per position (scores are averaged)")
ap.add_argument("--limits", default="5000,60000", help="EAF LO,HI allowed")
ap.add_argument("--park", type=int, default=None)
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/telemetry/eafscan-" + time.strftime("%Y-%m-%d_%H%M")))
a = ap.parse_args()
daypipes.HOST = a.host
daypipes.LO, daypipes.HI = [int(x) for x in a.limits.split(",")]
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()
def log(s): print("%s +%6.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)


def coarse_metric(img):
    sp = superpix(img); h, w = (sp.shape[0] // 8) * 8, (sp.shape[1] // 8) * 8
    b = sp[:h, :w].reshape(h // 8, 8, w // 8, 8).mean(axis=(1, 3)).astype(np.float64)
    m = max(b.mean(), 1.0); gx = b[:, 2:] - b[:, :-2]; gy = b[2:, :] - b[:-2, :]
    return float((gx[1:-1, :] ** 2 + gy[:, 1:-1] ** 2).mean()) / m ** 2 * 1e4


def save_png(img, path):
    import cv2
    sp = superpix(img); lo, hi = np.percentile(sp, 0.5), np.percentile(sp, 99.9)
    x = np.clip((sp - lo) / max(hi - lo, 1.0), 0, 1)
    cv2.imwrite(path, (np.arcsinh(x * 10) / np.arcsinh(10) * 255).astype(np.uint8))


p = Pipes(a.host)
log("EAF at %d; scanning %s" % (focuser_pos(p), a.pos))
p.setup(a.page, a.exp, a.gain, a.bin)
rows = []
try:
    for pos in [int(x) for x in a.pos.split(",")]:
        got = move_to(p, pos)
        sc = []
        for f in range(a.frames):
            img, w, h, info = p.grab()
            sp = superpix(img)
            b4 = sp[:(sp.shape[0] // 4) * 4, :(sp.shape[1] // 4) * 4]
            b4 = b4.reshape(b4.shape[0] // 4, 4, b4.shape[1] // 4, 4).mean(axis=(1, 3))
            mt = metrics(img, roi=(0, 0, sp.shape[1], sp.shape[0]))
            sc.append(dict(median=float(np.median(sp)), p999=float(np.percentile(sp, 99.9)),
                           sharp=mt["tenengrad"], coarse=coarse_metric(img), contrast=float(b4.std() / max(b4.mean(), 1))))
            save_png(img, os.path.join(a.outdir, "eaf%06d_%d.png" % (got, f)))
        r = {k: float(np.mean([s[k] for s in sc])) for k in sc[0]}; r["pos"] = got; rows.append(r)
        log("EAF %6d  median %7.0f  p99.9 %7.0f  sharp %8.3f  coarse %8.3f  contrast %.4f  [%dx%d]" % (
            got, r["median"], r["p999"], r["sharp"], r["coarse"], r["contrast"], w, h))
        json.dump(rows, open(os.path.join(a.outdir, "scan.json"), "w"), indent=1)
    best = max(rows, key=lambda r: r["coarse"])
    log("best coarse at EAF %d (coarse %.3f, sharp %.3f, contrast %.4f)" % (best["pos"], best["coarse"], best["sharp"], best["contrast"]))
    tgt = a.park if a.park is not None else best["pos"]
    log("parking EAF at %d" % move_to(p, tgt))
finally:
    p.close()
