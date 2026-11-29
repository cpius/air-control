#!/usr/bin/env python3
"""Live focus readout for the 585 Air's GUIDE sensor on an extended scene (a far landmark by day).

The guide sensor (ASI220MM, on-axis, beside the main sensor) is focused by a knob on the camera body.
Its focus is an OFFSET from the main sensor's, so it can be set in daylight: focus the MAIN camera on a
distant landmark with the EAF first, then turn the knob until this number peaks. Once both sensors are
sharp on the same far target they stay parfocal on stars (the EAF refocuses both together).

Stars are not needed, so this uses scene sharpness, not HFD (guidefocus_live*.py are the star versions):
    ten    Sobel energy / mean^2 (x1e4)            HIGHER IS BETTER
    ratio  fine (3 vs 9 px) / mid (9 vs 41 px) band-pass power -- illumination-invariant, HIGHER IS BETTER
Each reading is the median of --avg frames, because ground-level seeing over roofs wobbles a terrestrial
target. Keep the mount still (tracking off) and the scene fixed while turning.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/guidescene.py --exp 0.01 --gain 100
    ASIAIR_HOST=192.168.1.40 python3 -u focus/guidescene.py --subframe 480,270 --avg 1    # weak Wi-Fi
    ASIAIR_HOST=192.168.1.40 python3 -u focus/guidescene.py --restore-only

Ownership: the 4400 guide service holds the guide sensor; it is released on start and restored on exit
(Ctrl-C included): guide camera reconnected on 4400 by NAME (IDs shift when the 664 is plugged in),
--main reopened as the main camera on 4700.
"""
import argparse, os, sys, time, math, signal
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST", "192.168.1.40"))
ap.add_argument("--guide-cam", default="ZWO ASI220MM Air")
ap.add_argument("--main", default="ZWO ASI585MC Air", help="camera to reopen as main on exit")
ap.add_argument("--exp", type=float, default=0.01, help="starting exposure, s")
ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--auto-exp", action=argparse.BooleanOptionalAction, default=True, help="settle exposure first (p99.5 at 25-75%%)")
ap.add_argument("--page", default="focus", choices=["focus", "preview"], help="focus page is faster (~0.4 s/frame)")
ap.add_argument("--bin", type=int, default=1)
ap.add_argument("--subframe", default=None, help="W,H centred ROI on the preview page (e.g. 480,270 = 1/16 of the data on a weak link); reset to full frame on exit")
ap.add_argument("--avg", type=int, default=3, help="frames per reading (median)")
ap.add_argument("--roi", default=None, help="x0,y0,x1,y1 in frame px; default the central half")
ap.add_argument("--save", default=None, help="directory: save the best frame as PNG + npy")
ap.add_argument("--restore-only", action="store_true", help="just give the guide sensor back to 4400 and reopen --main")
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)


def call4400(m, p, t=20):
    g = Air(a.host, 4400, timeout=t)
    try:
        return g.call(m, p, timeout=t)
    finally:
        g.close()


def release_guide():
    r = call4400("set_connected", [{"camera": False}])
    say("4400 set_connected camera false -> %s" % r.get("code", r))


def restore(p):
    try:
        if a.subframe:
            p.c("stop_exposure")
            say("guide subframe back to full -> %s" % p.c("set_subframe", [{"x": 0, "y": 0, "width": 1920, "height": 1080}]))
        p.c("stop_exposure"); p.c("close_camera"); time.sleep(1.5); p.c("get_connected_cameras")
        r = p.c("open_camera", [a.main]); time.sleep(2.0)
        say("4700 open_camera %r -> %s, state %s" % (a.main, r, p.c("get_camera_state")))
    except Exception as e:
        say("reopen %s failed: %s" % (a.main, e))
    try:
        cams = call4400("get_connected_cameras", []).get("result") or []
        gid = next((c["id"] for c in cams if c.get("name") == a.guide_cam), None)
        say("4400 cameras %s -> guide id %s" % ([(c.get("name"), c.get("id")) for c in cams], gid))
        if gid is not None:
            say("4400 set_camera_idx %s -> %s" % (gid, call4400("set_camera_idx", [int(gid)]).get("code")))
        r = call4400("set_connected", [{"camera": True}])
        say("4400 set_connected camera true -> %s" % r)
    except Exception as e:
        say("4400 restore failed: %s -- run with --restore-only" % e)


