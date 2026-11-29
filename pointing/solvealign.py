#!/usr/bin/env python3
"""Finder alignment by plate solving: with a target centred in the MAIN scope (mount untouched), solve
an FMA frame every cycle and print where the target -- i.e. the main scope's axis -- lies relative to
the FMA centre, in arcmin east/north on the sky. Works when the target is far outside the FMA frame,
where pointing/fmalign.py goes blind (2026-11-21: 3 deg of misalignment after a ledge knock).

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/solvealign.py --target-ra 0.5566 --target-dec 0.748

--target-ra/--target-dec are J2000 (ASTAP solves in ICRS). Never moves the mount or a focuser.
"""
import argparse, math, os, re, subprocess, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--target-ra", type=float, required=True, help="J2000 hours")
ap.add_argument("--target-dec", type=float, required=True, help="J2000 deg")
ap.add_argument("--exp", type=float, default=1.0); ap.add_argument("--gain", type=int, default=0)
ap.add_argument("--minutes", type=float, default=20.0)
ap.add_argument("--npy", default=os.path.expanduser("~/ASICAP/FMA180/solvealign_latest.npy"))
a = ap.parse_args()
daypipes.HOST = a.host
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
HERE = os.path.dirname(os.path.abspath(__file__))
prev = None; ra0, dec0 = a.target_ra, a.target_dec
p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 2)
try:
    while time.time() - T0 < a.minutes * 60:
        img, w, h, info = p.grab()
        np.save(a.npy, superpix(img).astype(np.float32))
        out = subprocess.run([sys.executable, "-u", os.path.join(HERE, "astapsolve.py"), "--npy", a.npy,
                              "--ra", "%.4f" % ra0, "--dec", "%.3f" % dec0, "--radius", "15", "--fov", "1.995",
                              "--s1", "0.7", "--s2", "3", "--nsig", "3", "--max", "60", "--edge", "10",
                              "--target-ra", "%.5f" % a.target_ra, "--target-dec", "%.4f" % a.target_dec],
                             capture_output=True, text=True, timeout=120).stdout
        m = re.search(r"TARGET is ([-+\d.]+)' east ([-+\d.]+)' north", out)
        c = re.search(r"SOLVED centre ICRS RA ([\d.]+) deg \(([\d.]+)h\) Dec ([-+\d.]+)", out)
        if not m:
            log("no solve (%s)" % ("few stars" if "stars detected" in out else "error")); continue
        e, n = float(m.group(1)), float(m.group(2)); d = math.hypot(e, n)
        ra0, dec0 = float(c.group(2)), float(c.group(3))          # search near the last solution next time
        trend = "" if prev is None else ("  CLOSER" if d < prev - 3 else ("  farther" if d > prev + 3 else "  ="))
        prev = d
        log("main-scope axis is %5.0f' %s, %5.0f' %s of the FMA centre -> %5.0f' total%s%s" % (
            abs(e), "EAST" if e > 0 else "WEST", abs(n), "NORTH" if n > 0 else "SOUTH", d, trend,
            "   <<< ALIGNED (in the FMA's central 10')" if d < 10 else ""))
finally:
    p.close(); log("stopped")
