#!/usr/bin/env python3
"""Build results.json for the antenna-test artifact from antennatest/macwifi CSVs.

The test matrix (antenna x band x place) is defined here; each antennatest.py
run is mapped onto a cell by its --antenna, the band from the measured freq,
and its --place/--note (router + "door open"/"door shut", or "east balcony").
The latest run in a cell wins; earlier ones still appear in the run log.

    python3 rig/antenna_report.py --dir ~/ASICAP/telemetry/2026-11-25/antenna
"""
import argparse, csv, json, os, time

ANTENNAS = [("short", "Short antenna"), ("long", "Long antenna")]
BANDS = [("5", "5 GHz", "router ch 36, fixed"), ("2.4", "2.4 GHz", "router ch 1")]
PLACES = [
    ("router-open", "By the router", "closet door open"),
    ("router-shut", "By the router", "closet door shut"),
    ("east", "East balcony", "closet door shut, balcony door closed"),
]
# Suggested order (band, antenna, place): every 5 GHz cell first, because each band
# switch needs the phone app; then snake through so each step changes ONE thing
# (door, antenna swap, or carrying the rig).
ORDER = [("5", "short", "router-open"), ("5", "short", "router-shut"),
         ("5", "long", "router-shut"), ("5", "long", "router-open"),
         ("5", "long", "east"), ("5", "short", "east"),
         ("2.4", "short", "east"), ("2.4", "long", "east"),
         ("2.4", "long", "router-shut"), ("2.4", "long", "router-open"),
         ("2.4", "short", "router-open"), ("2.4", "short", "router-shut")]

# Earlier measurements, for scale. Not part of the matrix.
REFERENCE = [
    dict(when="2026-11-23", antenna="Broken original", band="2.4", place="East balcony",
         sig_med=-90, alpaca_med=371, smb_mbps=0.17,
         note="SMB read ~170 KB/s; Alpaca measured with camera calls, not apiversions"),
    dict(when="2026-11-23", antenna="Broken original", band="2.4", place="By the router",
         sig_med=-69, sig_min=-70, sig_max=-65, alpaca_med=107,
         note="no 5 GHz visible (hotspot was on 2.4 GHz)"),
    dict(when="2026-11-23", antenna="No antenna", band="2.4", place="By the router",
         sig_med=-72, alpaca_med=120, smb_mbps=5.8,
         note="SMB from the 811 MB Venus pull"),
]

# Router 5 GHz channel experiments (hand-kept: what the Air did on each).
CHANNELS = [
    dict(channel="116 (Auto)", mac_label="ch 116 before switch",
         detail="Router's own pick until tonight. DFS: 1 W allowed; 80 MHz reaches the weather-radar "
                "channels 120-128, so a 10-minute radar check at every start.",
         air="Not tested (Air's hotspot was on 2.4 GHz then)", air_ok=None),
    dict(channel="36", mac_label="ch36 after switch",
         detail="Not DFS: no radar check, 200 mW limit.",
         air="Joins: −40 dBm, 11.6 MB/s (short antenna, by router)", air_ok=True),
    dict(channel="100", mac_label="ch100",
         detail="DFS: 1 W allowed, 1-minute radar check.",
         air="Won't join. Asked for 5 GHz, the Air dropped off Wi-Fi entirely (hotspot too); "
             "needed a reboot", air_ok=False),
]

MAC_BEFORE = dict(run="2026-11-25T00:21", label="ch 116 before switch", channel="116/80MHz",
                  rssi_med=-61, rssi_min=-62, rssi_max=-58, noise_med=-87, snr_med=26,
                  txrate_med=648, note="signal readings only; no speed test before the switch")


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def band_of(freq):
    f = num(freq) or 0
    return "2.4" if 2400 <= f <= 2500 else "5" if 5000 <= f <= 5900 else "?"


def place_of(place, note):
    """Base place for the matrix. East balcony is defined with the closet door shut."""
    s = f"{place} {note}".lower()
    if "east" in s:
        return "east"
    if "west" in s:
        return "west"
    if "router" in s:
        if "shut" in s or "closed" in s:
            return "router-shut"
        if "open" in s:
            return "router-open"
    return "other"


def variants_of(place_key, note, orient):
    """What differs from the matrix's standard setup for this place."""
    s = (note or "").lower()
    v = []
    if orient != "up":
        v.append({"down": "antenna pointing down", "sideways": "antenna sideways",
                  "tilted": "antenna tilted"}.get(orient, orient))
    if place_key == "east" and "closet door open" in s:
        v.append("closet door open")
    if "balcony door open" in s:
        v.append("balcony door open")
    return v


