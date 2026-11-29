#!/usr/bin/env python3
"""Live STAR readout for focusing the 585 Air's guide sensor (ASI220MM, mono, on-axis) with its knob.

Releases the guide sensor from the 4400 guide service, opens it as the MAIN camera on 4700 by name, and prints
one line per reading (median of --avg frames):
  fwhm   median FWHM of SNR-gated, unsaturated stars (Gaussian-weighted adaptive moments), arcsec -- LOWER = sharper;
         the fine number near focus
  blob   median equivalent diameter of the brightest blobs above sky, arcsec -- LOWER = sharper; never pegs, so it
         is the number to follow while the stars are still donuts
Every frame goes to the dashboard preview pane; every reading is a step in the FOCUS pane (x = reading number).
Restores the guide sensor to 4400 BY NAME and --main as main camera on exit, Ctrl-C and SIGTERM included.

    ASIAIR_HOST=192.168.1.40 python3 -u focus/guidestar.py --exp 1 --gain 200 --scale 0.648 \
        --outdir frames/2026-11-28/guidefocus
    ASIAIR_HOST=192.168.1.40 python3 -u focus/guidestar.py --restore-only

Focus the MAIN camera first (EAF): the knob only moves the guide sensor. Never moves the mount or the EAF.
"""
import argparse, json, math, os, signal, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST", "192.168.1.40"))
ap.add_argument("--guide-cam", default="ZWO ASI220MM Air")
ap.add_argument("--main", default="ZWO ASI585MC Air", help="camera to reopen as main on exit")
ap.add_argument("--exp", type=float, default=1.0); ap.add_argument("--gain", type=int, default=200)
ap.add_argument("--page", default="preview", choices=["focus", "preview"])
ap.add_argument("--scale", type=float, default=0.648, help="arcsec per guide px at bin 1 (4.0 um at 1274 mm)")
ap.add_argument("--avg", type=int, default=2, help="frames per reading (median)")
ap.add_argument("--snr", type=float, default=15.0)
ap.add_argument("--outdir", required=True)
ap.add_argument("--minutes", type=float, default=30)
ap.add_argument("--restore-only", action="store_true")
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.outdir, exist_ok=True)
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
try:
    from recorder import rec
except Exception:
    rec = None
from daypipes import Pipes, save_png


def call4400(m, p, t=20):
    g = Air(a.host, 4400, timeout=t)
    try: return g.call(m, p, timeout=t)
    finally: g.close()


def restore(p):
    try:
        p.c("stop_exposure"); p.c("close_camera"); time.sleep(1.5); p.c("get_connected_cameras")
        for k in range(4):
            r = p.c("open_camera", [a.main]); time.sleep(2.0); st = p.c("get_camera_state")
            if isinstance(st, dict) and st.get("name") == a.main: break
            p.c("get_connected_cameras")
        say("4700 main camera back: %s -> %s" % (a.main, st))
    except Exception as e:
        say("reopen %s failed: %s" % (a.main, e))
    try:
        cams = call4400("get_connected_cameras", []).get("result") or []
        gid = next((c["id"] for c in cams if c.get("name") == a.guide_cam), None)
        if gid is not None: call4400("set_camera_idx", [int(gid)])
        r = call4400("set_connected", [{"camera": True}])
        say("4400 guide camera %s (id %s) reconnected -> code %s" % (a.guide_cam, gid, r.get("code")))
    except Exception as e:
        say("4400 restore failed: %s -- run with --restore-only" % e)


