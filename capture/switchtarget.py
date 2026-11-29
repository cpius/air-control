#!/usr/bin/env python3
"""Unattended target switch for the C8 (585 Air main camera), written 2026-11-22 for M1 -> M97 at 02:30.

At --at HH:MM local: stop the running nightwatch (by PID) and the autorun, temperature-correct the EAF,
goto the new target (register = target JNow minus the C8's measured offset from the register, guarded:
never across the register meridian, abort if the pier side changes), centre it in the C8 by ASTAP-solving
C8 frames (fallback: brightest extended blob, sane only for a compact bright target like a PN), then
start a fresh autorun sequence and a new nightwatch. Heartbeat every 30 s while waiting.

    python3 -u capture/switchtarget.py --at 02:30 --name M97_LU --ra 11.24792 --dec 55.01917 \
        --c8-e -19.9 --c8-n -19.2 --exp 60 --gain 252 --repeat 300
"""
import argparse, datetime as dt, json, math, os, re, signal, subprocess, sys, time
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__)); AC = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(AC, "lib"))
import logging
from air_rpc import Air
from session import Session
import daypipes
from daypipes import Pipes, move_to

ap = argparse.ArgumentParser()
ap.add_argument("--host", default="192.168.1.40")
ap.add_argument("--at", required=True, help="HH:MM local (tomorrow if already past)")
ap.add_argument("--name", required=True); ap.add_argument("--ra", type=float, required=True, help="J2000 h"); ap.add_argument("--dec", type=float, required=True)
ap.add_argument("--c8-e", type=float, required=True, help="arcmin: where the C8 points relative to the register, east +")
ap.add_argument("--c8-n", type=float, required=True)
ap.add_argument("--side", default="west"); ap.add_argument("--ha-margin", type=float, default=0.3)
ap.add_argument("--exp", type=int, default=60); ap.add_argument("--gain", type=int, default=252); ap.add_argument("--repeat", type=int, default=300)
ap.add_argument("--solve-exp", type=float, default=60)
ap.add_argument("--eaf-ref", type=int, default=24485); ap.add_argument("--eaf-ref-temp", type=float, default=4.5)
ap.add_argument("--steps-per-c", type=float, default=43.0, help="focus walks DOWN this many steps per degC of cooling")
ap.add_argument("--kill-pattern", default="nightwatch.py.*M1_LU")
ap.add_argument("--share", default=os.path.expanduser("~/mnt/air")); ap.add_argument("--night", default="20261122")
ap.add_argument("--dry-run", action="store_true", help="skip the wait, print the planned goto, move nothing")
ap.add_argument("--outdir", default=os.path.join(AC, "frames", "2026-11-22-config", "switch"))
a = ap.parse_args()
logging.getLogger("image").setLevel(logging.WARNING)
os.makedirs(a.outdir, exist_ok=True)
KEY = os.path.join(AC, "embedded_key.pem")
def say(*x): print(time.strftime("%H:%M:%S"), *x, flush=True)

# ---------------------------------------------------------------- wait
now = dt.datetime.now(); hh, mm = map(int, a.at.split(":"))
when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
if when <= now: when += dt.timedelta(days=1)
say("switch to %s at %s (in %.0f min)" % (a.name, when.strftime("%H:%M"), (when - now).total_seconds() / 60))
while dt.datetime.now() < when and not a.dry_run:
    left = (when - dt.datetime.now()).total_seconds()
    if int(left) % 300 < 30: say("  waiting: %.0f min to the switch" % (left / 60))
    time.sleep(min(30, max(1, left)))

# ---------------------------------------------------------------- helpers
def jd(t): return t / 86400.0 + 2440587.5
def precess(ra_h, dec, t):
    T = (jd(t) - 2451545.0) / 36525.0; s = math.pi / 180 / 3600
    zeta = (2306.2181 * T + 0.30188 * T * T) * s; z = (2306.2181 * T + 1.09468 * T * T) * s; th = (2004.3109 * T - 0.42665 * T * T) * s
    r, d = math.radians(ra_h * 15), math.radians(dec); v = np.array([math.cos(d) * math.cos(r), math.cos(d) * math.sin(r), math.sin(d)])
    Rz = lambda x: np.array([[math.cos(x), math.sin(x), 0], [-math.sin(x), math.cos(x), 0], [0, 0, 1]])
    Ry = lambda x: np.array([[math.cos(x), 0, -math.sin(x)], [0, 1, 0], [math.sin(x), 0, math.cos(x)]])
    v = Rz(-z) @ Ry(th) @ Rz(-zeta) @ v
    return math.degrees(math.atan2(v[1], v[0])) % 360 / 15, math.degrees(math.asin(v[2]))
