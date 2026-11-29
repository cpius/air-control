#!/usr/bin/env python3
"""Measure THIS Mac's Wi-Fi link under one labelled condition (router channel tests).

Companion to antennatest.py (which measures the Air). Built 2026-11-25 when the
router's 5 GHz moved from Auto/ch 116 (DFS, 1 W EIRP allowed) to fixed ch 36
(non-DFS, 200 mW) so the Air could see 5 GHz at all.

Per run:
    CoreWLAN samples   RSSI, noise, tx rate, channel/width, every --interval s
    ping to router     --ping-count pings, loss + median/p90 ms
    networkQuality     macOS built-in up/down capacity + responsiveness
                       (internet-bound, so a ceiling, not a pure Wi-Fi number)

    python3 -u rig/macwifi.py --label "ch36 after switch" --place "desk"

Appends a summary row to <outdir>/mac_summary.csv.
"""
import argparse, csv, json, os, re, statistics, subprocess, tempfile, time

T0 = time.time()
SWIFT = r'''
import CoreWLAN
import Foundation
let n = Int(CommandLine.arguments[1])!
let dt = Double(CommandLine.arguments[2])!
let i = CWWiFiClient.shared().interface()!
for k in 0..<n {
  let ch = i.wlanChannel()
  print(k, i.rssiValue(), i.noiseMeasurement(), i.transmitRate(),
        ch?.channelNumber ?? -1, ch?.channelWidth.rawValue ?? -1)
  fflush(stdout)
  Thread.sleep(forTimeInterval: dt)
}
'''
WIDTH = {1: 20, 2: 40, 3: 80, 4: 160}


def say(msg):
    print(f"{time.strftime('%H:%M:%S')} {time.time() - T0:6.1f}s  {msg}", flush=True)


def med(xs):
    return statistics.median(xs) if xs else None


def p90(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.9 * (len(xs) - 1))))] if xs else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--label", required=True, help="e.g. 'ch116 before', 'ch36 after'")
    ap.add_argument("--place", default="desk", help="where the Mac is")
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--router", default="192.168.1.1")
    ap.add_argument("--ping-count", type=int, default=30)
    ap.add_argument("--no-nq", action="store_true", help="skip networkQuality")
    ap.add_argument("--outdir", default=os.path.expanduser(
        "~/ASICAP/telemetry/%s/antenna" % time.strftime("%Y-%m-%d")))
    a = ap.parse_args()
    os.makedirs(a.outdir, exist_ok=True)
    run = time.strftime("%Y-%m-%dT%H:%M:%S")
    say(f"run {run}: label={a.label!r} place={a.place!r}")

    sw = os.path.join(tempfile.mkdtemp(prefix="macwifi"), "cw.swift")
    open(sw, "w").write(SWIFT)
    rssi, noise, rate, chans = [], [], [], set()
    p = subprocess.Popen(["swift", sw, str(a.samples), str(a.interval)],
                         stdout=subprocess.PIPE, text=True)
    for line in p.stdout:
        k, r, nz, tx, ch, w = line.split()
        rssi.append(int(r)); noise.append(int(nz)); rate.append(float(tx))
        chans.add(f"{ch}/{WIDTH.get(int(w), w)}MHz")
        say(f"  {int(k) + 1:3d}/{a.samples}  rssi {r} dBm  noise {nz} dBm  "
            f"snr {int(r) - int(nz)} dB  tx {float(tx):.0f} Mbps  ch {ch}")
    p.wait()

    say(f"ping {a.router} x{a.ping_count} ...")
    pr = subprocess.Popen(["ping", "-c", str(a.ping_count), "-i", "0.2", a.router],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    rtts, sent, lost_line = [], a.ping_count, ""
    for line in pr.stdout:
        m = re.search(r"time=([\d.]+) ms", line)
        if m:
            rtts.append(float(m.group(1)))
            if len(rtts) % 10 == 0:
                say(f"  {len(rtts)} replies, median {med(rtts):.1f} ms")
        if "packet loss" in line:
            lost_line = line.strip()
    pr.wait()
    loss = 100.0 * (sent - len(rtts)) / sent
    say(f"  {lost_line}")

    nq = {}
    if not a.no_nq:
        say("networkQuality -s (sequential down then up, ~30 s) ...")
        r = subprocess.run(["networkQuality", "-s", "-c"], capture_output=True, text=True)
        try:
            nq = json.loads(r.stdout)
        except ValueError:
            say(f"  networkQuality output not JSON: {r.stdout[:200]!r} {r.stderr[:200]!r}")
        if nq:
            say(f"  down {nq.get('dl_throughput', 0) / 1e6:.0f} Mbps  "
                f"up {nq.get('ul_throughput', 0) / 1e6:.0f} Mbps  "
                f"responsiveness {nq.get('responsiveness') or nq.get('dl_responsiveness')}")

    summ = dict(run=run, label=a.label, place=a.place, channel=" ".join(sorted(chans)),
                rssi_med=med(rssi), rssi_min=min(rssi, default=None),
                rssi_max=max(rssi, default=None), noise_med=med(noise),
                snr_med=med([r - n for r, n in zip(rssi, noise)]),
                txrate_med=med(rate), ping_med=med(rtts), ping_p90=p90(rtts),
                ping_loss_pct=loss,
                nq_down_mbps=round(nq["dl_throughput"] / 1e6, 1) if nq.get("dl_throughput") else None,
                nq_up_mbps=round(nq["ul_throughput"] / 1e6, 1) if nq.get("ul_throughput") else None,
                nq_dl_resp=nq.get("dl_responsiveness"), nq_ul_resp=nq.get("ul_responsiveness"))
    path = os.path.join(a.outdir, "mac_summary.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ.keys()))
        if new:
            w.writeheader()
        w.writerow(summ)
    say("SUMMARY " + json.dumps(summ))
    say(f"appended to {path}")


if __name__ == "__main__":
    main()
