#!/usr/bin/env python3
"""Measure where each camera points relative to the Moon, and how its frame sits on the sky.

For each camera (opened by name as main): goto a base pointing, then small gotos around it
(+Dec, +RA, diagonal, base again), one preview frame each, robust circle fit to the Moon's limb.
Per camera, solve (linear least squares) the model

    m_i = a + K u_i + b (t_i - t0)

m = Moon centre in pixels, u = Moon ephemeris minus mount register in sky degrees
(dRA*cos(Dec), dDec), K = 2x2 pixels per sky degree (scale, rotation AND parity), b = linear
drift (polar-alignment error + Moon motion residual). Then the frame centre's sky offset from the
Moon, the frame corners, and the image north/east directions all follow.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/boresight.py --cams "ZWO ASI664MC:0.002:0.15,ZWO ASI585MC Air:0.005:0.05" \
        --daz 13.54 --dalt -1.47 --out frames/boresight.json

--cams: name:exposure_s:step_deg, comma-separated. --daz/--dalt: register offset that puts the Moon
where you want the base pointing (moonfind.py convention). Every move is a short goto; the base
pointing is re-asserted per camera. Never flips: refuses if the base is west of the meridian.
"""
import argparse, json, math, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session
import planetephem as pe

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--cams", required=True, help="name:exp_s:step_deg[:base_dRA_deg:base_dDec_deg],...")
ap.add_argument("--daz", type=float, default=0.0); ap.add_argument("--dalt", type=float, default=0.0)
ap.add_argument("--base-current", action="store_true", help="base = the mount register NOW (+ per-camera offsets), not Moon alt/az + daz/dalt")
ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--level", type=float, default=0.3, help="edge threshold as a fraction sky->disc (below maria contrast)")
ap.add_argument("--out", required=True)
ap.add_argument("--side", required=True, choices=["west", "east"], help="pier side to STAY on: every goto target must keep it (west = target east of the meridian)")
ap.add_argument("--ha-margin", type=float, default=0.05, help="h: refuse a goto target this close to the REGISTER meridian")
ap.add_argument("--snap", action="store_true", help="no moves: one frame per camera where the mount is, PNG + disc fit")
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)

m = Air(a.host, 4400, timeout=15)
def mcall(n, p=None, t=15):
    global m
    for k in range(3):
        try:
            return m.call(n, p or [], timeout=t)
        except Exception as e:
            say("  4400 %s failed (%r) -- reconnect" % (n, e)); time.sleep(1); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")

def info():
    return mcall("scope_get_info")["result"]

def check_side(where):
    i = info()
    if i["pier_side"] != a.side:
        raise SystemExit("ABORT (%s): pier_side is %r, expected %r -- not moving" % (where, i["pier_side"], a.side))
    return i

def goto(ra, dec):
    i = check_side("before goto")
    ha = ((i["sidereal_time"] - ra + 12) % 24) - 12
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin):
        raise SystemExit("ABORT: goto target HA %+.3f h is within %.2f h of the register meridian / on the other side (pier %s) -- refusing" % (ha, a.ha_margin, a.side))
    m.drain_events()
    r = mcall("scope_goto", [ra % 24, dec])
    t1 = time.time(); done = False
    while time.time() - t1 < 40:
        time.sleep(0.7)
        st = info()                                        # keeps 4400 from idling out
        for e in m.drain_events():
            if e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail"):
                done = True
                if e.get("state") == "fail": say("  goto FAIL %s" % e)
        near = abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02
        if done or (near and st.get("move_status", "none") == "none" and time.time() - t1 > 1.5): break
    took = time.time() - t1
    if took > 15: say("  goto took %.0fs -- suspicious" % took)
    mcall("scope_set_track_mode", ["Lunar"]); mcall("scope_set_track_state", [True])
    time.sleep(1.0)
    check_side("after goto")
    return r.get("code")

def base_radec():
    if a.base_current:
        i = info(); return i["RA"], i["Dec"]
    t = time.time()
    mo = pe.body("moon", __import__("datetime").datetime.fromtimestamp(t, __import__("datetime").timezone.utc))
    i = info()
    lat = math.radians(i["Lat"]); h = math.radians(mo["alt"] + a.dalt); A = math.radians(mo["az"] + a.daz)
    sd = math.sin(lat) * math.sin(h) + math.cos(lat) * math.cos(h) * math.cos(A); dec = math.asin(sd)
    ch = (math.sin(h) - math.sin(lat) * sd) / (math.cos(lat) * math.cos(dec))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, ch)))) / 15.0
    if math.sin(A) > 0: ha = -ha
    return (i["sidereal_time"] - ha) % 24, math.degrees(dec)

