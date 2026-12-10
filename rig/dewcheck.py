#!/usr/bin/env python3
"""Dew check for the start of every session (Mads, 2026-12-08: "consider dew right after starting up").

Runs one dewctl tick as a dry run (changes nothing), reads the margin and the duty it wants, and checks
whether a live dewctl is already running. If heat is wanted and nothing is heating, says so loudly and
prints the command to start it. Called at the end of rig/rigstatus.py and rig/restore_mount.py.

    python3 -u rig/dewcheck.py --host 192.168.1.41
"""
import argparse, os, re, subprocess, sys

DEWCTL = os.path.expanduser("~/ASICAP/tools/dewctl.py")


def live_dewctl():
    """PIDs of running dewctl.py processes that are not dry runs."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    return [ln.split(None, 1)[0] for ln in out.splitlines()
            if "dewctl.py" in ln and "--dry-run" not in ln and "dewcheck" not in ln and "grep" not in ln]


def check(host, timeout=90):
    print("\ndew check (one dry-run dewctl tick, changes nothing):", flush=True)
    margin = want = None
    try:
        p = subprocess.Popen([sys.executable, "-u", DEWCTL, "--air", host, "--dry-run", "--once"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for ln in p.stdout:                                   # stream it: the Shelly sweep can take a few s
            print("   " + ln.rstrip(), flush=True)
            m = re.search(r"margin\s+([+-]?[\d.]+)\s*K\s*->\s*want\s+(\d+)%", ln)
            if m:
                margin, want = float(m.group(1)), int(m.group(2))
        p.wait(timeout=timeout)
    except Exception as e:
        print(f"   dewctl dry run failed: {e!r}", flush=True)
    pids = live_dewctl()
    running = f"dewctl RUNNING (pid {', '.join(pids)})" if pids else "dewctl NOT running"
    start = f"python3 -u ~/ASICAP/tools/dewctl.py --air {host} 2>&1 | tee -a ~/ASICAP/telemetry/$(date +%F)/dewctl.log"
    if want is None:
        print(f"   >>> DEW: could not read the margin ({running}). Check by hand; if in doubt start it:\n       {start}", flush=True)
    elif want > 0 and not pids:
        print(f"   >>> DEW: margin {margin:+.1f} K -> heat WANTED ({want} %) and {running}. Start it now:\n       {start}", flush=True)
    else:
        print(f"   dew: margin {margin:+.1f} K, want {want} %, {running}", flush=True)
    return margin, want, bool(pids)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST", "192.168.1.35"), help="Air IP")
    check(ap.parse_args().host)