m = Air(a.host, 4400, timeout=15)
def mc(n, p=None):
    global m
    for k in range(4):
        try: return m.call(n, p or [], timeout=15)
        except Exception: time.sleep(1); m = Air(a.host, 4400, timeout=15)
    raise RuntimeError("4400 unreachable")
info = lambda: mc("scope_get_info")["result"]
def goto(ra, dec):
    i = info()
    if i["pier_side"] != a.side: raise SystemExit("ABORT: pier_side %r != %r" % (i["pier_side"], a.side))
    ha = ((i["sidereal_time"] - ra + 12) % 24) - 12
    if (a.side == "west" and ha > -a.ha_margin) or (a.side == "east" and ha < a.ha_margin):
        raise SystemExit("ABORT: target register HA %+.2f h too close to / across the meridian" % ha)
    m.drain_events(); mc("scope_goto", [ra % 24, dec]); t1 = time.time(); last = 0
    while time.time() - t1 < 180:
        time.sleep(1); st = info()
        if time.time() - last > 5: say("    slewing RA %.4f Dec %+.3f alt %.1f az %.1f pier %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"])); last = time.time()
        if any(e.get("Event") == "ScopeGoto" and e.get("state") in ("complete", "fail") for e in m.drain_events()): break
        if abs(((st["RA"] - ra + 12) % 24) - 12) * 15 < 0.02 and abs(st["Dec"] - dec) < 0.02 and time.time() - t1 > 3: break
    mc("scope_set_track_mode", ["Sidereal"]); mc("scope_set_track_state", [True]); time.sleep(2)
    st = info()
    if st["pier_side"] != a.side: raise SystemExit("ABORT: pier side changed to %r during the goto" % st["pier_side"])
    return st
def c4700(meth, p=None):
    c = Air(a.host, 4700, timeout=15, key=KEY)
    try: return c.call(meth, p if p is not None else [], timeout=15)
    finally: c.close()

if a.dry_run:
    ra_n, dec_n = precess(a.ra, a.dec, time.time()); cd = math.cos(math.radians(dec_n))
    rra, rdec = ra_n - a.c8_e / 60 / cd / 15, dec_n - a.c8_n / 60; i = info()
    say("DRY RUN: JNow RA %.4f Dec %+.3f -> register RA %.4f Dec %+.3f ; register HA now %+.2f h (pier %s) ; EAF temp %s" % (
        ra_n, dec_n, rra, rdec, ((i["sidereal_time"] - rra + 12) % 24) - 12, i["pier_side"], (c4700("get_focuser_info").get("result") or {}).get("temperature")))
    sys.exit(0)
# ---------------------------------------------------------------- 1. stop M1
for pid in subprocess.run(["pgrep", "-f", a.kill_pattern], capture_output=True, text=True).stdout.split():
    if int(pid) != os.getpid():
        say("stopping nightwatch PID", pid); os.kill(int(pid), signal.SIGTERM)
say("stop_exposure ->", c4700("stop_exposure").get("code")); time.sleep(3)

# ---------------------------------------------------------------- 2. focus for temperature
daypipes.HOST = a.host; daypipes.LO, daypipes.HI = 8000, 40000
fi = c4700("get_focuser_info").get("result") or {}
temp = fi.get("temperature")
if isinstance(temp, (int, float)):
    target_eaf = int(round(a.eaf_ref + a.steps_per_c * (temp - a.eaf_ref_temp)))
    target_eaf = max(a.eaf_ref - 400, min(a.eaf_ref + 400, target_eaf))
    p = Pipes(a.host)
    try: say("EAF %s at %.1f C -> %d (ref %d at %.1f C, %.0f steps/C)" % (fi.get("position"), temp, move_to(p, target_eaf), a.eaf_ref, a.eaf_ref_temp, a.steps_per_c))
    finally: p.close()

# ---------------------------------------------------------------- 3. goto
ra_n, dec_n = precess(a.ra, a.dec, time.time())
cd = math.cos(math.radians(dec_n))
rra, rdec = ra_n - a.c8_e / 60 / cd / 15, dec_n - a.c8_n / 60
say("goto %s: JNow RA %.4f Dec %+.3f -> register RA %.4f Dec %+.3f" % (a.name, ra_n, dec_n, rra, rdec))
st = goto(rra, rdec); say("arrived RA %.4f Dec %+.3f alt %.1f az %.1f pier %s" % (st["RA"], st["Dec"], st["Alt"], st["Az"], st["pier_side"]))

