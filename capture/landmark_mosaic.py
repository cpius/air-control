#!/usr/bin/env python3
"""Mosaic of a fixed terrestrial target (a building) on an alt/az grid.

For every tile: convert (alt, az) to RA/Dec with the MOUNT's own sidereal time and
latitude, scope_goto, wait for ScopeGoto complete, switch tracking OFF, then take
--frames preview frames and save their mean as a 16-bit FITS plus a debayered PNG.
Snake order (top row first), so consecutive tiles are neighbours.

    ASIAIR_HOST=192.168.1.40 python3 -u capture/landmark_mosaic.py \
        --az-min 41 --az-max 54.2 --az-step 2.2 --alt-min 1.5 --alt-max 7.0 --alt-step 1.1 \
        --exps 0.25,2.0 --gain 100 --frames 1

Stitch afterwards with tools that read tiles.json (pointing per tile) + the PNGs.
Never runs below --floor altitude; tracking is left OFF at the end.
"""
import argparse, json, math, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daypipes
from daypipes import Pipes
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--az-min", type=float, required=True); ap.add_argument("--az-max", type=float, required=True)
ap.add_argument("--az-step", type=float, required=True)
ap.add_argument("--alt-min", type=float, required=True); ap.add_argument("--alt-max", type=float, required=True)
ap.add_argument("--alt-step", type=float, required=True)
ap.add_argument("--exps", default="0.3", help="comma list of exposures per tile, s (e.g. 0.25,2.0 for HDR)")
ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--frames", type=int, default=1, help="frames averaged per exposure")
ap.add_argument("--row-offset", type=int, default=0, help="add to row indices (re-shooting part of a grid)")
ap.add_argument("--floor", type=float, default=0.5, help="never goto below this altitude, deg")
ap.add_argument("--outdir", default=os.path.expanduser("~/ASICAP/FMA180/mosaic-" + time.strftime("%Y-%m-%d_%H%M")))
a = ap.parse_args()
daypipes.HOST = a.host
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()


def log(s):
    print("%s +%6.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)


def frange(lo, hi, step):
    n = int(math.floor((hi - lo) / step + 1e-6)) + 1
    return [lo + i * step for i in range(n)]


alts = frange(a.alt_min, a.alt_max, a.alt_step)[::-1]          # top row first
azs = frange(a.az_min, a.az_max, a.az_step)
grid = []
for r, alt in enumerate(alts):
    row = azs if r % 2 == 0 else azs[::-1]
    for az in row:
        grid.append((r + a.row_offset, azs.index(az), alt, az))
log("%d tiles: %d rows (alt %s) x %d cols (az %s) -> %s" % (
    len(grid), len(alts), ["%.1f" % x for x in alts], len(azs), ["%.1f" % x for x in azs], a.outdir))

m = Air(a.host, 4400, timeout=15)


def mcall(method, params=None, timeout=10):
    """4400 call that survives the Air dropping an idle socket (it does, after ~15 s)."""
    global m
    for k in range(3):
        try:
            return m.call(method, params or [], timeout=timeout)
        except Exception as e:
            log("   4400 %s failed (%r) -- reconnecting" % (method, e))
            try:
                m.close()
            except Exception:
                pass
            time.sleep(1.0)
            m = Air(a.host, 4400, timeout=15)
    return m.call(method, params or [], timeout=timeout)


def minfo():
    return mcall("scope_get_info")["result"]


def goto_altaz(alt, az):
    if alt < a.floor:
        raise SystemExit("alt %.2f below --floor" % alt)
    i = minfo()
    lat = math.radians(i["Lat"]); h = math.radians(alt); A = math.radians(az)
    sd = math.sin(lat) * math.sin(h) + math.cos(lat) * math.cos(h) * math.cos(A)
    dec = math.asin(sd)
    ch = (math.sin(h) - math.sin(lat) * sd) / (math.cos(lat) * math.cos(dec))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, ch)))) / 15.0
    if math.sin(A) > 0:
        ha = -ha
    ra = (i["sidereal_time"] + 4.0 / 3600 - ha) % 24
    m.drain_events()
    r = mcall("scope_goto", [ra, math.degrees(dec)], timeout=15)
    if r.get("code") != 0:
        raise RuntimeError("scope_goto -> %s" % r)
    t = time.time(); done = False
    while time.time() - t < 90:
        time.sleep(0.7)
        for ev in m.drain_events():
            if ev.get("Event") == "ScopeGoto" and ev.get("state") in ("complete", "fail"):
                if ev.get("state") == "fail":
                    raise RuntimeError("ScopeGoto fail: %s" % ev)
                done = True
        if done:
            break
    mcall("scope_set_track_state", [False])
    s = minfo()
    if s["is_enable_track"]:
        mcall("scope_set_track_state", [False]); s = minfo()
    return s, time.time() - t, done


