#!/usr/bin/env python3
"""Unguided deep-sky run on the FMA180 + 585: many short full-resolution subs, saved as raw uint16 .npy,
with a plate-solve re-centre (pointing/solvegoto.py) every --recentre-min so polar-misalignment drift never
walks the target out of the frame. Stops at --until (HH:MM) -- set it before the target reaches the meridian
(a goto past transit flips the pier; on the east balcony that swung the rig into the ledge, 2026-11-21).

    ASIAIR_HOST=192.168.1.40 python3 -u capture/fmarun.py --ra 0.71231 --dec 41.2692 --exp 6 --gain 100 \
        --until 20:30 --outdir ~/ASICAP/FMA180/m31-2026-11-21

Heartbeat every frame; a stretched preview PNG every --png-every frames (the dashboard shows them).
The main camera must be the 585 (ZWO ASI585MC Air). Never touches the focuser.
"""
import argparse, datetime as dt, json, os, shutil, subprocess, sys, time
import numpy as np, cv2
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import daypipes
from daypipes import Pipes, superpix
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--ra", type=float, required=True, help="J2000 hours"); ap.add_argument("--dec", type=float, required=True)
ap.add_argument("--target-px", default="480,270", help="FMA superpixel to keep the target on")
ap.add_argument("--exp", type=float, default=6.0); ap.add_argument("--gain", type=int, default=100)
ap.add_argument("--until", required=True, help="HH:MM local time to stop")
ap.add_argument("--recentre-min", type=float, default=10.0)
ap.add_argument("--solve-exp", type=float, default=1.5, help="re-centre solve exposure, s (10 through a 3 nm filter)")
ap.add_argument("--solve-gain", type=int, default=0, help="re-centre solve gain (252 through a 3 nm filter)")
ap.add_argument("--joyslew", action="store_true", help="re-centre with joystick moves (solvegoto --joyslew): never a goto, never a flip")
ap.add_argument("--no-recentre", action="store_true", help="never goto (e.g. while the Air is guiding: a goto breaks the lock)")
ap.add_argument("--min-free-gb", type=float, default=6.0, help="stop if the disk gets this full")
ap.add_argument("--png-every", type=int, default=10)
ap.add_argument("--outdir", required=True)
a = ap.parse_args()
daypipes.HOST = a.host
out = os.path.expanduser(a.outdir); os.makedirs(out, exist_ok=True)
T0 = time.time()
def log(s): print("%s +%6.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
hh, mm = [int(v) for v in a.until.split(":")]
t_end = dt.datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
if t_end < dt.datetime.now() - dt.timedelta(hours=12): t_end += dt.timedelta(days=1)    # --until 01:00 at 23:40 = tomorrow
t_end = t_end.timestamp()
HERE = os.path.dirname(os.path.abspath(__file__))
SOLVEGOTO = os.path.join(HERE, "..", "pointing", "solvegoto.py")
meta = open(os.path.join(out, "subs.jsonl"), "a")

def volts():
    try:
        m = Air(a.host, 4400, timeout=10); v = m.call("scope_get_info", [], timeout=8)["result"].get("input_voltage"); m.close()
        return v / 1000.0 if v else None
    except Exception:
        return None

def recentre():
    r = subprocess.run([sys.executable, "-u", SOLVEGOTO, "--host", a.host, "--ra", "%.5f" % a.ra, "--dec", "%.4f" % a.dec,
                        "--target-px", a.target_px, "--exp", str(a.solve_exp), "--gain", str(a.solve_gain), "--tol", "3", "--iters", "3"]
                       + (["--joyslew"] if a.joyslew else []),
                       capture_output=True, text=True, timeout=400)
    lines = [l for l in r.stdout.splitlines() if "iter" in l or "ON TARGET" in l or "STOP" in l or "FAILED" in l or "NOT" in l]
    for l in lines: log("  recentre: " + l.split("  ", 1)[-1].strip())
    return r.returncode

import glob as _glob                       # continue numbering in an existing folder instead of overwriting sub_0001...
n = max([int(os.path.basename(f)[4:8]) for f in _glob.glob(os.path.join(out, "sub_*.npy"))] or [0]); last_recentre = 0
if n: print("continuing after sub %d already in %s" % (n, out), flush=True)
if a.no_recentre:
    p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 1)
try:
    while time.time() < t_end:
        if not a.no_recentre and time.time() - last_recentre > a.recentre_min * 60:
            try: p.close()                    # solvegoto needs the camera sockets
            except NameError: pass
            rc = recentre(); last_recentre = time.time()
            if rc == 4: log("STOP: re-centring would cross the meridian"); break
            if rc not in (0, 2): log("re-centre failed (rc %d) -- carrying on, will retry next cycle" % rc); last_recentre = time.time() - a.recentre_min * 60 + 120
            p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 1)
        free = shutil.disk_usage(out).free / 1e9
        if free < a.min_free_gb:
            log("STOP: only %.1f GB free" % free); break
        img, w, h, info = p.grab(timeout=a.exp + 90)
        n += 1
        raw = np.clip(img, 0, 65535).astype(np.uint16)
        fn = os.path.join(out, "sub_%04d.npy" % n); np.save(fn, raw)
        med, p999 = float(np.median(raw)), float(np.percentile(raw, 99.9))
        rec = dict(n=n, t=time.time(), file=fn, exp=a.exp, gain=a.gain, median=med, p999=p999, fresh=info.get("fresh"))
        if n % 10 == 1:
            rec["volts"] = volts()
        meta.write(json.dumps(rec) + "\n"); meta.flush()
        log("#%-4d %dx%d  median %6.0f  p99.9 %6.0f  free %.1f GB%s" % (n, w, h, med, p999, free,
            "  %.2f V" % rec["volts"] if rec.get("volts") else ""))
        if (n - 1) % a.png_every == 0:              # (n % 1 == 1 never fired with --png-every 1)
            sp = superpix(raw).astype(np.float32); lo, hi = np.percentile(sp, 1), np.percentile(sp, 99.8)
            cv2.imwrite(os.path.join(out, "preview_%04d.png" % n), cv2.resize((np.clip((sp - lo) / (hi - lo), 0, 1) ** 0.5 * 255).astype(np.uint8), (960, 540)))
        if n % 30 == 0:
            p.close(); p = Pipes(a.host); p.setup("preview", a.exp, a.gain, 1)      # fresh sockets every ~30 subs
finally:
    try: p.close()
    except Exception: pass
    log("RUN DONE: %d subs (%.1f min of exposure) in %s" % (n, n * a.exp / 60, out))
