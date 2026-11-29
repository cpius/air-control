#!/usr/bin/env python3
"""Venus (or another bright planet) with the C8 + 585 Air: guarded goto, find it in the C8 frame
(spiral search if needed), centre with a MEASURED goto->pixel Jacobian, then auto-expose and shoot
a short bin-1 burst; keeps the sharpest frames, shift-and-adds them, saves PNGs.

    ASIAIR_HOST=192.168.1.40 python3 -u planetary/venusshot.py --body venus --side west \
        --off-e -37.7 --off-n -25.7 --out ../telemetry/2026-11-23/venus

Guarded gotos only: aborts if the pier side changes or the target is within --ha-margin of the
register meridian. Never flips. Prints a line at least every few seconds.
"""
import argparse, datetime as dt, math, os, sys, time
import numpy as np, cv2
from scipy import ndimage
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import logging
from air_rpc import Air
from session import Session
import planetephem as pe

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--body", default="venus")
ap.add_argument("--side", required=True, choices=["west", "east"]); ap.add_argument("--ha-margin", type=float, default=0.3)
ap.add_argument("--min-alt", type=float, default=12.0); ap.add_argument("--min-elong", type=float, default=15.0)
ap.add_argument("--off-e", type=float, default=0.0, help="arcmin: where the C8 points relative to the register, east (+)")
ap.add_argument("--off-n", type=float, default=0.0, help="arcmin: ... north (+)")
ap.add_argument("--det-exp", type=float, default=0.1, help="s, detection frames (bin 2)"); ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--step-e", type=float, default=22.0); ap.add_argument("--step-n", type=float, default=13.0)
ap.add_argument("--rings", type=int, default=3, help="spiral search rings around the first pointing")
ap.add_argument("--jac-step", type=float, default=2.0, help="arcmin test moves for the Jacobian")
ap.add_argument("--here", action="store_true", help="no goto: start the search where the mount points now")
ap.add_argument("--pre-e", type=float, default=0.0); ap.add_argument("--pre-n", type=float, default=0.0)
ap.add_argument("--east-px", default="-0.264,0.965", help="unit vector of sky-east in the frame (x right, y down); "
                "ASTAP on the 11-23 M97 subs, pier west")
ap.add_argument("--north-px", default="-0.965,-0.264")
ap.add_argument("--cell-arcsec", type=float, default=1.765, help="arcsec per 2x2 superpixel of the bin-2 frame")
ap.add_argument("--tol", type=float, default=0.5, help="arcmin centring tolerance")
ap.add_argument("--burst", type=int, default=12); ap.add_argument("--peak", type=float, default=0.6, help="fraction of full well")
ap.add_argument("--crop", type=int, default=400, help="bin-1 px crop around the planet")
ap.add_argument("--out", required=True)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.out, exist_ok=True)
KEY = os.path.join(HERE, "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)

m = Air(a.host, 4400, timeout=15)
def mcall(n, p=None):
    global m
    for k in range(3):
        try: return m.call(n, p or [], timeout=15)
        except Exception: time.sleep(0.5); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
info = lambda: mcall("scope_get_info")["result"]

def goto(ra, dec):
    i = info()
    if i["pier_side"] != a.side: raise SystemExit("ABORT: pier_side %r != %r" % (i["pier_side"], a.side))
    ha = ((i["sidereal_time"] - ra + 12) % 24) - 12
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin):
        raise SystemExit("ABORT: target HA %+.2f h too close to / across the register meridian" % ha)
    m.drain_events(); mcall("scope_goto", [ra % 24, dec]); t1 = time.time(); last = 0
    while time.time() - t1 < 120:
        time.sleep(1); st = info()
        if time.time() - last > 4: say("    slewing RA %.4f Dec %+.3f alt %.1f az %.1f pier %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"])); last = time.time()
        if st["pier_side"] != a.side: raise SystemExit("ABORT: pier side changed during slew -- stopped")
        if any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events()): break
        if abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.01 and abs(st["Dec"] - dec) < 0.01 and time.time() - t1 > 2: break
    mcall("scope_set_track_mode", ["Sidereal"]); mcall("scope_set_track_state", [True]); time.sleep(1.5)
    st = info()
    if st["pier_side"] != a.side: raise SystemExit("ABORT: pier side changed")
    return st

def nudge(de, dn):                      # arcmin on sky, relative to where the register is now
    i = info(); cd = math.cos(math.radians(i["Dec"]))
    return goto(i["RA"] + de / 60 / cd / 15, i["Dec"] + dn / 60)

s = Session(a.host, KEY, with_mount=False)
def frame(exp, binning):
    s.c("set_camera_bin", [binning]); s.set_exp(exp, a.gain)
    s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time()
    while time.time() - t < exp + 30:
        if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): break
        s.c("get_camera_state"); time.sleep(0.2)
    time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
    raw = next(iter(files.values()))
    return np.frombuffer(raw, dtype=np.uint16).reshape(hdr["height"], hdr["width"]).astype(np.float32)