BOX = 15
def adaptive(cut, iters=12):
    n = cut.shape[0]; c = (n - 1) / 2.0
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    x0, y0, sxx, syy, sxy = c, c, 4.0, 4.0, 0.0
    for _ in range(iters):
        det = sxx * syy - sxy * sxy
        if det <= 1e-6: return None
        dx, dy = xx - x0, yy - y0
        r2 = (syy * dx * dx - 2 * sxy * dx * dy + sxx * dy * dy) / det
        f = cut * np.exp(-0.5 * np.clip(r2, 0, 40)); s = f.sum()
        if s <= 0: return None
        nx0, ny0 = float((f * xx).sum() / s), float((f * yy).sum() / s)
        dx, dy = xx - nx0, yy - ny0
        mxx, myy, mxy = (float((f * q).sum() / s) * 2.0 for q in (dx * dx, dy * dy, dx * dy))
        if mxx <= 0 or myy <= 0: return None
        moved = abs(nx0 - x0) + abs(ny0 - y0) + abs(mxx - sxx) + abs(myy - syy)
        x0, y0, sxx, syy, sxy = nx0, ny0, mxx, myy, mxy
        if moved < 1e-3: break
    if abs(x0 - c) > 3 or abs(y0 - c) > 3: return None
    tr, dif = sxx + syy, sxx - syy; rad = math.sqrt(max(dif * dif + 4 * sxy * sxy, 0.0))
    v1, v2 = (tr + rad) / 2, (tr - rad) / 2
    if v2 <= 0.05: return None
    return math.sqrt(v1), math.sqrt(v2), float(cut.sum())


