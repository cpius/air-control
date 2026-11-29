#!/usr/bin/env python3
"""Three(+)-point polar alignment, measure only: rotate the RA axis ONLY (register Dec fixed) through N
hour angles east of the meridian, plate-solve each frame with ASTAP (pointing/astapsolve.py), and fit
the mount's RA axis as the normal of the plane through the solved points in the Earth-fixed
(hour angle, Dec of date) frame. Reports the axis error in azimuth and altitude.

Needs no view of the pole (east balcony). Never touches the knobs; never syncs the mount.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/pa3p.py --dec 30 --ha=-3.5,-2.67,-1.83,-1.0 \
        --camera "ZWO ASI664MC" --exp 3 --gain 200 --scale 13.25 --side west --allow-flip-first \
        --outdir frames/pa3p

--side: pier side to measure on (west = targets east of the meridian). --allow-flip-first: the first goto
may change the pier side (a deliberate flip; heartbeat every second); every later goto must keep it.
--scale: arcsec per 2x2 cell of the BINNED frame (FMA180 + 664 at bin 2: 13.25).
--daz/--dalt: rough register-minus-true offsets used ONLY for the horizon check (true alt/az printed).
"""
import argparse, datetime as dt, json, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--dec", type=float, required=True, help="register Dec held for every point, deg")
ap.add_argument("--ha", required=True, help="comma list of register hour angles, h (negative = east)")
ap.add_argument("--camera", default="ZWO ASI664MC")
ap.add_argument("--exp", type=float, default=3.0); ap.add_argument("--gain", type=int, default=200)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--scale", type=float, required=True, help="arcsec per 2x2 cell of the binned frame")
ap.add_argument("--side", required=True, choices=["west", "east"])
ap.add_argument("--allow-flip-first", action="store_true")
ap.add_argument("--ha-margin", type=float, default=0.3, help="h: no point closer than this to the register meridian")
ap.add_argument("--daz", type=float, default=13.5); ap.add_argument("--dalt", type=float, default=-1.5)
ap.add_argument("--min-alt", type=float, default=25.0); ap.add_argument("--az-range", default="30,215")
ap.add_argument("--lon", type=float, default=12.555278); ap.add_argument("--lat", type=float, default=55.689444)
ap.add_argument("--outdir", required=True)
ap.add_argument("--scale-tol", type=float, default=0.005, help="reject a solve whose plate scale differs from --scale by more than this fraction (false matches through cloud)")
ap.add_argument("--merge", action="store_true", help="add to the solved points already in OUTDIR/pa3p.json (same mount setup, knobs untouched)")
ap.add_argument("--tag", default="", help="file-name tag so a merged run does not overwrite earlier frames")
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.outdir, exist_ok=True)
KEY = os.path.join(HERE, "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)

# ---------------------------------------------------------------- astronomy (no astropy here)
def jd(t): return t / 86400.0 + 2440587.5
def lst_h(t): return ((18.697374558 + 24.06570982441908 * (jd(t) - 2451545.0)) + a.lon / 15.0) % 24
def vec(ra_deg, dec_deg):
    r, d = math.radians(ra_deg), math.radians(dec_deg); return np.array([math.cos(d) * math.cos(r), math.cos(d) * math.sin(r), math.sin(d)])
def Rz(x): c, s = math.cos(x), math.sin(x); return np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]])
def Ry(x): c, s = math.cos(x), math.sin(x); return np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
def precess(ra_deg, dec_deg, t):
    T = (jd(t) - 2451545.0) / 36525.0; as2r = math.pi / 180 / 3600
    zeta = (2306.2181 * T + 0.30188 * T * T) * as2r; z = (2306.2181 * T + 1.09468 * T * T) * as2r; th = (2004.3109 * T - 0.42665 * T * T) * as2r
    v = Rz(-z) @ Ry(th) @ Rz(-zeta) @ vec(ra_deg, dec_deg)
    return math.degrees(math.atan2(v[1], v[0])) % 360, math.degrees(math.asin(v[2]))
def radec_to_altaz(ha_h, dec_deg):
    h, d, p = math.radians(ha_h * 15), math.radians(dec_deg), math.radians(a.lat)
    sa = math.sin(d) * math.sin(p) + math.cos(d) * math.cos(p) * math.cos(h); alt = math.asin(sa)
    az = math.atan2(-math.cos(d) * math.sin(h), math.sin(d) * math.cos(p) - math.cos(d) * math.sin(p) * math.cos(h))
    return math.degrees(alt), math.degrees(az) % 360