def find(raw):
    """Brightest compact-but-resolved blob in the 2x2 superpixel image -> (x, y) superpixels, snr, peak raw."""
    sp = raw[0::2, 0::2] + raw[1::2, 0::2] + raw[0::2, 1::2] + raw[1::2, 1::2]
    sm = ndimage.median_filter(sp, 3)                              # hot pixels out
    bg = np.median(sm); mad = 1.4826 * np.median(np.abs(sm - bg)) + 1e-3
    y, x = np.unravel_index(sm.argmax(), sm.shape); pk = sm[y, x]
    snr = (pk - bg) / mad
    lab, n = ndimage.label(sm > bg + 0.5 * (pk - bg)); area = (lab == lab[y, x]).sum()
    w = np.clip(sm - (bg + 0.5 * (pk - bg)), 0, None) * (lab == lab[y, x])
    cy, cx = ndimage.center_of_mass(w)
    return cx, cy, snr, area, raw.max(), sp.shape

def seen(f):
    cx, cy, snr, area, mx, shp = f
    return snr > 40 and area >= 4

try:
    st = s.c("get_camera_state")
    if not (isinstance(st, dict) and st.get("name") == "ZWO ASI585MC Air"):
        raise SystemExit("ABORT: main camera is %r, expected the 585 Air" % st)
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8)
    b = pe.body(a.body, dt.datetime.now(dt.timezone.utc)); sun = pe.body("sun", dt.datetime.now(dt.timezone.utc))
    say("%s JNow RA %.4f h Dec %+.3f alt %.1f az %.1f  %.1f deg from the Sun (Sun alt %.1f)  diam %.1f\" illum %.0f%%" % (
        a.body, b["ra_h"], b["dec"], b["alt"], b["az"], b["elong"], sun["alt"], b["diam_arcsec"], 100 * b["illum"]))
    if b["alt"] < a.min_alt: raise SystemExit("ABORT: %s at alt %.1f < %.1f" % (a.body, b["alt"], a.min_alt))
    if b["elong"] < a.min_elong: raise SystemExit("ABORT: %s only %.1f deg from the Sun" % (a.body, b["elong"]))
    if a.here:
        say("--here: starting where the mount is")
    else:
        cd = math.cos(math.radians(b["dec"]))
        ra0, dec0 = b["ra_h"] - a.off_e / 60 / cd / 15, b["dec"] - a.off_n / 60
        say("goto register RA %.4f Dec %+.3f (C8 offset %+.1f' E %+.1f' N)" % (ra0, dec0, a.off_e, a.off_n))
        st = goto(ra0, dec0); say("arrived alt %.1f az %.1f pier %s" % (st["Alt"], st["Az"], st["pier_side"]))
    if a.pre_e or a.pre_n:
        say("pre-move %+.1f' E %+.1f' N" % (a.pre_e, a.pre_n)); nudge(a.pre_e, a.pre_n)

    # ---- find: first pointing, then a spiral of grid cells (frame is ~28' x 16')
    cells = sorted({(i, j) for i in range(-a.rings, a.rings + 1) for j in range(-a.rings, a.rings + 1)},
                   key=lambda c: (max(abs(c[0]), abs(c[1])), math.hypot(*c)))
    here = (0, 0); f = None
    for k, (i, j) in enumerate(cells):
        if (i, j) != here:
            nudge((i - here[0]) * a.step_e, (j - here[1]) * a.step_n); here = (i, j)
        raw = frame(a.det_exp, 2); f = find(raw)
        np.save(os.path.join(a.out, "search_%02d.npy" % k), raw[::4, ::4])
        say("  search cell %+d,%+d (%+.0f' E %+.0f' N): brightest snr %.0f area %d raw max %.0f -> %s" % (
            i, j, i * a.step_e, j * a.step_n, f[2], f[3], f[4], "FOUND" if seen(f) else "no"))
        if seen(f): break
    else:
        raise SystemExit("NOT FOUND in %d cells -- check the frames in %s" % (len(cells), a.out))
    W, H = f[5][1], f[5][0]; c = np.array([W / 2, H / 2])
    # ---- rough centre with the plate-solved orientation, so the Jacobian test moves can't push it out
    ev, nv = np.array([float(v) for v in a.east_px.split(",")]), np.array([float(v) for v in a.north_px.split(",")])
    for it in range(3):
        d = np.array(f[:2]) - c; oe, on = d @ ev * a.cell_arcsec / 60, d @ nv * a.cell_arcsec / 60
        say("  rough %d: planet at (%.0f, %.0f) of %dx%d = %+.1f' E %+.1f' N of centre" % (it, f[0], f[1], W, H, oe, on))
        if math.hypot(oe, on) < 2.0: break
        nudge(oe, on); f = find(frame(a.det_exp, 2))
        if not seen(f): raise SystemExit("lost %s during the rough centring move -- orientation guess wrong?" % a.body)

    # ---- Jacobian: pixels per arcmin for +E and +N test moves
    p0 = np.array(f[:2]); J = np.zeros((2, 2))
    for col, (de, dn) in enumerate([(a.jac_step, 0), (0, a.jac_step)]):
        nudge(de, dn); g = find(frame(a.det_exp, 2))
        if not seen(g): raise SystemExit("lost %s during the Jacobian move (%+.1f' E %+.1f' N)" % (a.body, de, dn))
        p1 = np.array(g[:2]); J[:, col] = (p1 - p0) / a.jac_step; p0 = p1
        say("  jacobian %s: %+.1f, %+.1f superpixels per arcmin" % ("E" if col == 0 else "N", *J[:, col]))
    Ji = np.linalg.inv(J)
    for it in range(6):
        off = Ji @ (c - p0)                                       # arcmin E, N to move the planet to the centre
        say("  centring %d: planet at (%.0f, %.0f) of %dx%d -> move %+.2f' E %+.2f' N" % (it, p0[0], p0[1], W, H, off[0], off[1]))
        if math.hypot(*off) < a.tol: break
        nudge(off[0], off[1]); g = find(frame(a.det_exp, 2))
        if not seen(g): raise SystemExit("lost %s while centring" % a.body)
        p0 = np.array(g[:2])
    say("CENTRED. now in the C8 frame centre")

    # ---- auto-expose at bin 1 on the planet's peak
    e = a.det_exp
    for k in range(7):
        raw = frame(e, 1); g = find(raw); x, y = int(g[0] * 2), int(g[1] * 2)
        r = a.crop // 2; sub = raw[max(0, y - r):y + r, max(0, x - r):x + r]; pk = np.percentile(sub, 99.98)
        say("  exposure test %.4f s: peak %.0f (%.0f%% FW)" % (e, pk, 100 * pk / 65535))
        if pk > 64000: e /= 4; continue
        if abs(pk / 65535 - a.peak) < 0.12: break
        e = max(0.0001, min(2.0, e * a.peak * 65535 / max(pk - np.median(sub), 50)))
    say("burst: %d x %.4f s bin 1 gain %d" % (a.burst, e, a.gain))
    crops = []
    for k in range(a.burst):
        raw = frame(e, 1); g = find(raw); x, y = int(g[0] * 2) // 2 * 2, int(g[1] * 2) // 2 * 2; r = a.crop // 2
        if x - r < 0 or y - r < 0 or x + r > raw.shape[1] or y + r > raw.shape[0]: say("  frame %d: planet near the edge, skipped" % k); continue
        cr = raw[y - r:y + r, x - r:x + r].copy(); crops.append(cr); np.save(os.path.join(a.out, "burst_%02d.npy" % k), cr)
        lum = cr[0::2, 0::2] + cr[1::2, 0::2] + cr[0::2, 1::2] + cr[1::2, 1::2]
        sharp = cv2.Laplacian(cv2.GaussianBlur(lum, (0, 0), 1.0), cv2.CV_32F).var() / max(lum.mean(), 1) ** 2
        say("  frame %d/%d: peak %.0f sharpness %.3g" % (k + 1, a.burst, cr.max(), sharp))
        crops[-1] = (sharp, cr)
    if not crops: raise SystemExit("no usable burst frames")
    crops.sort(key=lambda t: -t[0]); keep = [cr for _, cr in crops[:max(1, len(crops) // 2)]]
    def lum(cr): return (cr[0::2, 0::2] + cr[1::2, 0::2] + cr[0::2, 1::2] + cr[1::2, 1::2])
    ref = lum(keep[0]); acc = np.zeros_like(keep[0], dtype=np.float64)
    for cr in keep:
        (dx, dy), _ = cv2.phaseCorrelate(ref.astype(np.float64), lum(cr).astype(np.float64))
        M = np.float32([[1, 0, -2 * dx], [0, 1, -2 * dy]])
        acc += cv2.warpAffine(cr, M, (cr.shape[1], cr.shape[0]), flags=cv2.INTER_LINEAR)
    stack = (acc / len(keep)).astype(np.float32); np.save(os.path.join(a.out, "stack.npy"), stack)
    for name, img in (("best", keep[0]), ("stack", stack)):
        # OpenCV names Bayer codes from row 2: the 585's RGGB sensor is BayerBG (BayerRG swaps red and blue)
        rgb = cv2.cvtColor(np.clip(img, 0, 65535).astype(np.uint16), cv2.COLOR_BayerBG2BGR).astype(np.float32)
        lo = np.percentile(rgb, 5); hi = rgb.max()
        out = (np.clip((rgb - lo) / max(hi - lo, 1), 0, 1) ** 0.8 * 255).astype(np.uint8)
        out = cv2.resize(out, (out.shape[1] * 2, out.shape[0] * 2), interpolation=cv2.INTER_LANCZOS4)
        cv2.imwrite(os.path.join(a.out, "venus_%s_colour.png" % name), out)
        g = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY); cv2.imwrite(os.path.join(a.out, "venus_%s_mono.png" % name), g)
    say("DONE: kept %d of %d frames -> %s" % (len(keep), len(crops), a.out))
finally:
    s.close()
