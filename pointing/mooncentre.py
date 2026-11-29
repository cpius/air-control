#!/usr/bin/env python3
"""Centre the Moon in the MAIN camera with mount RA/Dec gotos (lunar tracking), using a
measured RA/Dec -> pixel Jacobian (two calibration gotos of --cal deg), then optionally
goto a fixed RA/Dec OFFSET from that centred position (e.g. to put a co-mounted scope on it).

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/mooncentre.py --exp 0.002 --gain 0 --bin 2
    ... --then-offset-dec -0.883 --then-offset-cross -0.643     # C8 boresight correction (deg on sky)

Prints the mount RA/Dec that centres the Moon. Pier side must not change between the moves.

Once centred it also prints the REGISTER alt/az offset (register minus ephemeris), which is
the --daz/--dalt that moonfind.py needs to land the next target (e.g. --body saturn).
--body <planet> centres a planet instead: Sidereal tracking and a point-source detector.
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
ap.add_argument("--min-snr", type=float, default=15.0, help="planet mode: point-source detection threshold, sigma")
ap.add_argument("--disc", action="store_true", help="planet/star mode: centre a bright DISC (e.g. a defocused donut) by its lit centroid instead of a point source")
ap.add_argument("--exp", type=float, default=0.002); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--bin", type=int, default=2)
ap.add_argument("--cal", type=float, default=0.25, help="calibration move, deg on sky")
ap.add_argument("--tol", type=float, default=15.0, help="centring tolerance, superpixels")
ap.add_argument("--then-offset-dec", type=float, default=None, help="after centring, move by this much Dec (deg)")
ap.add_argument("--then-offset-cross", type=float, default=None, help="... and this much along RA on sky (deg, + = east/RA up)")
ap.add_argument("--state", default=os.path.expanduser("~/ASICAP/telemetry/mooncentre.json"))
ap.add_argument("--target-px", default=None,
                help="X,Y superpixel to put the target on instead of the frame centre -- the C8's boresight pixel "
                     "in the FMA frame (11-20 Jacobian: ~714,469 of 960x540), so the FMA keeps seeing it")
ap.add_argument("--measure-only", action="store_true",
                help="one frame, print the target's superpixel, no moves (to record the boresight pixel once "
                     "the object is centred in the C8 eyepiece)")
ap.add_argument("--hold-minutes", type=float, default=0.0, help="after centring, keep it on the pixel this long")
ap.add_argument("--moon-radius-px", type=float, default=0.0,
                help="Moon radius in superpixels (FMA180 bin 2: ~72); when set, a disc cut by the frame edge is "
                     "located from its uncut limb instead of its (biased) centroid")
ap.add_argument("--hold-every", type=float, default=20.0, help="seconds between hold checks")
ap.add_argument("--meridian-margin-h", type=float, default=0.15,
                help="stop holding when the target is this close to the meridian: past transit a goto flips the pier")
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)

def mount():
    return Air(a.host, 4400, timeout=15)

def info():
    m = mount(); r = m.call("scope_get_info", [], timeout=10)["result"]; m.close(); return r

def goto(ra, dec):
    m = mount(); m.drain_events()
    r = m.call("scope_goto", [ra % 24, dec], timeout=15)
    if r.get("code") != 0: raise RuntimeError("goto -> %s" % r)
    t = time.time()
    while time.time() - t < 60:
        time.sleep(0.8)
        m.call("scope_get_info", [], timeout=10)
        evs = [e for e in m.drain_events() if e.get("Event") == "ScopeGoto"]
        bad = [e for e in evs if e.get("state") == "fail"]
        if bad:
            m.close()
            # 300 'internal error' with an empty route = wedged mount (memory goto-internal-error-300): power-cycle.
            raise RuntimeError("ScopeGoto FAILED code %s %s route %s -- mount not where asked; stopping" % (
                bad[0].get("code"), bad[0].get("error"), bad[0].get("route")))
        if any(e.get("state") == "complete" for e in evs): break
    m.call("scope_set_track_mode", [TRACK], timeout=10); m.call("scope_set_track_state", [True], timeout=10)
    s = m.call("scope_get_info", [], timeout=10)["result"]; m.close()
    time.sleep(0.8)
    return s

TRACK = "Lunar" if a.body == "moon" else "Sidereal"
p = Pipes(a.host); p.setup("preview", a.exp, a.gain, a.bin)

def point_xy(raw):
    """Planet mode: strongest point source over the sky gradient, centroided in a 7x7 box."""
    sp = superpix(raw).astype(np.float32)
    hp = cv2.GaussianBlur(sp, (0, 0), 1.5) - cv2.GaussianBlur(sp, (0, 0), 25)
    hp[:8, :] = hp[-8:, :] = 0; hp[:, :8] = hp[:, -8:] = 0
    mad = float(np.median(np.abs(hp - np.median(hp)))) * 1.4826 + 1e-6
    y, x = np.unravel_index(hp.argmax(), hp.shape); snr = hp[y, x] / mad
    if snr < a.min_snr:
        log("   no point source above %.0f sigma (best %.1f at %d,%d)" % (a.min_snr, snr, x, y)); return None, sp.shape
    box = np.clip(hp[y - 3:y + 4, x - 3:x + 4], 0, None); yy, xx = np.mgrid[-3:4, -3:4]
    return np.array([x + (box * xx).sum() / box.sum(), y + (box * yy).sum() / box.sum()]), sp.shape

def moon_xy():
    img, w, h, info_ = p.grab()
    if a.body != "moon" and not a.disc:
        return point_xy(img)
    sp = cv2.GaussianBlur(superpix(img).astype(np.float32), (0, 0), 3)
    bg = np.median(sp); thr = bg + 0.5 * (sp.max() - bg)
    mask = sp > thr
    if mask.sum() < 50: return None, sp.shape
    ys, xs = np.nonzero(mask)
    c = np.array([xs.mean(), ys.mean()])
    # A disc cut by the frame edge has its centroid pulled inward. With the radius known, take that
    # axis from the opposite (uncut) limb instead -- needed when the target pixel (the C8's boresight)
    # sits within one radius of the edge (2026-11-21: (746,504) of 960x540, radius 72).
    H, W = mask.shape; R = a.moon_radius_px
    if R:
        if mask[-2:, :].any() and not mask[:2, :].any(): c[1] = ys.min() + R
        elif mask[:2, :].any() and not mask[-2:, :].any(): c[1] = ys.max() - R
        if mask[:, -2:].any() and not mask[:, :2].any(): c[0] = xs.min() + R
        elif mask[:, :2].any() and not mask[:, -2:].any(): c[0] = xs.max() - R
    return c, sp.shape

try:
    s0 = info(); ra0, dec0 = s0["RA"], s0["Dec"]
    ha0 = ((s0["sidereal_time"] - ra0 + 12) % 24) - 12
    def wrong_side(ha, pier):
        # gotos keep the pier only while the target stays on its side of the meridian
        return abs(ha) < a.meridian_margin_h or (pier == "west" and ha > 0) or (pier == "east" and ha < 0)
    if wrong_side(ha0, s0["pier_side"]) and not a.measure_only:
        raise SystemExit("hour angle %+.2f h with pier %s: a goto now could flip the pier -- re-acquire with moonfind first, "
                         "or use pulses (planetary/planetcentre.py)" % (ha0, s0["pier_side"]))
    c0, shp = moon_xy()
    ctr = np.array([float(v) for v in a.target_px.split(",")]) if a.target_px else np.array([shp[1] / 2, shp[0] / 2])
    if a.measure_only:
        log("MEASURE: %s at superpx %s of (%d,%d); mount RA %.4f Dec %+.3f pier %s" % (
            a.body, None if c0 is None else "%.1f,%.1f" % tuple(c0), shp[1], shp[0], ra0, dec0, s0["pier_side"]))
        raise SystemExit(0 if c0 is not None else 3)
    log("start RA %.4f Dec %+.3f pier %s; Moon at %s, centre %s" % (ra0, dec0, s0["pier_side"], c0, ctr))
    if c0 is None: raise SystemExit("no Moon in the frame")
    if a.body == "moon" and not a.measure_only:
        Rm = a.moon_radius_px or 60.0
        if min(c0[0], shp[1] - c0[0], c0[1], shp[0] - c0[1]) < Rm:
            raise SystemExit("Moon at %s is within one radius of the frame edge -- calibrating on a cut disc gives a "
                             "bad Jacobian (2026-11-21). Centre it first (moonfind / mooncentre without --target-px)." % np.round(c0, 1))
    dra_h = a.cal / 15.0 / math.cos(math.radians(dec0))
    s = goto(ra0, dec0 + a.cal); c1, _ = moon_xy()
    s = goto(ra0 + dra_h, dec0); c2, _ = moon_xy()
    if c1 is None or c2 is None: raise SystemExit("Moon left the frame during calibration")
    Jm = np.column_stack([(c2 - c0) / a.cal, (c1 - c0) / a.cal])      # px per deg: [cross-RA, Dec]
    log("Jacobian superpx/deg: RA(on sky) %s  Dec %s  (pier %s)" % (np.round(Jm[:, 0], 1), np.round(Jm[:, 1], 1), s["pier_side"]))
    ra, dec, c = ra0 + dra_h, dec0, c2
    for it in range(4):
        d = np.linalg.solve(Jm, ctr - c)                                # deg: [cross, dec]
        ra = ra + d[0] / 15.0 / math.cos(math.radians(dec)); dec = dec + d[1]
        s = goto(ra, dec); c, _ = moon_xy()
        err = np.hypot(*(c - ctr)) if c is not None else 1e9
        log("iter %d: goto RA %.4f Dec %+.3f -> Moon at %s, %.1f superpx from centre" % (it, ra, dec, np.round(c, 1) if c is not None else None, err))
        if err < a.tol: break
    eph = pe.body(a.body, dt.datetime.now(dt.timezone.utc))
    daz = ((s["Az"] - eph["az"] + 180) % 360) - 180; dalt = s["Alt"] - eph["alt"]
    if err >= a.tol:
        raise SystemExit("NOT CONVERGED: %.1f superpx from the target after 4 gotos -- check the frames and the mount" % err)
    json.dump(dict(body=a.body, ra=ra, dec=dec, t=time.time(), J=Jm.tolist(), pier=s["pier_side"],
                   daz=daz, dalt=dalt), open(a.state, "w"))
    log("CENTRED: mount RA %.4f h Dec %+.4f (saved %s)" % (ra, dec, a.state))
    log("REGISTER OFFSET (register - ephemeris): --daz %.2f --dalt %.2f   [register alt %.2f az %.2f, %s alt %.2f az %.2f]" % (
        daz, dalt, s["Alt"], s["Az"], a.body, eph["alt"], eph["az"]))
    if a.then_offset_dec is not None or a.then_offset_cross is not None:
        odec = a.then_offset_dec or 0.0; ocr = a.then_offset_cross or 0.0
        ra2 = ra + ocr / 15.0 / math.cos(math.radians(dec)); dec2 = dec + odec
        s = goto(ra2, dec2)
        log("offset goto RA %.4f Dec %+.4f -> mount RA %.4f Dec %+.3f pier %s" % (ra2, dec2, s["RA"], s["Dec"], s["pier_side"]))
    if a.hold_minutes > 0:
        t_end = time.time() + 60 * a.hold_minutes; pier0 = s["pier_side"]
        log("HOLD on %s for %.0f min, check every %.0f s, tol %.0f superpx" % (np.round(ctr, 1), a.hold_minutes, a.hold_every, a.tol))
        while time.time() < t_end:
            time.sleep(a.hold_every)
            st = info()
            ha = ((st["sidereal_time"] - st["RA"] + 12) % 24) - 12          # hours, negative = east of the meridian
            if wrong_side(ha, st["pier_side"]):
                log("STOP HOLD: hour angle %+.2f h -- a goto this close to/past transit can flip the pier" % ha); break
            if st["pier_side"] != pier0:
                log("STOP HOLD: pier side changed %s -> %s, the Jacobian no longer applies" % (pier0, st["pier_side"])); break
            c, _ = moon_xy()
            if c is None:
                log("hold: %s not seen (cloud?) -- no correction, HA %+.2f h" % (a.body, ha)); continue
            err = float(np.hypot(*(c - ctr)))
            if err <= a.tol:
                log("hold: %.1f superpx off -- ok (HA %+.2f h, %.0f min left)" % (err, ha, (t_end - time.time()) / 60)); continue
            d = np.linalg.solve(Jm, ctr - c)
            ra = st["RA"] + d[0] / 15.0 / math.cos(math.radians(st["Dec"])); dec = st["Dec"] + d[1]
            goto(ra, dec)
            log("hold: %.1f superpx off -> corrected %.1f' cross %.1f' Dec (HA %+.2f h)" % (err, d[0] * 60, d[1] * 60, ha))
        log("hold done")
finally:
    p.close()
