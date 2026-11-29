#!/usr/bin/env python3
"""Run a night of FMA targets back to back, unattended: for each step, joystick-slew to the target (never a goto,
so never a pier flip), then capture/fmarun.py until the step's end time (plate-solve re-centring with joystick
moves), with capture/previewwatch.py pushing every sub to the dashboard.

Safety, because nobody is watching:
  * no gotos, no parking, no meridian flips -- pointing/joyslew.py only;
  * a watchdog polls the mount every 30 s; if tracking switches itself off (a mount limit), the step is ENDED and
    the plan moves on -- it never re-enables tracking near a limit;
  * a step whose target is below --min-alt or outside the open azimuth arc when it starts is skipped;
  * at the end: stop exposing and switch tracking OFF (the rig is left where it points).

    ASIAIR_HOST=192.168.1.40 python3 -u capture/nightplan.py --plan nightplan.json --wait-for-fmarun

nightplan.json: [{"name": "M42", "ra": 5.59, "dec": -5.15, "until": "02:57", "exp": 15, "gain": 252,
                  "outdir": "~/ASICAP/FMA180/m42-ha-2026-11-22", "preview_channel": "R"}, ...]
"""
import argparse, datetime as dt, json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import planetephem as P
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"), required="ASIAIR_HOST" not in os.environ)
ap.add_argument("--plan", required=True)
ap.add_argument("--wait-for-fmarun", action="store_true", help="first wait for an already running fmarun to finish")
ap.add_argument("--min-alt", type=float, default=22.0); ap.add_argument("--max-az", type=float, default=215.0)
ap.add_argument("--min-az", type=float, default=20.0)
ap.add_argument("--lat", type=float, default=55.69); ap.add_argument("--lon", type=float, default=12.56)
a = ap.parse_args()
T0 = time.time()
def log(s): print("%s +%6.0fs  %s" % (time.strftime("%H:%M:%S"), time.time() - T0, s), flush=True)
plan = json.load(open(os.path.expanduser(a.plan)))

def until_ts(hhmm):
    hh, mm = [int(v) for v in hhmm.split(":")]
    t = dt.datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t < dt.datetime.now() - dt.timedelta(hours=12): t += dt.timedelta(days=1)
    return t.timestamp()

def mount_info():
    m = Air(a.host, 4400, timeout=15)
    try: return m.call("scope_get_info", [], timeout=10)["result"]
    finally: m.close()

def set_tracking(on):
    m = Air(a.host, 4400, timeout=15)
    try:
        if on: m.call("scope_set_track_mode", ["Sidereal"], timeout=10)
        m.call("scope_set_track_state", [bool(on)], timeout=10)
    finally: m.close()

if a.wait_for_fmarun:
    def fmarun_alive():                         # the PYTHON process only -- a shell wrapper whose command line merely
        ps = subprocess.run(["ps", "-axo", "comm=,args="], capture_output=True, text=True).stdout   # mentions fmarun.py
        return any("capture/fmarun.py" in l and l.split()[0].split("/")[-1].lower().startswith("python") for l in ps.splitlines())
    while fmarun_alive():                       # (zsh + a still-running previewwatch) held the plan 25 min, 2026-11-22
        log("waiting for the running fmarun to finish"); time.sleep(30)

for i, st in enumerate(plan):
    name = st["name"]; t_end = until_ts(st["until"])
    if time.time() > t_end - 120:
        log("[%s] skipped: its end time %s has passed" % (name, st["until"])); continue
    now = dt.datetime.now(dt.timezone.utc)
    b = P.body("radec:%f,%f" % (st["ra"], st["dec"]), now, a.lat, a.lon)
    if b["alt"] < a.min_alt or not (a.min_az <= b["az"] <= a.max_az):
        log("[%s] skipped: alt %.1f az %.1f is outside the open sky" % (name, b["alt"], b["az"])); continue
    log("[%s] slewing (joystick) to RA %.4f Dec %+.3f of date -- alt %.1f az %.1f, until %s" % (name, b["ra_h"], b["dec"], b["alt"], b["az"], st["until"]))
    r = subprocess.run([sys.executable, "-u", os.path.join(HERE, "..", "pointing", "joyslew.py"), "--host", a.host, "--ra", "%.5f" % b["ra_h"],
                        "--dec", "%.4f" % b["dec"], "--tol", "3", "--min-alt", "15", "--max-seconds", "300"], capture_output=True, text=True, timeout=400)
    arrived = [l for l in r.stdout.splitlines() if "ARRIVED" in l or "abort" in l.lower()]
    log("[%s] %s" % (name, arrived[-1].split("  ", 1)[-1] if arrived else "joyslew rc %d" % r.returncode))
    if r.returncode != 0 or not any("ARRIVED" in l for l in arrived):
        log("[%s] slew did not arrive -- skipping to the next step" % name); continue
    set_tracking(True)
    out = os.path.expanduser(st["outdir"]); os.makedirs(out, exist_ok=True)
    pw = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "previewwatch.py"), "--dir", out, "--channel", st.get("preview_channel", "R"),
                           "--max-hours", "4"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fr = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "fmarun.py"), "--host", a.host, "--ra", "%.5f" % st["ra"], "--dec", "%.4f" % st["dec"],
                           "--target-px", st.get("target_px", "480,270"), "--exp", str(st["exp"]), "--gain", str(st["gain"]), "--until", st["until"],
                           "--recentre-min", "10", "--solve-exp", str(st.get("solve_exp", 10)), "--solve-gain", "252", "--joyslew", "--png-every", "1", "--outdir", out],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    log("[%s] capturing %s s subs at gain %s into %s" % (name, st["exp"], st["gain"], out))
    os.set_blocking(fr.stdout.fileno(), False); last_chk = 0; n_subs = 0; buf = ""
    while fr.poll() is None:
        try: chunk = fr.stdout.read() or ""
        except Exception: chunk = ""
        buf += chunk
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            if " #" in line and "3840x2160" in line:
                n_subs += 1
                if n_subs == 1 or n_subs % 10 == 0: log("[%s] %s" % (name, line.strip()))
            elif any(k in line for k in ("recentre:", "re-centre failed", "STOP", "RUN DONE", "Traceback", "Error")):
                log("[%s] %s" % (name, line.strip()))
        if time.time() - last_chk > 30:
            last_chk = time.time()
            try:
                s = mount_info()
                if not s.get("is_enable_track", True):
                    log("[%s] WATCHDOG: mount tracking is OFF (limit?) -- ending this step, not re-enabling here" % name)
                    fr.terminate(); break
            except Exception as e:
                log("[%s] watchdog could not read the mount: %s" % (name, e))
        time.sleep(1)
    try: fr.wait(timeout=60)
    except Exception: fr.kill()
    pw.terminate()
    log("[%s] done: %d subs" % (name, n_subs))

log("PLAN DONE -- stopping exposures, tracking OFF (no parking slew while unattended)")
try:
    c = Air(a.host, 4700, timeout=15, key=os.path.join(HERE, "..", "embedded_key.pem")); c.call("stop_exposure", [], timeout=10); c.close()
except Exception as e: log("stop_exposure failed: %s" % e)
try: set_tracking(False)
except Exception as e: log("tracking off failed: %s" % e)
log("NIGHT DONE")
