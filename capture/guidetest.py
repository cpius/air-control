#!/usr/bin/env python3
"""Guided vs unguided, INTERLEAVED (ABBA), on the main camera: does guiding beat plain tracking on this rig?

1. Guide settings (4400): focal length, max pulse durations, mount guide rate, aggression; dither off (4700).
2. Guide camera by NAME on 4400, exposure, loop; the guide star is picked HERE from averaged 4500 stream frames
   (auto-selection does not work over RPC) and set with set_lock_position([x, y, True]) in 960x540 guide space.
3. guide(settle, recalibrate) -> wait for 'Guiding' (calibration slews the mount a little; ~1 min).
4. Subs on the main camera (preview page, bin 2), order G U U G G U U G ...: G = guiding on and settled,
   U = stop_capture (guiding off, tracking continues). Each sub: median FWHM, ecc and star count over SNR-gated
   stars (fieldsweep's adaptive moments), plus the guide RMS over that sub from GuideStep events.

    ASIAIR_HOST=192.168.1.40 python3 -u capture/guidetest.py --pairs 4 --exp 30 --gain 100 \
        --outdir frames/2026-11-28/guidetest

Never gotos. The mount must already be on target with tracking on.
"""
import argparse, json, math, os, sys, time, threading
import numpy as np, cv2
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session
from guide_image import GuideImage

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--guide-cam", default="ZWO ASI220MM Air")
ap.add_argument("--focal", type=int, default=1274, help="mm, the guider's focal length (set_setting focallength)")
ap.add_argument("--rate", type=float, default=0.75, help="mount guide rate, x sidereal")
ap.add_argument("--ra-aggr", type=float, default=0.5); ap.add_argument("--dec-aggr", type=float, default=0.6)
ap.add_argument("--max-dur", type=int, default=1500, help="ms, max RA/Dec pulse")
ap.add_argument("--guide-exp", type=int, default=2000, help="ms")
ap.add_argument("--recalibrate", action=argparse.BooleanOptionalAction, default=True)
ap.add_argument("--settle-s", type=float, default=15, help="extra wait after 'Guiding' before a guided sub")
ap.add_argument("--pairs", type=int, default=4)
ap.add_argument("--exp", type=float, default=30); ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--scale", type=float, default=0.939, help="arcsec per bin-2 px of the main camera (C8 11-28: 0.939)")
ap.add_argument("--outdir", required=True)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING); logging.getLogger("guidecam").setLevel(logging.WARNING)
os.makedirs(a.outdir, exist_ok=True)
KEY = os.path.join(HERE, "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
try:
    from recorder import rec
    from daypipes import save_png
except Exception:
    rec = None

# ---------------------------------------------------------------- 4400 with a keepalive + GuideStep collector
g = Air(a.host, 4400, timeout=15)
glock = threading.Lock()
steps = []          # (t, ra_arcsec, dec_arcsec)
def gcall(m, p=None, t=15):
    global g
    for k in range(3):
        try:
            with glock:
                r = g.call(m, p if p is not None else [], timeout=t)
            for e in g.drain_events():
                if e.get("Event") == "GuideStep":
                    steps.append((time.time(), e.get("RADistanceRaw"), e.get("DECDistanceRaw")))
            return r
        except Exception:
            time.sleep(0.5)
            with glock:
                try: g.close()
                except Exception: pass
                g = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
def gstate(): return gcall("get_app_state").get("result")
stop_ka = threading.Event()
def keepalive():
    while not stop_ka.is_set():
        try: gstate()
        except Exception: pass
        stop_ka.wait(3)
threading.Thread(target=keepalive, daemon=True).start()

s = Session(a.host, KEY, with_mount=False)

# ---------------------------------------------------------------- 1. settings
say("guide settings: focal %d mm, rate %.2fx, aggression RA %.2f Dec %.2f, max pulse %d ms, exposure %d ms" % (
    a.focal, a.rate, a.ra_aggr, a.dec_aggr, a.max_dur, a.guide_exp))
for kv in ({"focallength": a.focal}, {"max_dec_dur": a.max_dur}, {"max_ra_dur": a.max_dur}):
    say("  set_setting %s -> %s" % (kv, gcall("set_setting", [kv]).get("code")))
old_rate = gcall("scope_get_guide_rate").get("result")
r = gcall("scope_set_guide_rate", [a.rate]); say("  guide rate %s -> %s (code %s)" % (old_rate, a.rate, r.get("code")))
for ax, v in (("ra", a.ra_aggr), ("dec", a.dec_aggr)):
    r = gcall("set_algo_param", [ax, "aggression", v]); say("  %s aggression -> %s (code %s, reads %s)" % (
        ax, v, r.get("code"), gcall("get_algo_param", [ax, "aggression"]).get("result")))
try:
    d = s.c("get_dither")
    if isinstance(d, dict) and d.get("enable"):
        d["enable"] = False; say("  dither off -> %s" % s.c("set_dither", [d]))
except Exception as e:
    say("  dither read failed: %s" % e)

# ---------------------------------------------------------------- 2. guide camera + star pick
cams = gcall("get_connected_cameras").get("result") or []
gid = next((c["id"] for c in cams if c.get("name") == a.guide_cam), None)
say("guide camera %s id %s" % (a.guide_cam, gid))
gcall("stop_capture"); time.sleep(1)
if gid is not None: gcall("set_camera_idx", [int(gid)])
gcall("set_connected", [{"camera": True}]); time.sleep(2)
gcall("set_exposure", [a.guide_exp])
r = gcall("loop"); say("loop -> %s, state %s" % (r.get("code"), gstate()))

def pick_star():
    gi = GuideImage(a.host); gi.begin_streaming()
    acc = None; n = 0; t = time.time()
    try:
        for hdr, files in gi.frames():
            raw = next(iter(files.values()))
            if len(raw) != hdr["width"] * hdr["height"]: continue
            f = np.frombuffer(raw, dtype=np.uint8).reshape(hdr["height"], hdr["width"]).astype(np.float32)
            acc = f if acc is None else acc + f; n += 1
            if n >= 4 or time.time() - t > 40: break
    finally:
        gi.close()
    if acc is None: return None
    av = acc / n; h, w = av.shape
    np.save(os.path.join(a.outdir, "guide_stack.npy"), av)
    d = ndimage.gaussian_filter(av - ndimage.median_filter(av, 15), 1.0)
    sig = max(1.4826 * float(np.median(np.abs(d - np.median(d)))), 0.3)
    ys, xs = np.nonzero((d == ndimage.maximum_filter(d, 15)) & (d > 8 * sig))
    cand = []
    for y, x in zip(ys, xs):
        if not (0.12 * w < x < 0.88 * w and 0.15 * h < y < 0.85 * h): continue       # keep away from the edges
        if av[max(0, y - 1):y + 2, max(0, x - 1):x + 2].max() >= 250: continue       # saturated in the 8-bit preview
        if any((yy, xx) != (y, x) and abs(yy - y) < 10 and abs(xx - x) < 10 and d[yy, xx] > 0.3 * d[y, x] for yy, xx in zip(ys, xs)): continue
        cand.append((float(d[y, x] / sig), int(x), int(y)))
    cand.sort(reverse=True)
    say("guide stack %dx%d from %d frames: %d stars above 8 sigma, %d central candidates: %s" % (
        w, h, n, len(ys), len(cand), ["%.0f@(%d,%d)" % c for c in cand[:5]]))
    full = (gcall("get_camera_info").get("result") or {}).get("full_size", [960, 540])
    return [(x * full[0] / w, y * full[1] / h) for _, x, y in cand[:5]]

def lock_on(cands):
    for (x, y) in cands:
        r = gcall("set_lock_position", [float(x), float(y), False])
        t = time.time()
        while time.time() - t < 3 * a.guide_exp / 1000 + 3:
            st = gstate()
            if st in ("Selected", "Guiding", "Calibrating"): break
            time.sleep(0.5)
        say("set_lock_position (%.1f, %.1f, exact=False) -> code %s, lock now %s, state %s" % (
            x, y, r.get("code"), gcall("get_lock_position").get("result"), st))
        if st in ("Selected", "Guiding", "Calibrating"): return (x, y)
    return None

time.sleep(a.guide_exp / 1000 * 2 + 1)
cands = pick_star()
lock = lock_on(cands or [])
if lock is None: raise SystemExit("no guide star could be selected (state never reached 'Selected')")

# ---------------------------------------------------------------- 3. guide + calibrate
SETTLE = {"pixels": 1.5, "time": 10, "timeout": 60}
def start_guiding(recal):
    if gstate() == "Guiding": return True
    if gstate() not in ("Selected", "Looping"):
        gcall("loop"); time.sleep(a.guide_exp / 1000 * 2 + 1)
        if lock_on([lock]) is None and lock_on(pick_star() or []) is None:
            say("  could not re-select a guide star"); return False
    r = gcall("guide", [SETTLE, bool(recal)]); say("guide(recalibrate=%s) -> %s" % (recal, r.get("code", r)))
    t = time.time(); last = None
    while time.time() - t < 420:
        st = gstate()
        if st != last: say("  guide state %s (%.0fs)" % (st, time.time() - t)); last = st
        if st == "Guiding": return True
        if st in ("Stopped", "Idle", "LostLock") and time.time() - t > 10:
            say("  guiding failed: %s; calibrated=%s" % (st, gcall("get_calibrated").get("result"))); return False
        time.sleep(1)
    return False

if not start_guiding(a.recalibrate):
    raise SystemExit("could not start guiding")
say("calibrated: %s" % gcall("get_calibrated").get("result"))

# ---------------------------------------------------------------- 4. A/B subs
BOX = 9; SIG2FWHM = 2.3548
def measure(img):
    f = img.astype(np.float32); L = f[:-1, :-1] + f[1:, :-1] + f[:-1, 1:] + f[1:, 1:]
    sat = ndimage.binary_dilation((img >= 65000)[:-1, :-1], iterations=6)
    small = cv2.resize(L, (L.shape[1] // 32, L.shape[0] // 32), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(cv2.medianBlur(small, 5), (L.shape[1], L.shape[0]))
    d = L - bg; sig = 1.4826 * float(np.median(np.abs(d - np.median(d)))) or 1.0
    mx = ndimage.maximum_filter(d, 7)
    ys, xs = np.nonzero((d == mx) & (d > 10 * sig))
    keep = (ys > BOX + 2) & (ys < L.shape[0] - BOX - 3) & (xs > BOX + 2) & (xs < L.shape[1] - BOX - 3)
    ys, xs = ys[keep], xs[keep]; o = np.argsort(-d[ys, xs])[:800]
    yy, xx = np.mgrid[-BOX:BOX + 1, -BOX:BOX + 1].astype(np.float32)
    out = []
    for y, x in zip(ys[o], xs[o]):
        if sat[y, x]: continue
        c = np.clip(d[y - BOX:y + BOX + 1, x - BOX:x + BOX + 1], 0, None)
        x0 = y0 = 0.0; sxx = syy = 4.0; sxy = 0.0; okk = True
        for _ in range(12):
            det = sxx * syy - sxy * sxy
            if det <= 1e-6: okk = False; break
            dx, dy = xx - x0, yy - y0
            wgt = c * np.exp(-0.5 * np.clip((syy * dx * dx - 2 * sxy * dx * dy + sxx * dy * dy) / det, 0, 40)); sm = wgt.sum()
            if sm <= 0: okk = False; break
            x0, y0 = float((wgt * xx).sum() / sm), float((wgt * yy).sum() / sm); dx, dy = xx - x0, yy - y0
            sxx, syy, sxy = (float((wgt * q).sum() / sm) * 2 for q in (dx * dx, dy * dy, dx * dy))
            if sxx <= 0 or syy <= 0: okk = False; break
        if not okk or abs(x0) > 3 or abs(y0) > 3: continue
        tr, dif = sxx + syy, sxx - syy; rad = math.sqrt(max(dif * dif + 4 * sxy * sxy, 0)); v1, v2 = (tr + rad) / 2, (tr - rad) / 2
        if v2 <= 0.05: continue
        flux = float(c.sum()); noise = math.sqrt(max(math.pi * math.sqrt(v1 * v2) * 4, 1)) * sig
        if flux / noise < 20: continue
        out.append((SIG2FWHM * math.sqrt(math.sqrt(v1 * v2)), math.sqrt(v1 / v2), 0.5 * math.atan2(2 * sxy, dif)))
        if len(out) >= 300: break
    if len(out) < 5: return dict(n=len(out))
    S = np.array(out); e = S[:, 1]; th = S[:, 2]
    eps = (e ** 2 - 1) / (e ** 2 + 1); E = np.hypot((eps * np.cos(2 * th)).mean(), (eps * np.sin(2 * th)).mean())
    return dict(n=len(S), fwhm=float(np.median(S[:, 0])) * a.scale, ecc=float(np.median(e)), common=float(math.sqrt((1 + E) / (1 - E))),
                axis=float(np.degrees(0.5 * np.arctan2((eps * np.sin(2 * th)).mean(), (eps * np.cos(2 * th)).mean()))))

s.c("stop_solve"); s.c("stop_exposure"); time.sleep(0.6); s.c("set_page", ["preview"]); time.sleep(0.6)
s.c("set_camera_bin", [2]); s.set_exp(a.exp, a.gain)
def sub(tag):
    for attempt in range(3):
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time(); ready = False
        while time.time() - t < a.exp + 40:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): ready = True; break
            s.c("get_camera_state"); time.sleep(0.5)
        if ready: break
        say("  no Exposure complete -- retry"); s.c("stop_exposure"); time.sleep(1)
    t1 = time.time(); time.sleep(0.3)
    hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
    raw = next(iter(files.values())); w, hh = hdr["width"], hdr["height"]
    img = np.frombuffer(raw, dtype=np.uint16).reshape(hh, w)
    fn = os.path.join(a.outdir, "%s_%s" % (time.strftime("%H%M%S"), tag)); np.save(fn + ".npy", img)
    if rec is not None:
        try: rec.artifact("preview", save_png(img.astype(np.float32), fn + ".png", shrink=2), tag=tag)
        except Exception: pass
    return img, t, t1

rows = []
order = []
for k in range(a.pairs):
    order += (["G", "U"] if k % 2 == 0 else ["U", "G"])
say("A/B order: %s  (%.0f s subs, gain %d, bin 2)" % (" ".join(order), a.exp, a.gain))
try:
    for i, mode in enumerate(order):
        if mode == "G":
            if gstate() != "Guiding":
                if not start_guiding(False):
                    say("  #%d G: guiding would not restart -- skipping" % (i + 1)); continue
            time.sleep(a.settle_s)
        else:
            if gstate() in ("Guiding", "Calibrating", "Selected", "Looping"):
                gcall("stop_capture"); time.sleep(3)
        img, t0, t1 = sub(mode)
        st_during = gstate()
        m = measure(img)
        gs = [(ra, de) for (t, ra, de) in steps if t0 <= t <= t1 and ra is not None]
        grms = (math.sqrt(np.mean([r * r for r, _ in gs])), math.sqrt(np.mean([d * d for _, d in gs]))) if gs else (float("nan"), float("nan"))
        m.update(i=i + 1, mode=mode, guide_steps=len(gs), guide_rms_ra=grms[0], guide_rms_dec=grms[1], state_after=st_during, t=t0)
        rows.append(m); json.dump(rows, open(os.path.join(a.outdir, "guidetest.json"), "w"), indent=1)
        if m.get("fwhm"):
            say("#%d %s  FWHM %.2f\"  ecc %.3f  COMMON %.3f @ %+.0f deg  stars %d | guide steps %d rms RA %.2f\" Dec %.2f\"" % (
                i + 1, mode, m["fwhm"], m["ecc"], m["common"], m["axis"], m["n"], len(gs), grms[0], grms[1]))
        else:
            say("#%d %s  too few stars (%d)" % (i + 1, mode, m["n"]))
finally:
    stop_ka.set()
    G = [r for r in rows if r["mode"] == "G" and r.get("fwhm")]; U = [r for r in rows if r["mode"] == "U" and r.get("fwhm")]
    if G and U:
        f = lambda L, k: np.median([r[k] for r in L])
        say("SUMMARY guided (%d): FWHM %.2f\" ecc %.3f common %.3f | unguided (%d): FWHM %.2f\" ecc %.3f common %.3f" % (
            len(G), f(G, "fwhm"), f(G, "ecc"), f(G, "common"), len(U), f(U, "fwhm"), f(U, "ecc"), f(U, "common")))
    say("guiding left in state %s (stop with: capture/guide.py stop)" % gstate())
