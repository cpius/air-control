#!/usr/bin/env python3
"""Put the Moon in the main camera's field when the mount's frame is offset from the sky
(tripod not on the pole): goto the Moon's alt/az PLUS a register offset (--daz/--dalt,
measured on a landmark), track at the lunar rate, and take one short frame. Reports where
the Moon (or, when it is outside the field, the moonlight gradient) is.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/moonfind.py --daz 18 --dalt 1.0 --exp 0.002 --gain 0 \
        --camera "ZWO ASI585MC Air" --out ~/ASICAP/FMA180/moonfind.png

--step-az/--step-alt add extra register offsets (search moves) on top of --daz/--dalt.

--body saturn (venus, jupiter, mars, mercury) does the same for a planet: lib/planetephem.py
position, Sidereal tracking, and a background-subtracted point-source detector on the frame.
--daz/--dalt measured on the Moon carry over (an alt/az offset is a tripod rotation):

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/moonfind.py --body saturn --daz 18 --dalt 1.0 \
        --exp 0.05 --gain 100 --out ~/ASICAP/FMA180/saturnfind.png
"""
import argparse, datetime as dt, json, math, os, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix
from air_rpc import Air
import planetephem as pe

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--body", default="moon", help="moon, a planet (%s) or radec:RA_h,Dec_deg (J2000 star/DSO)" % ", ".join(b for b in pe.BODIES if b not in ("sun", "moon")))
ap.add_argument("--min-elong", type=float, default=15.0, help="refuse a target closer than this to the Sun, deg")
ap.add_argument("--daz", type=float, default=0.0); ap.add_argument("--dalt", type=float, default=0.0)
ap.add_argument("--step-az", type=float, default=0.0); ap.add_argument("--step-alt", type=float, default=0.0)
ap.add_argument("--exp", type=float, default=0.002); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--camera", default=None, help="open this camera by name as main first (e.g. 'ZWO ASI585MC Air')")
ap.add_argument("--no-goto", action="store_true", help="just take the frame where the mount is")
ap.add_argument("--out", required=True)
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")

if a.camera:
    c = Air(a.host, 4700, key=KEY, timeout=20)
    st = c.call("get_camera_state", [], timeout=10).get("result", {})
    if st.get("name") != a.camera or st.get("state") == "close":
        c.call("stop_exposure", [], timeout=10); time.sleep(0.5)
        for k in range(4):
            c.call("get_connected_cameras", [], timeout=15)
            r = c.call("open_camera", [a.camera], timeout=40)
            if r.get("code") == 0: break
            c.call("close_camera", [], timeout=15); time.sleep(1.5)
        time.sleep(1.5)
        st = c.call("get_camera_state", [], timeout=10).get("result", {})
    log("main camera: %s" % st)
    c.close()

m = Air(a.host, 4400, timeout=15)
if not a.no_goto:
    t = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=20)
    mo = pe.body(a.body, t)
    if mo["elong"] < a.min_elong:
        raise SystemExit("%s is %.1f deg from the Sun (< --min-elong %.0f): not slewing" % (a.body, mo["elong"], a.min_elong))
    alt, az = mo["alt"] + a.dalt + a.step_alt, mo["az"] + a.daz + a.step_az
    i = m.call("scope_get_info", [], timeout=10)["result"]
    lat = math.radians(i["Lat"]); h = math.radians(alt); A = math.radians(az)
    sd = math.sin(lat) * math.sin(h) + math.cos(lat) * math.cos(h) * math.cos(A); dec = math.asin(sd)
    ch = (math.sin(h) - math.sin(lat) * sd) / (math.cos(lat) * math.cos(dec))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, ch)))) / 15.0
    if math.sin(A) > 0: ha = -ha
    ra = (i["sidereal_time"] + 20.0 / 3600 - ha) % 24
    log("%s true alt %.2f az %.2f (%.0f deg from the Sun) -> register alt %.2f az %.2f -> RA %.4f h Dec %+.3f" % (
        a.body, mo["alt"], mo["az"], mo["elong"], alt, az, ra, math.degrees(dec)))
    m.drain_events()
    r = m.call("scope_goto", [ra, math.degrees(dec)], timeout=15)
    log("scope_goto -> %s %s" % (r.get("code"), r.get("error", "")))
    t1 = time.time()
    while time.time() - t1 < 90:
        time.sleep(1)
        st = m.call("scope_get_info", [], timeout=10)["result"]          # also keeps 4400 from idling out
        evs = m.drain_events()
        if any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in evs):
            break
m.close(); m = Air(a.host, 4400, timeout=15)
TRACK = "Lunar" if a.body == "moon" else "Sidereal"
log("track mode %s -> %s ; tracking on -> %s" % (TRACK,
    m.call("scope_set_track_mode", [TRACK], timeout=10).get("code"),
    m.call("scope_set_track_state", [True], timeout=10).get("code")))
s = m.call("scope_get_info", [], timeout=10)["result"]
log("mount: alt %.2f az %.2f RA %.4f Dec %+.3f pier %s tracking %s" % (s["Alt"], s["Az"], s["RA"], s["Dec"], s["pier_side"], s["is_enable_track"]))

p = Pipes(a.host); p.setup("preview", a.exp, a.gain, a.bin)
img, w, h, info = p.grab(); p.close()
sp = superpix(img).astype(np.float32)
H, W = sp.shape
sm = cv2.GaussianBlur(sp, (0, 0), 4)
y, x = np.unravel_index(sm.argmax(), sm.shape)
sat = sp > 0.9 * 65535 if sp.max() > 60000 else sp > (np.median(sp) + 0.5 * (sp.max() - np.median(sp)))
area = int(sat.sum())
q = sp.reshape(4, H // 4, 4, W // 4).mean(axis=(1, 3)) if H % 4 == 0 and W % 4 == 0 else None
log("frame %dx%d  median %.0f  max %.0f  brightest at (%d,%d) of (%d,%d)  bright area %d superpx" % (w, h, np.median(sp), sp.max(), x, y, W, H, area))
if q is not None:
    log("4x4 block means:\n" + "\n".join("    " + " ".join("%7.0f" % v for v in row) for row in q))
if a.body != "moon":
    hp =cv2.GaussianBlur(sp, (0, 0), 1.5) - cv2.GaussianBlur(sp, (0, 0), 25)    # point sources over the sky gradient
    hp[:8, :] = hp[-8:, :] = 0; hp[:, :8] = hp[:, -8:] = 0                     # edge ringing
    mad = float(np.median(np.abs(hp - np.median(hp)))) * 1.4826 + 1e-6
    yy, xx = np.unravel_index(hp.argmax(), hp.shape); snr = hp[yy, xx] / mad
    log("POINT SOURCE: strongest at (%d,%d) of (%d,%d) superpx, %.0f sigma over the sky%s" % (
        xx, yy, W, H, snr, "  <- likely the planet" if snr > 15 else "  (weak: hot pixel / star / nothing?)"))
lo, hi = np.percentile(sp, 0.5), np.percentile(sp, 99.99)
cv2.imwrite(a.out, (np.clip((sp - lo) / max(hi - lo, 1), 0, 1) ** 0.5 * 255).astype(np.uint8))
log("wrote %s" % a.out)
# exit 0 = target in the field, 3 = not seen (lets a shell loop stop a search on the first hit)
if a.body == "moon":
    found = area > 2000 and sp.max() - np.median(sp) > 1000      # a 31' disc is ~60k superpx at 180 mm bin 2
else:
    found = snr > 15
log("RESULT: %s %s" % (a.body, "IN FIELD" if found else "NOT SEEN"))
sys.exit(0 if found else 3)