# ---------------------------------------------------------------- mount
m = Air(a.host, 4400, timeout=15)
def mcall(n, p=None):
    global m
    for k in range(3):
        try: return m.call(n, p or [], timeout=15)
        except Exception: time.sleep(0.5); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
info = lambda: mcall("scope_get_info")["result"]

def goto(ra, dec, allow_flip=False):
    i = info()
    if not allow_flip and i["pier_side"] != a.side:
        raise SystemExit("ABORT: pier_side %r, expected %r" % (i["pier_side"], a.side))
    ha = ((i["sidereal_time"] - ra + 12) % 24) - 12
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin):
        raise SystemExit("ABORT: target register HA %+.2f h is too close to / across the meridian for pier %s" % (ha, a.side))
    m.drain_events(); mcall("scope_goto", [ra % 24, dec]); t1 = time.time(); last = 0
    while time.time() - t1 < 180:
        time.sleep(1.0); st = info()
        done = any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events())
        near = abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02
        if allow_flip or time.time() - last > 5:
            say("    slewing: RA %.4f Dec %+.3f  alt %.1f az %.1f  pier %s  move %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"], st.get("move_status")))
            last = time.time()
        if done or (near and time.time() - t1 > 2):
            break
    mcall("scope_set_track_mode", ["Sidereal"]); mcall("scope_set_track_state", [True]); time.sleep(1.5)
    st = info()
    if st["pier_side"] != a.side:
        raise SystemExit("ABORT: ended on pier %r, expected %r" % (st["pier_side"], a.side))
    return st

# ---------------------------------------------------------------- plan + horizon check
has = [float(x) for x in a.ha.split(",")]
azlo, azhi = [float(x) for x in a.az_range.split(",")]
plan = []
for h in has:
    ralt, raz = radec_to_altaz(h, a.dec)
    talt, taz = ralt - a.dalt, (raz - a.daz) % 360
    ok = talt >= a.min_alt and azlo <= taz <= azhi
    say("plan: HA %+.2f h Dec %+.1f -> register alt %.1f az %.1f -> est. true alt %.1f az %.1f %s" % (h, a.dec, ralt, raz, talt, taz, "ok" if ok else "BLOCKED?"))
    if not ok: raise SystemExit("ABORT: a point is below --min-alt or outside --az-range (east balcony)")
    plan.append(h)

