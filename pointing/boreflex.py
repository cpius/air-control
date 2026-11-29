#!/usr/bin/env python3
"""Do the C8 and the FMA stay locked together? At each pose (register HA, Dec; pier side held), plate-solve the FMA
(main camera A) and the C8 (main camera B, switched by name), and log the C8-minus-FMA boresight offset and each
camera's sky angle. An offset or angle that moves with tube attitude = flexure, mirror shift or a loose mount/train.
The first pose is repeated at the end: a change there with no attitude change = hysteresis / something slipped.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/boreflex.py --poses=-4.2:30,-2.6:30,-1.0:30,-2.0:5,-3.0:60,-1.0:60,-2.0:80 \
        --side west --outdir frames/2026-11-28/boreflex

Keep the EAF fixed (a refocus moves the C8 mirror). Never syncs the mount; refuses gotos near/over the meridian.
"""
import argparse, json, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air
from session import Session

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--poses", required=True, help="comma list of HA:Dec (register hours : degrees)")
ap.add_argument("--side", required=True, choices=["west", "east"])
ap.add_argument("--ha-margin", type=float, default=0.4)
ap.add_argument("--min-alt", type=float, default=25.0)
ap.add_argument("--fma-camera", default="ZWO ASI664MC"); ap.add_argument("--fma-exp", type=float, default=6); ap.add_argument("--fma-gain", type=int, default=250)
ap.add_argument("--fma-scale", type=float, default=13.35, help="arcsec per 2x2 cell of the bin-2 frame")
ap.add_argument("--c8-camera", default="ZWO ASI585MC Air"); ap.add_argument("--c8-exp", type=float, default=5); ap.add_argument("--c8-gain", type=int, default=250)
ap.add_argument("--c8-scale", type=float, default=1.878, help="arcsec per 2x2 cell of the bin-2 frame (11-28 train: 1.878)")
ap.add_argument("--no-repeat", action="store_true", help="do not revisit the first pose at the end")
ap.add_argument("--lat", type=float, default=55.689444)
ap.add_argument("--outdir", required=True)
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.outdir, exist_ok=True)
KEY = os.path.join(HERE, "..", "embedded_key.pem")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)
try:
    from recorder import rec
    from daypipes import save_png
except Exception:
    rec = None

poses = [tuple(float(v) for v in p.split(":")) for p in a.poses.split(",")]
if not a.no_repeat: poses.append(poses[0])

def altaz(ha_h, dec):
    h, d, p = math.radians(ha_h * 15), math.radians(dec), math.radians(a.lat)
    alt = math.asin(math.sin(d) * math.sin(p) + math.cos(d) * math.cos(p) * math.cos(h))
    az = math.atan2(-math.cos(d) * math.sin(h), math.sin(d) * math.cos(p) - math.cos(d) * math.sin(p) * math.cos(h))
    return math.degrees(alt), math.degrees(az) % 360
for ha, dec in poses:
    al, az = altaz(ha, dec)
    say("plan: HA %+.2f Dec %+.0f -> alt %.1f az %.1f" % (ha, dec, al, az))
    if al < a.min_alt: raise SystemExit("ABORT: pose below --min-alt")
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin): raise SystemExit("ABORT: pose too near the meridian")

m = Air(a.host, 4400, timeout=15)
def mcall(n, p=None):
    global m
    for k in range(3):
        try: return m.call(n, p or [], timeout=15)
        except Exception: time.sleep(0.5); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
info = lambda: mcall("scope_get_info")["result"]

def goto(ha, dec):
    i = info()
    if i["pier_side"] != a.side: raise SystemExit("ABORT: pier_side %r, expected %r" % (i["pier_side"], a.side))
    ra = (i["sidereal_time"] - ha + 10 / 3600) % 24
    m.drain_events(); mcall("scope_goto", [ra, dec]); t1 = time.time(); last = 0
    while time.time() - t1 < 180:
        time.sleep(1.0); st = info()
        done = any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events())
        near = abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02
        if time.time() - last > 4: say("    slewing: RA %.4f Dec %+.3f alt %.1f az %.1f pier %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"])); last = time.time()
        if done or (near and time.time() - t1 > 2): break
    mcall("scope_set_track_mode", ["Sidereal"]); mcall("scope_set_track_state", [True]); time.sleep(2.0)
    st = info()
    if st["pier_side"] != a.side: raise SystemExit("ABORT: ended on pier %r" % st["pier_side"])
    return st

s = Session(a.host, KEY, with_mount=False)
cur = [None]
def use(cam, exp, gain):
    st = s.c("get_camera_state")
    if not (isinstance(st, dict) and st.get("name") == cam and st.get("state") != "close"):
        s.c("stop_exposure"); s.c("close_camera"); time.sleep(1.0); s.c("get_connected_cameras")
        for k in range(5):
            r = s.c("open_camera", [cam]); time.sleep(1.5)
            st = s.c("get_camera_state")
            if isinstance(st, dict) and st.get("name") == cam and st.get("state") != "close": break
            say("    open_camera(%s) -> %s, state %s -- retry" % (cam, r, st)); s.c("get_connected_cameras")
        else:
            raise SystemExit("ABORT: could not open %s" % cam)
        say("    main camera now %s" % cam)
    s.c("stop_solve"); s.c("stop_exposure"); time.sleep(0.6); s.c("set_page", ["preview"]); time.sleep(0.6)
    s.c("set_camera_bin", [2]); s.set_exp(exp, gain); cur[0] = cam