def write_fits(path, img, cards):
    h, w = img.shape
    hdr = [("SIMPLE", "T"), ("BITPIX", "16"), ("NAXIS", "2"), ("NAXIS1", str(w)), ("NAXIS2", str(h)),
           ("BZERO", "32768"), ("BSCALE", "1")] + cards
    head = "".join(("%-8s= %-20s" % (k, v) if v.startswith("'") else "%-8s= %20s" % (k, v)).ljust(80) for k, v in hdr)
    head += "END".ljust(80)
    head = head.ljust(((len(head) + 2879) // 2880) * 2880)
    data = (np.clip(img, 0, 65535).astype(np.int32) - 32768).astype(">i2").tobytes()
    with open(path, "wb") as f:
        f.write(head.encode("ascii")); f.write(data); f.write(b"\0" * ((-len(data)) % 2880))


def save_png(img, path):
    import cv2
    u = np.clip(img, 0, 65535).astype(np.uint16)
    rgb = cv2.cvtColor(u, cv2.COLOR_BayerRG2BGR).astype(np.float32)
    lo = np.percentile(rgb, 0.5, axis=(0, 1)); hi = np.percentile(rgb, 99.95, axis=(0, 1))
    x = np.clip((rgb - lo) / np.maximum(hi - lo, 1), 0, 1)
    x = np.arcsinh(x * 8) / np.arcsinh(8)
    cv2.imwrite(path, (x * 255).astype(np.uint8))


EXPS = [float(x) for x in a.exps.split(",")]
p = Pipes(a.host)
p.setup("preview", EXPS[0], a.gain, 1)
meta = []
old = os.path.join(a.outdir, "tiles.json")
if os.path.exists(old):                                  # appending to an earlier run of the same grid
    prev = json.load(open(old))
    done_rc = {(t["row"], t["col"]) for t in prev["tiles"]}
    meta = [t for t in prev["tiles"]]
    alts = sorted(set(prev["alts"]) | set(alts), reverse=True)
    grid = [g for g in grid if (g[0], g[1]) not in done_rc]
    log("appending to %d existing tiles; %d to shoot" % (len(meta), len(grid)))
try:
    for k, (r, c, alt, az) in enumerate(grid):
        s, dt, done = goto_altaz(alt, az)
        log("tile %2d/%d r%d c%d  target alt %.2f az %.2f -> mount alt %.2f az %.2f  (%.1fs, %s, track %s)" % (
            k + 1, len(grid), r, c, alt, az, s["Alt"], s["Az"], dt, "complete" if done else "NO EVENT", s["is_enable_track"]))
        time.sleep(1.0)                                   # let the tube settle
        base = os.path.join(a.outdir, "tile_r%d_c%d" % (r, c))
        files = []; longest = None
        order = EXPS if k % 2 == 0 else EXPS[::-1]          # alternate: one exposure change per tile
        for exp in order:
            e_i = EXPS.index(exp)
            if p.exp != exp:
                p.setup("preview", exp, a.gain, 1)
            acc = None; n = 0
            for f in range(a.frames):
                img, w, h, info = p.grab()
                if img.shape != (2160, 3840):
                    log("   frame %d is %dx%d (stale page?) -- skipped" % (f, w, h)); continue
                acc = img.astype(np.float64) if acc is None else acc + img; n += 1
            if not n:
                log("   NO usable frame at %.3fs" % exp); continue
            mean = acc / n
            fn = base + "_e%d.fit" % e_i
            write_fits(fn, mean, [("EXPTIME", "%.3f" % exp), ("GAIN", str(a.gain)), ("NCOMBINE", str(n)),
                                  ("BAYERPAT", "'RGGB    '"), ("OBJALT", "%.3f" % s["Alt"]), ("OBJAZ", "%.3f" % s["Az"])])
            files.append(os.path.basename(fn))
            if exp == max(EXPS):
                longest = mean
            sp = mean.reshape(1080, 2, 1920, 2).mean(axis=(1, 3))
            log("   %.3fs: %d frame(s)  median %.0f  p99.9 %.0f  max %.0f" % (exp, n, np.median(sp), np.percentile(sp, 99.9), sp.max()))
        if not files:
            continue
        save_png(longest if longest is not None else mean, base + ".png")   # quick look of the longest exposure
        meta.append(dict(row=r, col=c, alt=alt, az=az, mount_alt=s["Alt"], mount_az=s["Az"],
                         ra=s["RA"], dec=s["Dec"], pier=s["pier_side"], png=os.path.basename(base) + ".png",
                         fits=sorted(files), exps=EXPS))
        json.dump(dict(rows=len(alts), cols=len(azs), alts=alts, azs=azs, gain=a.gain, tiles=meta),
                  open(os.path.join(a.outdir, "tiles.json"), "w"), indent=1)
finally:
    p.close()
    try:
        mcall("scope_set_track_state", [False])
    except Exception:
        pass
    log("done: %d tiles in %s" % (len(meta), a.outdir))