# ---------------------------------------------------------------- 4. centre with C8 frames
s = Session(a.host, KEY, with_mount=False)
centred = False
try:
    s.c("stop_exposure"); time.sleep(1); s.c("set_page", ["preview"]); time.sleep(0.8); s.c("set_camera_bin", [2]); s.set_exp(a.solve_exp, a.gain)
    for it in range(4):
        s.air.drain_events(); s.c("stop_solve"); s.c("start_exposure", ["light"]); t = time.time()
        while time.time() - t < a.solve_exp + 40:
            if any(e.get("Event") == "Exposure" and e.get("state") in ("complete", "downloading") for e in s.air.drain_events()): break
            s.c("get_camera_state"); time.sleep(0.5)
        time.sleep(0.5); hdr, files = s.img.get_image("get_current_img", 0); s.c("stop_solve")
        raw = next(iter(files.values())); w, h = hdr["width"], hdr["height"]
        img = np.frombuffer(raw, dtype=np.uint16).reshape(h, w).astype(np.float32)
        sp = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]
        npy = os.path.join(a.outdir, "%s_%d.npy" % (a.name, it)); np.save(npy, sp)
        out = subprocess.run([sys.executable, "-u", os.path.join(AC, "pointing", "astapsolve.py"), "--npy", npy, "--ra", "%.4f" % a.ra,
                              "--dec", "%.3f" % a.dec, "--radius", "3", "--fov", "%.4f" % (sp.shape[0] * 1.7656 / 3600), "--s1", "1.5", "--s2", "6",
                              "--nsig", "4", "--target-ra", "%.5f" % a.ra, "--target-dec", "%.4f" % a.dec], capture_output=True, text=True, timeout=200).stdout
        mm = re.search(r"TARGET is ([-+0-9.]+)' east ([-+0-9.]+)' north .*dRA ([-+0-9.]+)h, dDec ([-+0-9.]+) deg", out)
        if not mm:
            say("  iter %d: no plate solve (%s) -- trying the brightest extended blob" % (it, (re.findall(r"\d+ stars detected", out) or ["?"])[0]))
            say("  no plate solve and no verified fallback -- leaving the pointing as is (check the frame: %s)" % npy); break
        e, n, dra, ddec = map(float, mm.groups())
        say("  iter %d: %s is %+.1f' E %+.1f' N of the C8 centre" % (it, a.name, e, n))
        if math.hypot(e, n) < 1.0: centred = True; say("CENTRED"); break
        i = info(); st = goto((i["RA"] + dra) % 24, i["Dec"] + ddec); say("  corrected by %+.1f' E %+.1f' N" % (e, n))
finally:
    s.close()

# ---------------------------------------------------------------- 5. capture + supervisor
for meth, prm in (("stop_exposure", []), ("reset_sequence_progress", []), ("set_control_value", ["Gain", a.gain]), ("set_page", ["autosave"]),
                  ("set_sequence", [{"id": 1, "type": "light", "exp": a.exp, "gain": a.gain, "bin": 1, "repeat": a.repeat, "filter": 0,
                                     "suffix": "", "enable": True, "autoexp": False, "capture_index": 1}]),
                  ("set_sequence_setting", [{"group_name": a.name, "mount_end_action": "none", "delay_first": 0, "delay_between_frame": 0,
                                             "delay_between_sequence": 0, "group_by_slot": True, "focuser_go_home": False, "caa_go_home": False,
                                             "shutdown_pi": False}]),
                  ("start_exposure", ["light"])):
    r = c4700(meth, prm); say("%s -> %s" % (meth, json.dumps(r.get("result", r.get("error")))[:100])); time.sleep(0.6)
log = os.path.expanduser("~/ASICAP/telemetry/2026-11-22/nightwatch-%s.log" % a.name.lower())
cmd = [sys.executable, "-u", os.path.join(HERE, "nightwatch.py"), "--host", a.host, "--target", a.name, "--ra", "%.6f" % a.ra, "--dec", "%.4f" % a.dec,
       "--share", a.share, "--night", a.night, "--exp", str(a.exp), "--gain", str(a.gain), "--repeat", str(a.repeat), "--no-flip", "--no-guide",
       "--soft-delta", "99", "--refocus-dc", "99", "--refocus-min", "9999", "--stall-min", "6", "--scale", "0.441"]
subprocess.Popen(cmd, stdout=open(log, "a"), stderr=subprocess.STDOUT, cwd=AC, start_new_session=True)
say("nightwatch started for %s -> %s ; centred=%s. DONE." % (a.name, log, centred))