def metric(img):
    h, w = img.shape
    if a.roi:
        x0, y0, x1, y1 = [int(v) for v in a.roi.split(",")]
    else:
        x0, y0, x1, y1 = w // 4, h // 4, 3 * w // 4, 3 * h // 4
    import cv2
    c = img[y0:y1, x0:x1].astype(np.float32)
    c = cv2.medianBlur(c, 3)                                       # hot pixels
    mean = max(float(c.mean()), 1.0)
    gx = cv2.Sobel(c, cv2.CV_32F, 1, 0, ksize=3); gy = cv2.Sobel(c, cv2.CV_32F, 0, 1, ksize=3)
    ten = float((gx * gx + gy * gy).mean()) / mean ** 2 * 1e4
    b3, b9, b41 = (cv2.blur(c, (k, k)) for k in (3, 9, 41))
    fine, mid = float((b3 - b9).std()), float((b9 - b41).std())
    return ten, fine / max(mid, 1e-6), mean


from daypipes import Pipes
p = Pipes(a.host)
stop = {"now": False}
signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))

if a.restore_only:
    restore(p); p.close(); sys.exit(0)

try:
    release_guide()
    p.c("stop_exposure"); p.c("close_camera"); time.sleep(1.5); p.c("get_connected_cameras")
    r = p.c("open_camera", [a.guide_cam]); time.sleep(2.0)
    st = p.c("get_camera_state")
    say("4700 open_camera %r -> %s, state %s" % (a.guide_cam, r, st))
    if not (isinstance(st, dict) and st.get("name") == a.guide_cam):
        raise SystemExit("guide sensor did not open as main -- restoring")
    if a.subframe:
        a.page = "preview"
        p.setup("preview", a.exp, a.gain, a.bin)
        sw, sh = [int(v) for v in a.subframe.split(",")]
        r = p.c("set_subframe", [{"x": (1920 // a.bin - sw) // 2, "y": (1080 // a.bin - sh) // 2, "width": sw, "height": sh}])
        say("set_subframe %dx%d centred -> %s (reads back %s)" % (sw, sh, r, p.c("get_subframe")))
    exp = a.exp
    for k in range(6 if a.auto_exp else 0):
        p.setup(a.page, exp, a.gain, a.bin)
        img, w, h, info = p.grab(timeout=exp + 20)
        q = float(np.percentile(img, 99.5)) / (65535.0 if info["depth"] == 16 else 255.0)
        say("auto-exp %dx%d %.4fs g%d: p99.5 %.0f%%" % (w, h, exp, a.gain, 100 * q))
        if 0.25 <= q <= 0.75:
            break
        exp = min(max(exp * (0.15 if q > 0.97 else 0.5 / max(q, 0.003)), 0.0001), 10.0)
    p.setup(a.page, exp, a.gain, a.bin)
    say("readout: ten and ratio, HIGHER IS BETTER; median of %d frames; Ctrl-C to stop and restore" % a.avg)
    best = None; hist = []
    while not stop["now"]:
        vals = []; last = None
        for k in range(a.avg):
            img, w, h, info = p.grab(timeout=exp + 20)
            vals.append(metric(img)); last = img
        ten, ratio, mean = (float(np.median([v[i] for v in vals])) for i in range(3))
        hist.append(ten)
        tag = ""
        if best is None or ten > best[0] * 1.02:
            tag = "  BEST" if best is not None else ""
            best = (ten, ratio, time.strftime("%H:%M:%S"))
            if a.save:
                os.makedirs(a.save, exist_ok=True)
                np.save(os.path.join(a.save, "guide_best.npy"), last.astype(np.uint16))
        elif ten < best[0] * 0.9:
            tag = "  worse than best (%.2f at %s)" % (best[0], best[2])
        bar = "#" * max(1, min(60, int(60 * ten / max(best[0], 1e-6))))
        say("ten %8.3f  ratio %.3f  mean %6.0f  %-60s%s" % (ten, ratio, mean, bar, tag))
except KeyboardInterrupt:
    pass
finally:
    say("restoring cameras")
    restore(p)
    p.close()
    if 'best' in dir() and best:
        say("best reading: ten %.3f ratio %.3f at %s" % best)