def moon_eph(t):
    import datetime as dt
    mo = pe.body("moon", dt.datetime.fromtimestamp(t, dt.timezone.utc))
    return mo["ra_h"], mo["dec"], mo["diam_arcsec"]

def open_cam(s, name):
    st = s.c("get_camera_state")
    if isinstance(st, dict) and st.get("name") == name and st.get("state") != "close":
        return
    for k in range(3):
        s.c("stop_exposure"); s.c("close_camera"); time.sleep(1.5); s.c("get_connected_cameras")
        r = s.c("open_camera", [name]); time.sleep(2.0)
        st = s.c("get_camera_state")
        say("  open_camera %r -> %s, state %s" % (name, r, st))
        if isinstance(st, dict) and st.get("name") == name and st.get("state") != "close":
            return
    raise RuntimeError("could not open %s" % name)

def grab(s, exp):
    for attempt in range(3):
        s.air.drain_events(); s.c("stop_solve")
        s.c("start_exposure", ["light"]); t = time.time(); ready = False
        while time.time() - t < exp + 30:
            for e in s.air.drain_events():
                if e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading"): ready = True
            if ready: break
            s.c("get_camera_state"); time.sleep(0.3)
        if ready: break
        say("  no Exposure complete -- retry"); s.c("stop_exposure"); time.sleep(1.0)
    tmid = t + exp / 2
    time.sleep(0.3)
    hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
    raw = next(iter(files.values())); w, h = hdr["width"], hdr["height"]
    r8 = np.frombuffer(raw, dtype=np.uint8)
    img = (r8.reshape(h, w) if r8.size == w * h else r8.view(np.uint16).reshape(h, w)).astype(np.float64)
    sp = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]     # 2x2 Bayer cell sum
    return sp, tmid

def fit_disc(sp):
    H, W = sp.shape
    sky = np.percentile(sp, 2); top = np.percentile(sp, 99.5); lvl = sky + a.level * (top - sky)
    mk = sp > lvl; pts = []
    for x in range(2, W - 2):
        i = np.where(mk[:, x])[0]
        if len(i):
            if i[0] > 2: y = i[0]; f = (lvl - sp[y - 1, x]) / max(sp[y, x] - sp[y - 1, x], 1e-9); pts.append((x, y - 1 + f))
            if i[-1] < H - 3: y = i[-1]; f = (sp[y, x] - lvl) / max(sp[y, x] - sp[y + 1, x], 1e-9); pts.append((x, y + f))
    for y in range(2, H - 2):
        i = np.where(mk[y, :])[0]
        if len(i):
            if i[0] > 2: x = i[0]; f = (lvl - sp[y, x - 1]) / max(sp[y, x] - sp[y, x - 1], 1e-9); pts.append((x - 1 + f, y))
            if i[-1] < W - 3: x = i[-1]; f = (sp[y, x] - lvl) / max(sp[y, x] - sp[y, x + 1], 1e-9); pts.append((x + f, y))
    P = np.array(pts, float); keep = np.ones(len(P), bool)
    for it in range(5):
        Q = P[keep]; A = np.c_[2 * Q[:, 0], 2 * Q[:, 1], np.ones(len(Q))]
        cx, cy, c = np.linalg.lstsq(A, (Q ** 2).sum(1), rcond=None)[0]; r = math.sqrt(c + cx * cx + cy * cy)
        res = np.hypot(P[:, 0] - cx, P[:, 1] - cy) - r
        mad = 1.4826 * np.median(np.abs(res[keep])) + 0.05
        keep = np.abs(res) < 3 * mad
    return dict(cx=cx, cy=cy, r=r, n=int(keep.sum()), n_all=len(P), mad=float(mad), W=W, H=H)

