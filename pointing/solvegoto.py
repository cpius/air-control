#!/usr/bin/env python3
"""Put a J2000 target on a chosen FMA pixel (e.g. the C8's boresight pixel) by plate solving:
grab an FMA frame -> ASTAP solve (pointing/astapsolve.py) -> sky position of --target-px from the
solved WCS -> move the mount by (target - that position) in RA/Dec -> repeat until within --tol.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/solvegoto.py --ra 0.71231 --dec 41.2692 --target-px 620,236

The main camera must be the FMA's (585). Needs no Jacobian and works however far the target is from
the frame (the solve says where the FMA points). Register RA/Dec differences are used as sky differences,
fine for the ~degree corrections this makes. Refuses a goto that would cross the meridian.
"""
import argparse, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--ra", type=float, required=True, help="target J2000 RA, hours")
ap.add_argument("--dec", type=float, required=True, help="target J2000 Dec, deg")
ap.add_argument("--target-px", default="480,270", help="FMA superpixel the target should land on")
ap.add_argument("--exp", type=float, default=1.5); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--tol", type=float, default=2.0, help="arcmin")
ap.add_argument("--iters", type=int, default=4)
ap.add_argument("--npy", default=os.path.expanduser("~/ASICAP/FMA180/solvegoto_latest.npy"))
ap.add_argument("--joyslew", action="store_true", help="correct with pointing/joyslew.py (scope_move) instead of scope_goto -- safe past transit, never flips")
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
HERE = os.path.dirname(os.path.abspath(__file__))
WCS = os.path.expanduser("~/ASICAP/astap/work/" + os.path.basename(a.npy)[:-4] + "_synth.wcs")
tx, ty = [float(v) for v in a.target_px.split(",")]
R = math.radians

def read_wcs(path):
    h = {}
    for card in open(path, errors="replace").read().splitlines():
        if "=" in card[:10]:
            k, v = card[:8].strip(), card[10:].split("/")[0].strip().strip("'")
            try: h[k] = float(v)
            except ValueError: pass
    return h

def pix2sky(h, x, y, H):
    xf, yf = x + 1 - h["CRPIX1"], (H - y) - h["CRPIX2"]
    xi = R(h["CD1_1"] * xf + h["CD1_2"] * yf); eta = R(h["CD2_1"] * xf + h["CD2_2"] * yf)
    a0, d0 = R(h["CRVAL1"]), R(h["CRVAL2"]); den = math.cos(d0) - eta * math.sin(d0)
    return math.degrees(a0 + math.atan2(xi, den)) % 360, math.degrees(math.atan2(math.sin(d0) + eta * math.cos(d0), math.hypot(xi, den)))

def mount():
    return Air(a.host, 4400, timeout=15)

