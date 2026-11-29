#!/usr/bin/env python3
"""Put a bright extended target (M1, a planetary nebula...) in the C8 (585 Air) frame without the FMA:
goto the target's JNow position plus the C8-vs-register offset, grab a C8 frame, find the target as the
brightest extended blob, and move it to the frame centre with the measured C8 sky mapping (K, cells/deg,
from boresight.py; negated on the other pier side). Guarded gotos only (never across the register meridian).

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/c8centre.py --ra 5.57553 --dec 22.0145 \
        --c8-offset-e -26.8 --c8-offset-n 8.7 --side west --exp 10 --gain 252 --out frames/m1centre
"""
import argparse, datetime as dt, json, math, os, sys, time
import numpy as np, cv2
from scipy import ndimage
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--ra", type=float, required=True, help="J2000 RA, h"); ap.add_argument("--dec", type=float, required=True, help="J2000 Dec, deg")
ap.add_argument("--c8-offset-e", type=float, default=0.0, help="arcmin: where the C8 points relative to the register, east (+)")
ap.add_argument("--c8-offset-n", type=float, default=0.0, help="arcmin: ... north (+)")
ap.add_argument("--model", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frames", "2026-11-22-config", "boresight_east2.json"))
ap.add_argument("--model-side", default="east", help="pier side the K matrix was measured on")
ap.add_argument("--side", required=True, choices=["west", "east"]); ap.add_argument("--ha-margin", type=float, default=0.3)
ap.add_argument("--exp", type=float, default=10); ap.add_argument("--gain", type=int, default=252)
ap.add_argument("--blob-sigma", type=float, default=8.0, help="cells: smoothing that keeps the nebula, kills stars")
ap.add_argument("--tol", type=float, default=1.0, help="arcmin")
ap.add_argument("--iters", type=int, default=3)
ap.add_argument("--no-goto", action="store_true", help="skip the initial goto (already near)")
ap.add_argument("--out", required=True)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.out, exist_ok=True)
KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)

def jd(t): return t / 86400.0 + 2440587.5
def precess(ra_deg, dec_deg, t):
    T = (jd(t) - 2451545.0) / 36525.0; s = math.pi / 180 / 3600
    zeta = (2306.2181 * T + 0.30188 * T * T) * s; z = (2306.2181 * T + 1.09468 * T * T) * s; th = (2004.3109 * T - 0.42665 * T * T) * s
    r, d = math.radians(ra_deg), math.radians(dec_deg); v = np.array([math.cos(d) * math.cos(r), math.cos(d) * math.sin(r), math.sin(d)])
    Rz = lambda x: np.array([[math.cos(x), math.sin(x), 0], [-math.sin(x), math.cos(x), 0], [0, 0, 1]])
    Ry = lambda x: np.array([[math.cos(x), 0, -math.sin(x)], [0, 1, 0], [math.sin(x), 0, math.cos(x)]])
    v = Rz(-z) @ Ry(th) @ Rz(-zeta) @ v
    return math.degrees(math.atan2(v[1], v[0])) % 360 / 15, math.degrees(math.asin(v[2]))

K = np.array(json.load(open(a.model))["cams"]["ZWO ASI585MC Air"]["K_refit"])
if a.model_side != a.side: K = -K                       # a meridian flip turns the field 180 degrees
Ki = np.linalg.inv(K)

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
    m.drain_events(); mcall("scope_goto", [ra % 24, dec]); t1 = time.time()
    while time.time() - t1 < 120:
        time.sleep(1); st = info()
        if any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events()): break
        if abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02 and time.time() - t1 > 2: break
    mcall("scope_set_track_mode", ["Sidereal"]); mcall("scope_set_track_state", [True]); time.sleep(1.5)
    st = info()
    if st["pier_side"] != a.side: raise SystemExit("ABORT: pier side changed")
    return st

s = Session(a.host, KEY, with_mount=False)
try:
    st = s.c("get_camera_state")
    if not (isinstance(st, dict) and st.get("name") == "ZWO ASI585MC Air" and st.get("state") != "close"):
        s.c("stop_exposure"); s.c("close_camera"); time.sleep(1.5); s.c("get_connected_cameras")
        say("open 585 ->", s.c("open_camera", ["ZWO ASI585MC Air"])); time.sleep(2)
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8)
    s.c("set_camera_bin", [2]); s.set_exp(a.exp, a.gain)
    if not a.no_goto:
        ra_n, dec_n = precess(a.ra * 15, a.dec, time.time())
        cd = math.cos(math.radians(dec_n))
        rra, rdec = ra_n - a.c8_offset_e / 60 / cd / 15, dec_n - a.c8_offset_n / 60
        say("target JNow RA %.4f h Dec %+.3f -> register goto RA %.4f Dec %+.3f (C8 offset %+.1f' E %+.1f' N)" % (ra_n, dec_n, rra, rdec, a.c8_offset_e, a.c8_offset_n))
        st = goto(rra, rdec); say("arrived RA %.4f Dec %+.3f alt %.1f az %.1f pier %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"]))
    for it in range(a.iters + 1):
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time()
        while time.time() - t < a.exp + 30:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): break
            s.c("get_camera_state"); time.sleep(0.3)
        time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
        raw = next(iter(files.values())); w, h = hdr["width"], hdr["height"]
        img = np.frombuffer(raw, dtype=np.uint16).reshape(h, w).astype(np.float32)
        sp = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]
        np.save(os.path.join(a.out, "c8_%d.npy" % it), sp)
        bg = ndimage.median_filter(cv2.resize(sp, (sp.shape[1] // 8, sp.shape[0] // 8), interpolation=cv2.INTER_AREA), 9)
        d = sp - cv2.resize(bg, (sp.shape[1], sp.shape[0]), interpolation=cv2.INTER_LINEAR)
        sm = ndimage.gaussian_filter(ndimage.median_filter(d, 5), a.blob_sigma)          # stars smoothed away, nebula kept
        mad = 1.4826 * np.median(np.abs(sm - np.median(sm))) + 1e-6
        y, x = np.unravel_index(sm.argmax(), sm.shape); snr = sm[y, x] / mad
        lo, hi = np.percentile(sp, [1, 99.7])
        cv2.imwrite(os.path.join(a.out, "c8_%d.png" % it), (np.clip((sp - lo) / max(hi - lo, 1), 0, 1) ** 0.5 * 255).astype(np.uint8))
        H, W = sp.shape; c = np.array([W / 2, H / 2])
        off = Ki @ (np.array([x, y]) - c) * 60          # arcmin: target sky offset from the frame centre (E, N)
        say("iter %d: brightest extended blob at cell (%d,%d) of %dx%d, %.0f sigma -> %.1f' E, %.1f' N of centre -> %s" % (
            it, x, y, W, H, snr, off[0], off[1], os.path.join(a.out, "c8_%d.png" % it)))
        if snr < 6:
            say("  no convincing nebula in the C8 frame (cloud, dew, or the target is outside) -- stopping"); sys.exit(3)
        if math.hypot(*off) < a.tol:
            say("CENTRED within %.1f'" % math.hypot(*off)); break
        if it == a.iters: say("not converged"); break
        i = info(); cd = math.cos(math.radians(i["Dec"]))
        st = goto(i["RA"] + off[0] / 60 / cd / 15, i["Dec"] + off[1] / 60)
        say("  moved %.1f' E %.1f' N" % (off[0], off[1]))
finally:
    s.close()