s = Session(a.host, KEY, with_mount=False)
out = dict(host=a.host, daz=a.daz, dalt=a.dalt, cams={})
try:
    for spec in a.cams.split(","):
        parts = spec.split(":"); name = parts[0]; exp = float(parts[1]); step = float(parts[2])
        bdx = float(parts[3]) if len(parts) > 3 else 0.0; bdy = float(parts[4]) if len(parts) > 4 else 0.0
        say("=== %s  exp %.4fs  step %.3f deg" % (name, exp, step))
        open_cam(s, name)
        s.c("stop_solve"); s.c("stop_exposure"); time.sleep(1.0)
        s.c("set_page", ["preview"]); time.sleep(0.8); s.c("set_camera_bin", [a.bin]); s.set_exp(exp, a.gain)
        if a.snap:
            check_side("snap")
            if bdx or bdy:
                r0, d0 = base_radec(); goto(r0 + bdx / math.cos(math.radians(d0)) / 15.0, d0 + bdy)
            sp, tm = grab(s, exp); f = fit_disc(sp); reg = info()
            import cv2
            lo, hi = np.percentile(sp, 1), np.percentile(sp, 99.9)
            fn = a.out.replace(".json", "_%s.png" % name.split()[-1].replace("MC", ""))
            cv2.imwrite(fn, (np.clip((sp - lo) / max(hi - lo, 1), 0, 1) * 255).astype(np.uint8))
            say("  SNAP %s: Moon centre (%.1f,%.1f) r %.1f of %dx%d [%d/%d pts, mad %.2f] reg RA %.5f Dec %+.4f pier %s -> %s" % (
                name, f["cx"], f["cy"], f["r"], f["W"], f["H"], f["n"], f["n_all"], f["mad"], reg["RA"], reg["Dec"], reg["pier_side"], fn))
            continue
        ra0, dec0 = base_radec()
        cd = math.cos(math.radians(dec0))
        ra0, dec0 = ra0 + bdx / cd / 15.0, dec0 + bdy
        moves = [("A1", 0, 0), ("Dec+", 0, step), ("RA+", step, 0), ("diag", -step, -step), ("A2", 0, 0)]
        recs = []
        for tag, dx, dy in moves:
            ra, dec = ra0 + dx / cd / 15.0, dec0 + dy
            goto(ra, dec)
            sp, tm = grab(s, exp)
            reg = info()
            mra, mdec, diam = moon_eph(tm)
            u = (((mra - reg["RA"] + 12) % 24 - 12) * 15.0 * math.cos(math.radians(mdec)), mdec - reg["Dec"])
            f = fit_disc(sp)
            rec = dict(tag=tag, t=tm, reg_ra=reg["RA"], reg_dec=reg["Dec"], moon_ra=mra, moon_dec=mdec, diam=diam, u=u, **f)
            recs.append(rec)
            say("  %-5s reg RA %.5f Dec %+.4f | Moon centre (%7.1f,%7.1f) r %6.1f  [%d/%d pts, mad %.2f]" % (
                tag, reg["RA"], reg["Dec"], f["cx"], f["cy"], f["r"], f["n"], f["n_all"], f["mad"]))
        # m_i = a + K u_i + b tau_i  (linear in a, K, b)
        t0 = recs[0]["t"]
        rows, rhs = [], []
        for r in recs:
            tau = r["t"] - t0; ux, uy = r["u"]
            rows.append([1, 0, ux, uy, 0, 0, tau, 0]); rhs.append(r["cx"])
            rows.append([0, 1, 0, 0, ux, uy, 0, tau]); rhs.append(r["cy"])
        sol, *_ = np.linalg.lstsq(np.array(rows, float), np.array(rhs, float), rcond=None)
        resid = np.array(rows) @ sol - np.array(rhs)
        av = sol[0:2]; K = np.array([[sol[2], sol[3]], [sol[4], sol[5]]]); bv = sol[6:8]
        W, H = recs[0]["W"], recs[0]["H"]; c = np.array([W / 2, H / 2])
        Ki = np.linalg.inv(K)
        o = Ki @ (c - av)                         # Moon-minus-register at which the Moon sits on the frame centre
        wdrift = -Ki @ bv                        # deg/s
        scale_as = 3600.0 / math.sqrt(abs(np.linalg.det(K)))     # arcsec per (2x2 cell of the binned frame)
        parity = "normal" if np.linalg.det(K) > 0 else "mirrored"
        say("  K (px/deg) = %s ; scale %.3f\"/cell = %.3f\"/native px ; det %s ; fit rms %.2f px" % (
            np.round(K, 1).tolist(), scale_as, scale_as / (2 * a.bin), parity, float(np.sqrt(np.mean(resid ** 2)))))
        say("  drift %.2f'/min E, %.2f'/min N ; Moon radius fit %.1f cells = %.1f\" -> %.3f\"/native px" % (
            wdrift[0] * 60 * 60, wdrift[1] * 60 * 60, np.median([r["r"] for r in recs]),
            recs[0]["diam"] / 2, recs[0]["diam"] / 2 / np.median([r["r"] for r in recs]) / (2 * a.bin)))
        out["cams"][name] = dict(exp=exp, step=step, recs=recs, a=av.tolist(), K=K.tolist(), b=bv.tolist(), o=o.tolist(),
                                 drift_deg_s=wdrift.tolist(), W=W, H=H, t0=t0, scale_arcsec_cell=scale_as,
                                 native_per_cell=2 * a.bin, ra0=ra0, dec0=dec0, resid_px=resid.tolist())
        prev = json.load(open(a.out)) if os.path.exists(a.out) else {"cams": {}}
        prev["cams"].update(out["cams"]); json.dump(prev, open(a.out, "w"), indent=1)
    if not a.snap:                                     # back to the first camera's base pointing
        ra0, dec0 = base_radec(); goto(ra0, dec0)
finally:
    s.close()
say("wrote %s" % a.out)