TRIES = [("0.7", "3", "4", "40"), ("0.7", "3", "3", "60"), ("0.7", "3", "5", "40"), ("1.0", "4", "3", "80")]
ra_s, dec_s = a.ra, a.dec
p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 2)
try:
    for it in range(a.iters + 1):
        img, w, h, info = p.grab(); sp = superpix(img).astype(np.float32); np.save(a.npy, sp)
        for s1, s2, nsig, mx in TRIES:        # bright galaxy cores + hot pixels fool nsig 3 (M31); fuller stars need s1 1/s2 4 (Ha, 11-21)
            out = subprocess.run([sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", a.npy, "--ra", "%.4f" % ra_s,
                                  "--dec", "%.3f" % dec_s, "--radius", "20", "--fov", "%.4f" % (sp.shape[0] * 13.29 / 3600),
                                  "--s1", s1, "--s2", s2, "--nsig", nsig, "--max", mx, "--edge", "10"],
                                 capture_output=True, text=True, timeout=150).stdout
            if "SOLVED" in out: break
        if "SOLVED" not in out and not getattr(sys.modules[__name__], "_retried_%d" % it, False):
            setattr(sys.modules[__name__], "_retried_%d" % it, True)       # the first frame after a goto can be smeared
            log("iter %d: no solve -- retrying once with a fresh frame" % it)
            time.sleep(1.0); img, w, h, info = p.grab(); sp = superpix(img).astype(np.float32); np.save(a.npy, sp)
            for s1, s2, nsig, mx in TRIES:
                out = subprocess.run([sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", a.npy, "--ra", "%.4f" % ra_s,
                                      "--dec", "%.3f" % dec_s, "--radius", "20", "--fov", "%.4f" % (sp.shape[0] * 13.29 / 3600),
                                      "--s1", s1, "--s2", s2, "--nsig", nsig, "--max", mx, "--edge", "10"],
                                     capture_output=True, text=True, timeout=150).stdout
                if "SOLVED" in out: break
        if "SOLVED" not in out:
            log("iter %d: no solve -- stopping (sparse field, cloud or mid-move?)" % it); sys.exit(3)
        hw = read_wcs(WCS)
        pra, pdec = pix2sky(hw, tx, ty, sp.shape[0])                      # where the chosen pixel points (J2000)
        dra = ((a.ra * 15 - pra + 180) % 360) - 180; ddec = a.dec - pdec   # deg
        err = math.hypot(dra * math.cos(R(a.dec)), ddec) * 60
        log("iter %d: pixel (%.0f,%.0f) points at RA %.4f h Dec %+.3f -> target %.1f' away (%.1f' E, %.1f' N)" % (
            it, tx, ty, pra / 15, pdec, err, dra * math.cos(R(a.dec)) * 60, ddec * 60))
        ra_s, dec_s = hw["CRVAL1"] / 15, hw["CRVAL2"]
        if err < a.tol:
            log("ON TARGET: within %.1f' of the pixel" % err); break
        if it == a.iters:
            log("NOT CONVERGED after %d moves (%.1f' left)" % (a.iters, err)); sys.exit(2)
        m = mount(); s = m.call("scope_get_info", [], timeout=10)["result"]
        nra, ndec = (s["RA"] + dra / 15) % 24, s["Dec"] + ddec
        ha_now = ((s["sidereal_time"] - s["RA"] + 12) % 24) - 12; ha_new = ((s["sidereal_time"] - nra + 12) % 24) - 12
        if a.joyslew:                          # timed scope_move chunks: never a goto, so never a pier flip
            m.close()
            r = subprocess.run([sys.executable, "-u", os.path.join(HERE, "joyslew.py"), "--host", a.host, "--ra", "%.5f" % nra,
                                "--dec", "%.4f" % ndec, "--tol", "%.2f" % max(0.5, a.tol / 2), "--min-alt", "15",
                                "--fine-below", "2", "--max-seconds", "180"], capture_output=True, text=True, timeout=240)
            last = [l for l in r.stdout.splitlines() if "ARRIVED" in l or "abort" in l.lower()]
            m = mount(); m.call("scope_set_track_mode", ["Sidereal"], timeout=10); m.call("scope_set_track_state", [True], timeout=10); m.close()
            if r.returncode != 0 or not any("ARRIVED" in l for l in last):
                log("joyslew did not arrive (rc %d): %s -- stopping" % (r.returncode, last[-1] if last else r.stdout[-300:])); sys.exit(5)
            log("  joyslewed by %+.1f' RA (sky), %+.1f' Dec" % (dra * math.cos(R(s["Dec"])) * 60, ddec * 60))
            time.sleep(1.0); continue
        if (s["pier_side"] == "west" and ha_new > -0.15) or (s["pier_side"] == "east" and ha_new < 0.15):
            m.close(); log("STOP: the move would cross the meridian (HA %+.2f -> %+.2f h, pier %s)" % (ha_now, ha_new, s["pier_side"])); sys.exit(4)
        m.drain_events(); m.call("scope_goto", [nra, ndec], timeout=15); t = time.time(); ev = []
        while time.time() - t < 90:
            time.sleep(1); m.call("scope_get_info", [], timeout=10)
            ev = [e for e in m.drain_events() if e.get("Event") == "ScopeGoto"]
            if any(e.get("state") in ("complete", "fail") for e in ev): break
        m.call("scope_set_track_mode", ["Sidereal"], timeout=10); m.call("scope_set_track_state", [True], timeout=10); m.close()
        if any(e.get("state") == "fail" for e in ev):
            log("ScopeGoto FAILED %s -- stopping" % [(e.get("code"), e.get("error")) for e in ev]); sys.exit(5)
        log("  moved mount by %+.1f' RA (sky), %+.1f' Dec" % (dra * math.cos(R(s["Dec"])) * 60, ddec * 60))
        time.sleep(1.0)
finally:
    p.close()