def orient_of(note):
    """Antenna angle from the run note. Matrix cells use upright runs only."""
    s = (note or "").lower()
    if "down" in s:
        return "down"
    if "sideways" in s or "horizontal" in s or "flat" in s:
        return "sideways"
    if "tilt" in s or "45" in s:
        return "tilted"
    return "up"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default=os.path.expanduser(
        "~/ASICAP/telemetry/%s/antenna" % time.strftime("%Y-%m-%d")))
    ap.add_argument("--out", default=None, help="default: <dir>/report/results.json")
    a = ap.parse_args()
    out = a.out or os.path.join(a.dir, "report", "results.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)

    runs = []
    p = os.path.join(a.dir, "summary.csv")
    if os.path.exists(p):
        for r in csv.DictReader(open(p)):
            runs.append(dict(
                run=r["run"], antenna=r["antenna"], band=band_of(r["freq"]),
                place=place_of(r["place"], r["note"]), place_text=r["place"], note=r["note"],
                orient=orient_of(r["note"]),
                variants=variants_of(place_of(r["place"], r["note"]), r["note"], orient_of(r["note"])),
                freq=num(r["freq"]), samples=int(r["samples"]), failed=int(r["failed"]),
                sig_med=num(r["sig_med"]), sig_min=num(r["sig_min"]), sig_max=num(r["sig_max"]),
                tcp_med=num(r["tcp_med"]), alpaca_med=num(r["alpaca_med"]),
                alpaca_p90=num(r["alpaca_p90"]), rpc_med=num(r["rpc_med"]),
                smb_mbps=num(r["smb_mbps"])))

    cells = {}
    for r in runs:
        if r["variants"]:
            continue
        key = f"{r['antenna']}|{r['band']}|{r['place']}"
        prev = cells.get(key)
        cells[key] = dict(r, runs=(prev["runs"] + 1) if prev else 1)

    angles = []
    for r in runs:
        if not r["variants"]:
            continue
        base = cells.get(f"{r['antenna']}|{r['band']}|{r['place']}")
        angles.append(dict(r, up_sig=base["sig_med"] if base else None,
                           delta=(r["sig_med"] - base["sig_med"]) if base and r["sig_med"] is not None else None,
                           up_smb=base["smb_mbps"] if base else None))

    nxt = next((f"{a_}|{b}|{p_}" for b, a_, p_ in ORDER
                if f"{a_}|{b}|{p_}" not in cells), None)

    mac = [MAC_BEFORE]
    p = os.path.join(a.dir, "mac_summary.csv")
    if os.path.exists(p):
        for r in csv.DictReader(open(p)):
            mac.append(dict(run=r["run"], label=r["label"], channel=r["channel"],
                            rssi_med=num(r["rssi_med"]), rssi_min=num(r["rssi_min"]),
                            rssi_max=num(r["rssi_max"]), noise_med=num(r["noise_med"]),
                            snr_med=num(r["snr_med"]), txrate_med=num(r["txrate_med"]),
                            ping_med=num(r["ping_med"]), ping_loss_pct=num(r["ping_loss_pct"]),
                            nq_down_mbps=num(r["nq_down_mbps"]), nq_up_mbps=num(r["nq_up_mbps"])))

    data = dict(
        updated=time.strftime("%Y-%m-%d %H:%M"),
        antennas=[dict(key=k, label=l) for k, l in ANTENNAS],
        bands=[dict(key=k, label=l, detail=d) for k, l, d in BANDS],
        places=[dict(key=k, label=l, detail=d) for k, l, d in PLACES],
        order=[f"{a_}|{b}|{p_}" for b, a_, p_ in ORDER],
        cells=cells, next=nxt, runs=runs, angles=angles, reference=REFERENCE, mac=mac,
        channels=[dict(c, mac=next((m for m in mac if m["label"] == c["mac_label"]), None))
                  for c in CHANNELS])
    with open(out, "w") as fh:
        json.dump(data, fh, indent=1)
    done = sum(1 for k in data["order"] if k in cells)
    print(f"{out}: {done}/{len(data['order'])} matrix cells done, {len(runs)} runs, next={nxt}")


if __name__ == "__main__":
    main()