def measure(img, sat):
    g = img.astype(np.float32)
    small = cv2.resize(g, (g.shape[1] // 16, g.shape[0] // 16), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(cv2.medianBlur(small, 5), (g.shape[1], g.shape[0]))
    d = g - bg; sig = 1.4826 * float(np.median(np.abs(d - np.median(d)))) or 1.0
    # blob diameters (defocus-proof)
    sm = cv2.GaussianBlur(d, (0, 0), 1.5)
    n, lab, stats, _ = cv2.connectedComponentsWithStats((sm > 5 * sig / 2.5).astype(np.uint8), 8)
    areas = sorted([int(stats[i, cv2.CC_STAT_AREA]) for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= 6
                    and stats[i, cv2.CC_STAT_WIDTH] < g.shape[1] // 3], reverse=True)[:12]
    blob = float(np.median([2 * math.sqrt(x / math.pi) for x in areas])) if len(areas) >= 2 else float("nan")
    # FWHM on unsaturated, isolated, SNR-gated peaks
    mx = cv2.dilate(sm, np.ones((9, 9), np.uint8))
    ys, xs = np.nonzero((sm == mx) & (sm > 8 * sig / 2.5))
    keep = (ys > BOX) & (ys < g.shape[0] - BOX - 1) & (xs > BOX) & (xs < g.shape[1] - BOX - 1)
    ys, xs = ys[keep], xs[keep]
    o = np.argsort(-sm[ys, xs])[:200]
    fw = []; nsat = 0
    for y, x in zip(ys[o], xs[o]):
        cut = d[y - BOX:y + BOX + 1, x - BOX:x + BOX + 1]
        if g[y - 2:y + 3, x - 2:x + 3].max() >= sat: nsat += 1; continue
        r = adaptive(np.clip(cut, 0, None))
        if r is None: continue
        smaj, smin, flux = r
        noise = math.sqrt(max(math.pi * smaj * smin * 4, 1)) * sig
        if flux / noise < a.snr: continue
        fw.append(2.3548 * math.sqrt(smaj * smin))
    return dict(fwhm=float(np.median(fw)) if len(fw) >= 3 else float("nan"), n=len(fw), blob=blob, nblob=len(areas), nsat=nsat,
                peak=float(np.percentile(g, 99.99)))


p = Pipes(a.host)
stop = {"now": False}
signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
if a.restore_only:
    restore(p); p.close(); sys.exit(0)

RUN = os.path.join(a.outdir, "run_guide_%s" % time.strftime("%H%M%S")); os.makedirs(RUN, exist_ok=True)
if rec is not None:
    rec.note("guidestar: guide-sensor knob focus, %s" % RUN, device="guide"); rec.artifact("focus_run", RUN)
best = None
try:
    r = call4400("set_connected", [{"camera": False}]); say("4400 guide camera released -> %s" % r.get("code"))
    p.c("stop_exposure"); p.c("close_camera"); time.sleep(1.5); p.c("get_connected_cameras")
    for k in range(4):
        r = p.c("open_camera", [a.guide_cam]); time.sleep(2.0); st = p.c("get_camera_state")
        if isinstance(st, dict) and st.get("name") == a.guide_cam: break
        p.c("get_connected_cameras")
    say("4700 open_camera %r -> state %s" % (a.guide_cam, st))
    if not (isinstance(st, dict) and st.get("name") == a.guide_cam):
        raise SystemExit("guide sensor did not open as main -- restoring")
    # post-open prime: one exposure that completes, else 4800 says 'there is no image now' and setup() hangs
    p.c("stop_exposure"); time.sleep(0.5); p.c("set_page", ["preview"]); time.sleep(0.5)
    p.c("set_camera_bin", [1]); p.c("set_control_value", ["Exposure", int(a.exp * 1e6)]); p.c("set_control_value", ["Gain", a.gain])
    p.s.air.drain_events(); p.c("start_exposure", ["light"]); t = time.time()
    while time.time() - t < a.exp + 30:
        if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in p.s.air.drain_events()): break
        time.sleep(0.3)
    say("primed (%.1fs)" % (time.time() - t)); time.sleep(0.5)
    p.setup(a.page, a.exp, a.gain, 1)
    say("readout: fwhm (fine) and blob (coarse), arcsec, LOWER = sharper; median of %d frames; turn BETWEEN readings" % a.avg)
    k = 0
    while not stop["now"] and time.time() - T0 < a.minutes * 60:
        ms = []; last = None
        for j in range(a.avg):
            img, w, h, info = p.grab(timeout=a.exp + 20)
            sat = 65000.0 if info["depth"] == 16 else 250.0
            ms.append(measure(img, sat)); last = img
        k += 1
        fw = float(np.nanmedian([m["fwhm"] for m in ms])) * a.scale if any(m["n"] >= 3 for m in ms) else float("nan")
        bl = float(np.nanmedian([m["blob"] for m in ms])) * a.scale if any(m["nblob"] >= 2 for m in ms) else float("nan")
        n = int(np.median([m["n"] for m in ms])); nsat = int(np.median([m["nsat"] for m in ms])); pk = max(m["peak"] for m in ms)
        key = fw if fw == fw else bl
        tag = ""
        if key == key and (best is None or key < best[0] * 0.98):
            tag = "  BEST" if best is not None else ""; best = (key, k, time.strftime("%H:%M:%S"))
        elif best is not None and key == key and key > best[0] * 1.15:
            tag = "  worse (best %.2f\" at #%d)" % (best[0], best[1])
        bar = "#" * max(1, min(60, int(60 * best[0] / key))) if best and key == key else ""
        say("#%03d  fwhm %5.2f\" (%3d stars)  blob %5.2f\"  sat %d  p99.99 %.0f  %-60s%s" % (k, fw, n, bl, nsat, pk, bar, tag))
        png = save_png(last, os.path.join(RUN, "step%03d.png" % k), shrink=2)
        json.dump(dict(step=k, label="#%d %s" % (k, time.strftime("%H:%M:%S")), focuser=k, requested=k, exposure_s=a.exp, gain=a.gain,
                       time=time.strftime("%H:%M:%S"), metric="guide FWHM (%d stars)" % n, unit='"', higher_is_better=False,
                       score=round(key, 3) if key == key else None, rejected=not key == key, blob=bl),
                  open(os.path.join(RUN, "step%03d.json" % k), "w"))
        if rec is not None:
            try: rec.artifact("preview", png, guide_fwhm=round(fw, 2) if fw == fw else None)
            except Exception: pass
except KeyboardInterrupt:
    pass
finally:
    say("restoring cameras")
    if best: json.dump(dict(parked=None, vertex=None, best=best[1], finished=True), open(os.path.join(RUN, "summary.json"), "w"))
    restore(p)
    p.close()
    if best: say("best reading: %.2f\" at #%d (%s)" % best)