s = Session(a.host, KEY, with_mount=False)
pts = json.load(open(os.path.join(a.outdir, "pa3p.json"))) if a.merge else []
if isinstance(pts, dict): pts = pts["points"]
say("merging %d earlier points" % len(pts)) if a.merge else None
try:
    st = s.c("get_camera_state")
    if not (isinstance(st, dict) and st.get("name") == a.camera and st.get("state") != "close"):
        s.c("stop_exposure"); s.c("close_camera"); time.sleep(1.5); s.c("get_connected_cameras")
        say("open %s -> %s" % (a.camera, s.c("open_camera", [a.camera]))); time.sleep(2)
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8)
    s.c("set_camera_bin", [a.bin]); s.set_exp(a.exp, a.gain)
    for k, h in enumerate(plan):
        ra = (lst_h(time.time() + 20) - h) % 24
        say("point %d: register HA %+.2f h -> goto RA %.4f h Dec %+.2f%s" % (k, h, ra, a.dec, "  (FLIP to pier %s)" % a.side if k == 0 and a.allow_flip_first else ""))
        st = goto(ra, a.dec, allow_flip=(k == 0 and a.allow_flip_first))
        say("  arrived: RA %.4f Dec %+.3f alt %.1f az %.1f pier %s track %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"], st["is_enable_track"]))
        # one frame, gated on the Exposure event
        for attempt in range(3):
            s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time(); ready = False
            while time.time() - t < a.exp + 30:
                if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): ready = True; break
                s.c("get_camera_state"); time.sleep(0.3)
            if ready: break
            say("  no Exposure complete -- retry"); s.c("stop_exposure"); time.sleep(1)
        tmid = t + a.exp / 2
        time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
        raw = next(iter(files.values())); w, hh = hdr["width"], hdr["height"]
        img = np.frombuffer(raw, dtype=np.uint16).reshape(hh, w).astype(np.float32)
        sp = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]
        npy = os.path.join(a.outdir, "pa3p%s_%d.npy" % (a.tag, k)); np.save(npy, sp)
        try:   # dashboard preview pane
            from recorder import rec; from daypipes import save_png
            rec.artifact("preview", save_png(sp, npy[:-4] + ".png"), point=k, ha=h)
        except Exception as e: say("  (dashboard preview failed: %s)" % e)
        fov = sp.shape[0] * a.scale / 3600.0
        cmd = [sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", npy, "--ra", "%.4f" % st["RA"], "--dec", "%.3f" % st["Dec"],
               "--fov", "%.4f" % fov, "--radius", "15", "--s1", "1", "--s2", "4"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=300).stdout
        mm = re.search(r"SOLVED centre ICRS RA ([0-9.]+) deg .* Dec ([-+0-9.]+) ; scale ([0-9.]+)", out)
        if not mm:
            say("  NO SOLUTION:\n" + "\n".join("    " + l for l in out.splitlines()[-6:])); continue
        ra_j, dec_j, sc = float(mm.group(1)), float(mm.group(2)), float(mm.group(3))
        if abs(sc / a.scale - 1) > a.scale_tol:
            say("  REJECTED solve: scale %.3f\" vs %.3f\" expected (%.1f%% off) -- likely a false match" % (sc, a.scale, 100 * (sc / a.scale - 1))); continue
        ra_d, dec_d = precess(ra_j, dec_j, tmid)
        ha_true = ((lst_h(tmid) * 15 - ra_d + 180) % 360 - 180) / 15
        pts.append(dict(k=k, t=tmid, reg_ra=st["RA"], reg_dec=st["Dec"], ra_j2000=ra_j, dec_j2000=dec_j, ra_date=ra_d, dec_date=dec_d, ha=ha_true, scale=sc))
        talt, taz = radec_to_altaz(ha_true, dec_d)
        say("  SOLVED J2000 RA %.4fh Dec %+.4f (%.3f\"/cell) -> of date HA %+.4f h Dec %+.4f -> true alt %.2f az %.2f" % (ra_j / 15, dec_j, sc, ha_true, dec_d, talt, taz))
        json.dump(pts, open(os.path.join(a.outdir, "pa3p.json"), "w"), indent=1)
finally:
    s.close()

if len(pts) < 3:
    raise SystemExit("only %d solved points: cannot fit the axis" % len(pts))
# Earth-fixed frame: x toward HA 0 on the equator, y toward HA -6h (east), z to the pole
P = np.array([vec(-p["ha"] * 15, p["dec_date"]) for p in pts])
c = P.mean(axis=0); U, S, Vt = np.linalg.svd(P - c); n = Vt[-1]
if n[2] < 0: n = -n
resid = (P - c) @ n
# axis -> (HA, Dec) -> alt/az
ax_dec = math.degrees(math.asin(n[2])); ax_ha = -math.degrees(math.atan2(n[1], n[0])) / 15
alt, az = radec_to_altaz(ax_ha, ax_dec)
daz = ((az + 180) % 360) - 180
say("RA AXIS: alt %.3f deg (pole %.3f) -> %+.1f' %s ; az %+.3f deg -> %.1f' %s ; plane residuals %s arcsec" % (
    alt, a.lat, (alt - a.lat) * 60, "TOO HIGH" if alt > a.lat else "too low", daz, abs(daz) * 60, "EAST of north" if daz > 0 else "WEST of north",
    np.round(np.degrees(resid) * 3600, 1).tolist()))
if len(pts) >= 4:
    for j in range(len(pts)):
        Q = np.delete(P, j, axis=0); cq = Q.mean(axis=0); nq = np.linalg.svd(Q - cq)[2][-1]
        if nq[2] < 0: nq = -nq
        aq, zq = radec_to_altaz(-math.degrees(math.atan2(nq[1], nq[0])) / 15, math.degrees(math.asin(nq[2])))
        say("  without point %d: alt %+.1f' az %+.1f'" % (pts[j]["k"], (aq - a.lat) * 60, (((zq + 180) % 360) - 180) * 60))
say("total polar error %.1f' (axis %.3f deg from the pole)" % (math.degrees(math.acos(min(1, n[2]))) * 60, math.degrees(math.acos(min(1, n[2])))))
json.dump(dict(points=pts, axis=dict(alt=alt, az=az, daz_arcmin=daz * 60, dalt_arcmin=(alt - a.lat) * 60, resid_arcsec=(np.degrees(resid) * 3600).tolist())),
          open(os.path.join(a.outdir, "pa3p.json"), "w"), indent=1)
