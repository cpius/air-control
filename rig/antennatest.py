#!/usr/bin/env python3
"""Measure the Air's Wi-Fi link under one labelled condition, the same way every time.

Built 2026-11-25 to compare two replacement antennas (the original broke in a
drop on 11-22). One run = one condition: which antenna, where the rig is, and
anything else that matters (closet door open/shut, tube angle).

Per sample (every --interval s):
    sig_lev / freq   pi_station_state on 4700 -- the Air's own RX level of the AP
    rpc_ms           round trip of that 4700 call
    tcp_ms           TCP connect to 4700 (lowest-level latency; the Air ignores ping)
    alpaca_ms        HTTP GET /management/apiversions on 32323

Then, unless --throughput-mb 0, an SMB read of that many MB from the largest
file in the share's --folder, uncached (F_NOCACHE) and from a fresh random
offset, so the Air->Mac direction (the Air TRANSMITTING) is measured too.

    python3 -u rig/antennatest.py --host 192.168.1.40 --antenna short \
        --place "inside by router" --note "closet door open"

Appends one row per sample to <outdir>/samples.csv and one summary row to
<outdir>/summary.csv, so later runs line up against earlier ones.
"""
import argparse, csv, fcntl, json, os, random, socket, statistics, subprocess, sys, \
    tempfile, time, urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from air_rpc import Air

KEY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "embedded_key.pem")
T0 = time.time()


def say(msg):
    print(f"{time.strftime('%H:%M:%S')} {time.time() - T0:6.1f}s  {msg}", flush=True)


def tcp_ms(host, port, timeout):
    t = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return (time.time() - t) * 1000
    except OSError:
        return None


def alpaca_ms(host, timeout):
    t = time.time()
    try:
        with urllib.request.urlopen(f"http://{host}:32323/management/apiversions",
                                    timeout=timeout) as r:
            r.read()
        return (time.time() - t) * 1000
    except Exception:
        return None


def mounted(mp):
    out = subprocess.run(["mount"], capture_output=True, text=True).stdout
    return any(f" on {mp} (" in line for line in out.splitlines())


def ensure_mount(host, share, mp):
    mp = os.path.realpath(mp)
    if mounted(mp):
        return mp
    os.makedirs(mp, exist_ok=True)
    url = "//guest:@%s/%s" % (host, share.replace(" ", "%20"))
    r = subprocess.run(["mount_smbfs", "-o", "ro,soft", url, mp], capture_output=True, text=True)
    if r.returncode != 0 or not mounted(mp):
        raise OSError(f"mount_smbfs {url} failed: {r.stderr.strip() or r.returncode}")
    return mp


