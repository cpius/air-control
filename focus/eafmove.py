#!/usr/bin/env python3
"""Move the EAF by hand-sized steps for VISUAL focusing ("in 300", "out 2000").

    ASIAIR_HOST=192.168.1.40 python3 -u focus/eafmove.py --by 2000
    ASIAIR_HOST=192.168.1.40 python3 -u focus/eafmove.py --to 60000
    ASIAIR_HOST=192.168.1.40 python3 -u focus/eafmove.py              # just print the position

Talks to 4700 only (no camera/image socket), so it can run beside a mooncentre.py hold.
Every move arrives going DOWN (lib/eaf.py backlash plan). Refuses targets outside
--limits (default 5000..99000; the EAF's own cap is 100000, see native-c8-focus memory).
"""
import argparse, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from air_rpc import Air
import eaf

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
g = ap.add_mutually_exclusive_group()
g.add_argument("--to", type=int, help="absolute EAF position")
g.add_argument("--by", type=int, help="relative move, steps (+ = higher number)")
ap.add_argument("--limits", default="5000,99000")
ap.add_argument("--no-backlash", action="store_true", help="single leg, no arrive-from-above overshoot")
a = ap.parse_args()
T0 = time.time()
def log(s): print("%s +%5.1fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)

KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")
c = Air(a.host, 4700, key=KEY, timeout=15)
def pos():
    r = c.call("get_focuser_position", [], timeout=10)
    if r.get("code") not in (0, None) or "result" not in r:
        raise SystemExit("EAF not available: %s (open it: open_focuser [0])" % r)
    return int(r["result"])
here = pos()
log("EAF at %d" % here)
if a.to is None and a.by is None:
    sys.exit(0)
tgt = a.to if a.to is not None else here + a.by
lo, hi = [int(v) for v in a.limits.split(",")]
if not lo <= tgt <= hi:
    raise SystemExit("target %d outside %d..%d" % (tgt, lo, hi))
legs = [tgt] if a.no_backlash else eaf.legs(here, tgt, hi=hi)
for leg in legs:
    log("move %d -> %d (%+d)" % (here, leg, leg - here))
    c.call("move_focuser", [int(leg)], timeout=10)
    t1 = time.time(); last = t1
    while time.time() - t1 < 240:
        time.sleep(0.3)
        st = c.call("get_focuser_state", [], timeout=10).get("result")
        if isinstance(st, dict) and st.get("state") == "idle":
            break
        if time.time() - last > 3:
            last = time.time(); log("  ... at %d" % pos())
    here = pos()
log("EAF now %d" % here)
c.close()