def frame(exp):
    for attempt in range(3):
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time(); ready = False
        while time.time() - t < exp + 30:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): ready = True; break
            s.c("get_camera_state"); time.sleep(0.3)
        if ready: break
        say("    no Exposure complete -- retry"); s.c("stop_exposure"); time.sleep(1)
    time.sleep(0.3); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
    raw = next(iter(files.values())); w, hh = hdr["width"], hdr["height"]
    img = np.frombuffer(raw, dtype=np.uint16).reshape(hh, w).astype(np.float32)
    return img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2], t + exp / 2

def solve(sp, scale, ra_h, dec, tag, radius):
    npy = os.path.join(a.outdir, tag + ".npy"); np.save(npy, sp)
    if rec is not None:
        try: rec.artifact("preview", save_png(sp, npy[:-4] + ".png"), tag=tag)
        except Exception: pass
    out = subprocess.run([sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", npy, "--ra", "%.4f" % ra_h, "--dec", "%.3f" % dec,
                          "--fov", "%.4f" % (sp.shape[0] * scale / 3600), "--radius", str(radius)], capture_output=True, text=True, timeout=300).stdout
    mm = re.search(r"RA ([0-9.]+) deg .* Dec ([-+0-9.]+) ; scale ([0-9.]+)\"/px ; sky-east on the sensor \(([-+0-9.]+),([-+0-9.]+)\)", out)
    if not mm: return None
    ra, de, sc, ex, ey = (float(g) for g in mm.groups())
    return dict(ra=ra, dec=de, scale=sc, east_angle=math.degrees(math.atan2(ey, ex)))

rows = []
try:
    for k, (ha, dec) in enumerate(poses):
        say("pose %d/%d: register HA %+.2f h Dec %+.1f" % (k + 1, len(poses), ha, dec))
        st = goto(ha, dec)
        say("  arrived alt %.1f az %.1f pier %s" % (st["Alt"], st["Az"], st["pier_side"]))
        r = dict(pose=k, ha=ha, dec=dec, alt=st["Alt"], az=st["Az"], reg_ra=st["RA"], reg_dec=st["Dec"])
        # FMA first, then C8, then FMA again only if the C8 is the main camera now (keep both frames close in time)
        order = [("fma", a.fma_camera, a.fma_exp, a.fma_gain, a.fma_scale, 15), ("c8", a.c8_camera, a.c8_exp, a.c8_gain, a.c8_scale, 3)]
        if cur[0] == a.c8_camera: order.reverse()
        hint = (st["RA"], st["Dec"])
        for name, cam, exp, gain, scale, rad in order:
            use(cam, exp, gain)
            sp, tmid = frame(exp)
            sol = solve(sp, scale, hint[0], hint[1], "p%d_%s" % (k, name), rad)
            r[name] = sol; r[name + "_t"] = tmid
            if sol: hint = (sol["ra"] / 15, sol["dec"])
            say("  %-3s %s" % (name, "RA %.4fh Dec %+.4f  scale %.4f  east %+.2f deg" % (sol["ra"] / 15, sol["dec"], sol["scale"], sol["east_angle"]) if sol else "NO SOLVE"))
        if r.get("fma") and r.get("c8"):
            f, c = r["fma"], r["c8"]
            dt = r["c8_t"] - r["fma_t"]              # both frames track the sky; correct the FMA centre to the C8's time (none: tracking holds RA)
            de = ((c["ra"] - f["ra"] + 180) % 360 - 180) * math.cos(math.radians(f["dec"])) * 60; dn = (c["dec"] - f["dec"]) * 60
            r["off_e"], r["off_n"] = de, dn
            r["rot"] = (c["east_angle"] - f["east_angle"] + 180) % 360 - 180
            say("  OFFSET C8 - FMA: %+7.2f' E  %+7.2f' N  (|%.2f'|)   C8-vs-FMA angle %+.2f deg   [frames %.0fs apart]" % (de, dn, math.hypot(de, dn), r["rot"], dt))
        rows.append(r); json.dump(rows, open(os.path.join(a.outdir, "boreflex.json"), "w"), indent=1)
finally:
    good = [r for r in rows if "off_e" in r]
    if good:
        e0, n0, r0 = good[0]["off_e"], good[0]["off_n"], good[0]["rot"]
        say("SUMMARY (relative to pose 1; offsets in sky arcmin, E/N in the FMA's frame):")
        for r in good:
            say("  pose %d HA %+.1f Dec %+3.0f alt %4.1f az %5.1f : C8-FMA %+6.2f' E %+6.2f' N  -> change %+5.2f' E %+5.2f' N ; angle change %+.2f deg" % (
                r["pose"] + 1, r["ha"], r["dec"], r["alt"], r["az"], r["off_e"], r["off_n"], r["off_e"] - e0, r["off_n"] - n0, r["rot"] - r0))
    s.close()