def throughput(host, share, folder, mp, mb, chunk_mb, heartbeat):
    """Read `mb` MB from a random offset of the biggest file; return (MB/s, file)."""
    mp = ensure_mount(host, share, mp)
    d = os.path.join(mp, folder)
    files = [(os.path.getsize(os.path.join(d, f)), f) for f in os.listdir(d)
             if os.path.isfile(os.path.join(d, f))]
    if not files:
        raise OSError(f"no files in {d}")
    size, name = max(files)
    want = min(int(mb * 1048576), size)
    off = random.randrange(0, max(1, size - want)) & ~0xFFFF
    chunk = int(chunk_mb * 1048576)
    got, t, last = 0, time.time(), time.time()
    fd = os.open(os.path.join(d, name), os.O_RDONLY)
    try:
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)  # macOS: don't let the page cache answer
        os.lseek(fd, off, os.SEEK_SET)
        while got < want:
            b = os.read(fd, min(chunk, want - got))
            if not b:
                break
            got += len(b)
            if time.time() - last >= heartbeat:
                el = time.time() - t
                say(f"  smb read {got / 1048576:6.1f}/{want / 1048576:.0f} MB  "
                    f"{got / 1048576 / el:5.2f} MB/s")
                last = time.time()
    finally:
        os.close(fd)
    el = time.time() - t
    return got / 1048576 / el if el > 0 else None, name


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def pct(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def f1(x):
    return "" if x is None else f"{x:.1f}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"),
                    required="ASIAIR_HOST" not in os.environ)
    ap.add_argument("--antenna", required=True, help="e.g. short, long, broken, none")
    ap.add_argument("--place", required=True, help="e.g. 'inside by router', 'east balcony'")
    ap.add_argument("--note", default="", help="anything else: door shut, tube at 60 deg ...")
    ap.add_argument("--samples", type=int, default=30)
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    ap.add_argument("--timeout", type=float, default=5.0, help="per probe")
    ap.add_argument("--throughput-mb", type=float, default=30.0, help="0 skips the SMB read")
    ap.add_argument("--chunk-mb", type=float, default=1.0)
    ap.add_argument("--share", default="EMMC Images")
    ap.add_argument("--folder", default="Video")
    ap.add_argument("--mountpoint", default=os.path.join(tempfile.gettempdir(), "asiair_emmc"))
    ap.add_argument("--heartbeat", type=float, default=5.0)
    ap.add_argument("--outdir", default=os.path.expanduser(
        "~/ASICAP/telemetry/%s/antenna" % time.strftime("%Y-%m-%d")))
    ap.add_argument("--key", default=KEY)
    a = ap.parse_args()

    os.makedirs(a.outdir, exist_ok=True)
    run = time.strftime("%Y-%m-%dT%H:%M:%S")
    say(f"run {run}: antenna={a.antenna!r} place={a.place!r} note={a.note!r} "
        f"{a.samples} samples x {a.interval}s")

    air = None
    rows = []
    for i in range(a.samples):
        t = time.time()
        sig = freq = rpc = None
        try:
            if air is None:
                air = Air(a.host, 4700, timeout=a.timeout, key=a.key)
            t1 = time.time()
            r = air.call("pi_station_state", [], timeout=a.timeout)
            rpc = (time.time() - t1) * 1000
            res = r.get("result", r) if isinstance(r, dict) else {}
            sig, freq = res.get("sig_lev"), res.get("freq")
        except Exception as e:
            say(f"  4700 call failed: {e}")
            try:
                air and air.close()
            except Exception:
                pass
            air = None
        tc = tcp_ms(a.host, 4700, a.timeout)
        al = alpaca_ms(a.host, a.timeout)
        row = dict(run=run, antenna=a.antenna, place=a.place, note=a.note, i=i,
                   t=time.strftime("%H:%M:%S"), sig_lev=sig, freq=freq,
                   rpc_ms=rpc, tcp_ms=tc, alpaca_ms=al)
        rows.append(row)
        say(f"  {i + 1:3d}/{a.samples}  sig {sig if sig is not None else '--':>4} dBm  "
            f"freq {freq or '--'}  rpc {f1(rpc):>6} ms  tcp {f1(tc):>6} ms  "
            f"alpaca {f1(al):>6} ms")
        time.sleep(max(0.0, a.interval - (time.time() - t)))
    if air is not None:
        air.close()

    mbps, fname = None, ""
    if a.throughput_mb > 0:
        say(f"SMB read {a.throughput_mb:.0f} MB from {a.share}/{a.folder} ...")
        try:
            mbps, fname = throughput(a.host, a.share, a.folder, a.mountpoint,
                                     a.throughput_mb, a.chunk_mb, a.heartbeat)
            say(f"  {mbps:.2f} MB/s from {fname}")
        except Exception as e:
            say(f"  SMB read failed: {e}")

    sigs = [r["sig_lev"] for r in rows]
    fails = sum(1 for r in rows if r["rpc_ms"] is None or r["alpaca_ms"] is None)
    summ = dict(run=run, antenna=a.antenna, place=a.place, note=a.note,
                samples=len(rows), failed=fails,
                sig_med=med(sigs), sig_min=min((s for s in sigs if s is not None), default=None),
                sig_max=max((s for s in sigs if s is not None), default=None),
                freq=med([r["freq"] for r in rows]),
                rpc_med=med([r["rpc_ms"] for r in rows]),
                rpc_p90=pct([r["rpc_ms"] for r in rows], 90),
                tcp_med=med([r["tcp_ms"] for r in rows]),
                alpaca_med=med([r["alpaca_ms"] for r in rows]),
                alpaca_p90=pct([r["alpaca_ms"] for r in rows], 90),
                smb_mbps=mbps, smb_file=fname)

    for path, data in (("samples.csv", rows), ("summary.csv", [summ])):
        p = os.path.join(a.outdir, path)
        new = not os.path.exists(p)
        with open(p, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
            if new:
                w.writeheader()
            w.writerows(data)

    say("SUMMARY " + json.dumps({k: (round(v, 1) if isinstance(v, float) else v)
                                 for k, v in summ.items()}))
    say(f"appended to {a.outdir}/summary.csv")


if __name__ == "__main__":
    main()
