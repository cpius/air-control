# Controlling a ZWO ASIAIR over the network

A small, dependency-free toolkit for driving a ZWO **ASIAIR** from any computer —
whether a standalone ASIAIR (Mini / Plus / Pro) or a camera with ASIAIR built in
(the ASI585MC Air, ASI2600MC Air and their siblings). It talks to the Air the
same way the ASIAIR phone app does. Everything is stdlib-only — `python3 <script>`
just works — with one optional exception noted below.

The Air exposes several network services; this toolkit uses the ones the app
actually relies on. Two need no authentication; the third — the main camera
channel — uses ZWO's RSA challenge handshake.

![The rig dashboard during a night on M52: the last autofocus run and the newest previews](docs/images/dashboard.png)

*The [dashboard](#9-dashboard--every-command-and-event-on-one-page) on a night out
on M52: the last autofocus sweep with its star close-ups, and the newest previews.*

## Layout

Run everything from the repository root — `python3 -u planetary/satvideo.py ...`,
`planetary/satloop.sh ...` — so relative paths such as `--key embedded_key.pem`
resolve the same way for every tool.

| Folder | What is in it |
|---|---|
| `lib/` | The building blocks the tools import: the 4700/4400 RPC client (`air_rpc`), logging, the 4800/4500 frame clients, mount, joystick and nudges, sessions, plate solving, frame analysis. Most also have a small CLI. |
| `rig/` | Finding the Air, the RSA key and handshake, Wi-Fi, status, power logging, and bringing the rig back after a restart. |
| `pointing/` | Goto, centring, sync and resync, joystick slews, grid and line searches, drift and pointing-model checks. |
| `focus/` | Autofocus, focus sweeps and metrics (stars, planets, the lunar limb and surface), the focus-point database, guide-sensor focus. |
| `planetary/` | Planet video: `satloop.sh`, `satvideo`, the planet hold, search and centring, clip checks, Saturn's moons. |
| `moon/` | Finding the Moon when pointing is lost, frames of it, the mosaic. |
| `calibrate/` | Measuring the rig: plate scale, camera angle, ADC, sensor dust, mount rates, recorder throughput. |
| `capture/` | Deep-sky capture: calibration frames, guiding, unattended runs and night plans, a single frame to FITS. |
| `horizon/` | The horizon survey and the batches that ran it. |
| `dashboard/` | The rig dashboard, live log page, weather, and a fake Air for offline work. |
| `tests/` | Offline tests: `tests/test_satloop.zsh`, `tests/test_clipcheck_verdicts.py`, `tests/test_satvideo_replay.py`. |
| `docs/` | `RPC_METHODS.md` (the method map) and `CMD_METHODS.tsv` (the app's command table). |

A tool imports `lib/` modules by their plain names (`from air_rpc import Air`);
each script puts `lib/` on `sys.path` itself, so nothing needs installing.

## The services this uses

| Port | Auth | What lives here |
|---|---|---|
| UDP **32227** | none | ASCOM Alpaca discovery (broadcast to find the Air) |
| Alpaca **TCP** | none | ASCOM Alpaca REST — **camera control**. Port is discovered (it's `32323` on the built-in Air units) |
| **4700** | RSA handshake | Native ASIAIR RPC — camera, focuser, filter wheel, plate solve, sequences, settings, telemetry |
| **4400** | none | Native ASIAIR RPC — **mount + guiding** (`scope_*` and guide commands) |
| **4800** | none | MainImageSocket — pull the last captured frame down natively (`main_image.py`) |
| **4500** | none | Guide image stream — frames produced by `loop` on 4400 |

`4700` and `4400` are ASIAIR firmware ports and are the same across the product
line; the Alpaca port can vary, so discover it. The Air may not answer ICMP (mine
doesn't), so don't rely on `ping` — use Alpaca discovery or a TCP scan.

## 1. Find your Air

```bash
python3 rig/discover.py                    # Alpaca UDP + mDNS + TCP sweep of your subnet
python3 rig/discover.py --subnet 10.0.0    # if you joined the Air's own Wi-Fi AP
python3 rig/discover.py --host <air-ip>    # fingerprint a known address
```

Note the Air's IP, and its Alpaca port if you'll use Alpaca. Substitute your IP
for `<air-ip>` throughout — or set it once and drop `--host` from every command:

```bash
export ASIAIR_HOST=<air-ip>            # every script reads this; --host overrides it
```

## 2. Camera — ASCOM Alpaca (works now, no key)

Alpaca is ZWO's documented REST API, so it won't break on a firmware bump. It
covers the **camera only**: connect, gain/offset, binning, subframe, expose, read
pixels, and the cooler on cooled cameras. Each connected camera is its own Alpaca
device — on the built-in units that's the main sensor plus the onboard guide
sensor; on a standalone ASIAIR it's whatever cameras you've plugged in.

```bash
python3 lib/alpaca.py --host <air-ip> info                         # devices + camera info
python3 lib/alpaca.py --host <air-ip> get camera 0 ccdtemperature
python3 lib/alpaca.py --host <air-ip> put camera 0 gain Gain=252
python3 lib/alpaca.py --host <air-ip> put camera 0 setccdtemperature SetCCDTemperature=-10
python3 lib/alpaca.py --host <air-ip> put camera 0 cooleron CoolerOn=True
python3 lib/alpaca.py --host <air-ip> expose 5 --gain 252 --out frame.json
```

`alpaca.py` defaults to port `32323` (the built-in Air units); pass `--port` for a
standalone ASIAIR, or use the port `discover.py` reported. `imagearray` returns
JSON, so a full frame is millions of numbers and is slow — use binning or a
subframe for anything interactive; for real captures the driver also serves the
binary `imagebytes` form.

## Planetary video — use the Air's own recorder

The firmware records AVI to eMMC and supports a readout ROI. The commands are
`start_record_avi` / `stop_record_avi` (**no parameters**) and `set_subframe` /
`get_subframe` (`{x, y, width, height}` in sensor pixels), on page **`"rtmp"`**
(the app's tag for the Video tab — `"video"` is rejected).

```bash
python3 planetary/video.py --host <air-ip> --key embedded_key.pem \
    --seconds 30 --exposure-ms 8 --gain 250 --roi 800x800
```

A small ROI is the whole point: `set_subframe` crops the **readout**, so the
frames are full sensor resolution *and* fast, straight to eMMC. The write rate
is a flat ~15–20 Mpx/s whatever the exposure — measured from the AVI headers,
not from the `write_file_fps` event, which is unreliable:

| ROI | frames/s |
|---|---|
| 400×400 | 95 |
| 512×512 | 50–70 |
| 800×800 | 31 |
| 1920×1080 | 6–8 |

Order matters: entering the `rtmp` page resets the subframe and auto-starts
capture, so set the ROI *after* the page switch, with capture stopped, and
read `get_subframe` back to verify — `video.py` does. Pull the AVI afterwards
from the SMB share (`//<air-ip>/EMMC%20Images`, the space encoded).

Also on the same page: `start_planet_stack` / `stop_planet_stack` (on-device
planetary stacking) and `set_rtmp_config` + `start_avi_rtmp` (live streaming).
Progress arrives as `AviRecord` events carrying
`{is_working, lapse_sec, fps, write_file_fps}`.

**Do not probe for method names.** These were all missed by probing —
`start_video`, `start_recording`, `start_video_record`, `set_roi` all return
`103 method not found`, which looks exactly like the feature being absent. The
app ships its own command table; `docs/CMD_METHODS.tsv` is that table
(289 commands, extracted from `com.zwoasi.kit.cmd.CmdMethod`). A `103` only
tells you your guess was wrong.

`video_preview_ser.py` (via `video.py --preview-ser`) is the fallback that
records the 4800 preview to a SER client-side. Its ceiling is low — the preview
is a fixed ~1472 px subsample of the sensor at ~1 fps on 2.4 GHz — so prefer
the native recorder.

`focus_monitor.py` is the focus companion: a passive live focus score
(flux-weighted RMS radius, which unlike peak brightness does not lie when you
change exposure or clip the core) that runs alongside the ASIAIR app.

```bash
python3 focus/focus_monitor.py --host <air-ip> --key embedded_key.pem --arcsec-per-px 2.462
```

## 3. Native RPC on 4700 — needs the RSA key

Port 4700 is the channel the app uses for the main camera, focuser, filter wheel,
plate solving, sequences, and all the settings and telemetry. Firmware 7.18+ gates
it: on connect it answers only `test_connection` and `get_verify_str`, and
**silently drops** everything else until the client authenticates.

The handshake: `get_verify_str` returns a challenge; you sign it **RSA PKCS#1 v1.5
/ SHA-1** and call `verify_client([signature, challenge])` (two positional
strings), then `pi_is_verified` reads true. Verification is **per connection**.

The catch is the key: signing needs an RSA private key that ZWO ships inside the
ASIAIR app, not on the device. `seestar_alp` implements the same handshake but
ships no key — each user supplies one extracted from the app they own, which ZWO's
own config frames under the DMCA interoperability exemption (17 U.S.C. § 1201(f)).
It lives as a PEM blob in the app's bundled `libopenssllib.so`; `extract_key.py`
pulls it out of an APK/XAPK for you.

Grab the ASIAIR app package first. If you don't have the app installed on an
Android device to pull the APK from, a mirror such as
[apkpure.com](https://apkpure.com/asiair/com.zwoasi.asiair) serves it as an
`.xapk` bundle — download that and point the script at it:

```bash
python3 rig/extract_key.py ASIAIR_x.y.z.xapk        # -> embedded_key.pem (git-ignored)
```

Then use it (the key stays local — `embedded_key.pem` is git-ignored):

```bash
python3 rig/handshake.py --host <air-ip> --key embedded_key.pem      # prove the handshake
python3 lib/air_rpc.py  --host <air-ip> --key embedded_key.pem probe # see what's implemented
python3 lib/air_rpc.py  --host <air-ip> --key embedded_key.pem call get_device_state
python3 lib/air_rpc.py  --host <air-ip> --key embedded_key.pem console
```

Signing needs the `cryptography` package — the only non-stdlib dependency, used
only for 4700 auth, and imported lazily so everything else stays dependency-free.

## 4. Mount + guiding on 4400 — no key

Mount and guiding are a **separate service on port 4400 with no authentication**.
This is easy to miss: mount methods return `103 method-not-found` on 4700 not
because they're gated, but because they're on the wrong port. Connect to 4400 and
call directly. Coordinates are **RA in hours, Dec/Alt/Az in degrees**.

```bash
python3 lib/mount.py --host <air-ip> info                  # model / firmware / driver
python3 lib/mount.py --host <air-ip> coord                 # live RA/Dec/Alt/Az + tracking
python3 lib/mount.py --host <air-ip> track on              # sidereal tracking
python3 lib/mount.py --host <air-ip> goto 20.016 35.365    # slew to RA(h) Dec(deg)
python3 lib/mount.py --host <air-ip> sync 20.016 35.365
python3 lib/mount.py --host <air-ip> park

python3 capture/guide.py --host <air-ip> state                 # Idle / Looping / Guiding / …
python3 capture/guide.py --host <air-ip> connect on
python3 capture/guide.py --host <air-ip> expose 1000
python3 capture/guide.py --host <air-ip> loop
```

Plate-solve-and-center uses both channels — the native `start_auto_goto` on 4700
(needs the key) exposes, solves, and nudges the mount until centered:

```bash
python3 pointing/solve_center.py --host <air-ip> 20.016 35.365  # refuses below-horizon targets
```

## 5. Power telemetry — is it dead, or just flat?

A battery running out looks exactly like a crashed Air from the network side:
no reply to ping, ARP `(incomplete)`, every port closed, subnet sweep empty. Two
signals precede it, and `telemetry.py` appends both to a CSV so the failure can
be seen coming — and so the moment of loss is itself recorded, as a row with an
empty voltage and `note=unreachable`.

```bash
python3 rig/telemetry.py --host <air-ip>                       # voltage only, 60s rows
python3 rig/telemetry.py --host <air-ip> --key embedded_key.pem  # + undervolt/temp
python3 rig/telemetry.py --host <air-ip> --once                # single reading
```

`scope_get_info.input_voltage` (4400, millivolts) is the mount's supply;
`PiStatus.is_undervolt` (4700, needs the key) is the Air complaining about its
own. Whether voltage is a usable fuel gauge depends on the supply: a regulated
output holds flat and then collapses, giving little notice, while an unregulated
one sags gradually. One full run-to-flat tells you which you have.

## 6. Frames are not saved unless you run a sequence

Worth knowing before a long night: everything driven through the **preview** page
is transient. `start_exposure` there exposes, and the frame can be pulled down
off port 4800 —

```bash
python3 lib/main_image.py --host <air-ip> --out frame    # last captured frame
```

— but the Air never writes it to its own storage, and **no dithering happens**.
Both come from the Air's sequence runner, which is a different page and a
different call:

```
set_page(["autosave"]) -> set_sequence([...]) -> set_sequence_setting([...])
-> start_exposure(["light"])
```

That is the only path that saves to eMMC and dithers between frames. The full
shape, and the four details that each break it silently, are in
[`docs/RPC_METHODS.md`](docs/RPC_METHODS.md) under *Autorun*.

## 7. Logging — a line a second through anything slow

Every tool in here talks to hardware over Wi-Fi, and the failures all look the
same from the outside: **a long silence**. A goto that is still slewing, a
socket the Air dropped, a camera another client is holding, a battery that just
died — all of them present as nothing happening. So nothing here is allowed to
go quiet. Any operation that can take more than a second reports itself **every
second while it runs**, with live values, through `airlog.py`.

```
00:25:15  +3.0s info  mount:  waiting for ScopeGoto (timeout 120s, keepalive every 5s)
00:25:17  +5.0s info  mount:  ... ScopeGoto  2.0s  working  RA=20.0200 Dec=35.1000  1 event(s)
00:25:18  +6.0s info  mount:  ... ScopeGoto  3.0s  working  RA=20.0400 Dec=35.2000  2 event(s)
00:25:24 +12.2s info  mount:  ScopeGoto complete after 9.2s (9 progress event(s))
```

The progress line comes from a background thread, deliberately: most of these
waits are blocked in `socket.recv` or `time.sleep`, where the calling code
cannot emit anything at all. Nothing prints until an operation has actually
been slow (1 s), so the fast path stays quiet and **every tick line in the log
means something really did take a second**.

Log output goes to **stderr**, so `mount.py coord > coords.json` still works.

| Flag | Effect |
|---|---|
| *(default)* | Per-second progress, state changes, warnings, errors. |
| `-v` | Adds every RPC call, every frame, every retry and reconnect. |
| `-vv` | Adds the wire: request and reply bodies. |
| `-q` | Warnings and errors only — silences the per-second ticks. |
| `--log-file PATH` | Append the full log to a file as well as stderr. |

`AIRLOG=debug` and `AIRLOG_FILE=path` set the same things from the environment,
which is what you want for an unattended overnight run. The flags work on either
side of a subcommand: `mount.py -v goto ...` and `mount.py goto ... -v` both
parse.

What is instrumented, roughly: every RPC call on 4400/4700 that outlives a
second; slews and homing, with live RA/Dec; the site-location hold; focuser
moves, with the position counting down; frame downloads on 4800, with
throughput; exposures, counting the shutter and then the readout separately;
guide calibration, by state; the pure-Python pixel work in `focus.py` and
`starhunt.py`, by row; subnet sweeps and mDNS browses, by host; and Alpaca
HTTP requests.

## 8. Focus frames are written as they are taken

`focus.py` commits **every frame to disk at the step**, not at the end of the
run. Each step writes three files immediately:

```
focus-frames/20260821-003119/
  step007.raw    the 16-bit row-major buffer, exactly as measured
  step007.json   frame geometry, focuser position, peak, star width, reject reason
  step007.png    a 240x240 closeup of the tracked star
```

This used to accumulate frame buffers in memory and render them after the
sweep, which was wrong twice over. It held ~75 MB of buffers for no benefit,
and — the real problem — it produced **nothing at all** when a run did not
reach the end. A sweep that lost the star at step 6, or that you killed, is
precisely the sweep whose frames you want, and those runs left an empty
directory behind. Frames rejected by the identity lock are written too, with
the reason in the filename, because a rejected frame is the most useful thing
in the directory.

Verified by SIGKILL mid-sweep: three complete steps, raw buffers intact.

`--images DIR` picks the directory, `--no-raw` keeps the PNGs but drops the
2.4 MB raw dumps, `--no-images` turns it off entirely.

## 9. Dashboard — every command and event on one page

`dashboard.py` serves a single page (weather, latest focus run, latest preview,
every command sent to the Air, every message from it split by subsystem) for
watching the rig from a phone on the balcony:

```bash
python3 dashboard/dashboard.py --bind 0.0.0.0        # http://<laptop-ip>:8765
```

Recording is automatic: `recorder.py` is tapped into `air_rpc.Air`, so every
tool in this repo feeds the log without changes. `snapshot.py` freezes the
page into one self-contained HTML file; `weather.py` is the sky-conditions
source (Open-Meteo + RainViewer) and works on its own too. `fake_air.py` and
`demo_data.py` let you develop against the dashboard with no Air on the network.

The Sky card: the cloud forecast for the night, dew spread, sun and moon, and
the rain radar centred on the balcony.

![The Sky card: cloud forecast, dew spread, temperature, wind, sun and moon altitude, and a rain radar](docs/images/dashboard-sky.png)

The Guiding card: RMS and peak error in RA and Dec, the error trace with the
correction pulses under it, and the guider's own events.

![The Guiding card: RMS figures, the RA and Dec error trace with pulses, and the guider event log](docs/images/dashboard-guiding.png)

`/adc` is the page for turning the atmospheric dispersion corrector: the
colour error right now, which way to move the prisms, and the error over the
session against the goal and against no ADC at all.

![The ADC correction page: current colour error on Saturn, the instruction to move the prisms together, and the error over time](docs/images/adc.png)

## 10. Horizon survey — what each balcony can actually see

Plate solving as a classifier: a solve is proof of open sky, a fast fail with
no stars is masonry. `ladder.py` bisects the roofline at one azimuth,
`refine.py` tightens a known bracket, `skysurvey.py` takes the individual
shots, and `make_horizon.py` / `survey_report.py` turn the JSONL into a
horizon mask and an HTML map. The `queue_*.sh` scripts are the batches that
were actually run.

```bash
python3 horizon/ladder.py --host <air-ip> --az 90 --lo 4 --hi 30      # find the roofline at az 90
python3 horizon/survey_report.py                                       # render the map
```

Recovery and housekeeping tools in the same family: `recover.py` (bring the
mount and cameras back after an Air restart), `restore_mount.py`,
`resync.py`, `wifi.py` (force the 2.4 GHz band — 5 GHz drops mid-slew on the
far balcony), `lock.py` (one client on the mount at a time), `sniff.py`,
`capture_cal.py` and `darks_when_cold.sh`. The `guidefocus*.py` files are
experiments in focusing the guide sensor and are kept for reference.

## 11. Planetary tracking — hold a planet centred while recording

`planet_track.py` is a closed loop that keeps a planet on the sensor centre
with timed joystick pulses at the 1× rate, at 1.5–2.8 Hz, and keeps doing it
while the Air records: frame → centroid → error → `scope_move` pulse. It
calibrates itself every run (direction signs flip with pier side; Dec backlash
is ~12″ and is measured and compensated), and it can read the main camera on
the `rtmp` page or the on-axis guide sensor.

```bash
python3 planetary/planet_track.py --host <air-ip> --source main --page focus --bin 2 --exp 0.05 --gain 100 --seconds 120
python3 planetary/planet_track.py --host <air-ip> --source main --video-roi 512x512 --exp 0.015 --gain 250 --record 90
```

Proven on Saturn 2026-09-02: a 512×512 ROI at 15 ms recorded 4494 frames at
49 fps while the loop held the planet to a median 9 px (4″), worst 17 px.

Around it: `joyslew.py` (a register-closed-loop joystick slew for when goto
is dead — chunked so the 4400 idle drop cannot lose a stop, with a detector
for the mount's phantom register jumps), `drift.py` (a polar-alignment drift
test from plate solves), `grab.py` (one frame to FITS), `centre_planet.py`
(goto-based centring), and the focus tools `focusstar.py` (interleaved
star sweep), `focus_planet.py` (V-curve on a planet's disc),
`focus_blurscale.py` / `focus_texture.py` / `focus_descend.py` (lunar-surface
metrics for finding focus from far out; note that the Air's 1472-wide frames
keep the Bayer mosaic, so every metric folds 2×2 superpixels first).

## Files

| File | What it does |
|---|---|
| `rig/discover.py` | Find the Air: Alpaca UDP discovery, mDNS, TCP sweep. |
| `lib/alpaca.py` | ASCOM Alpaca camera client + CLI; importable as `from alpaca import Alpaca`. |
| `lib/air_rpc.py` | Native 4700 RPC: `probe`, `call`, `console`, `listen`. `--key` runs the RSA handshake. |
| `lib/mount.py` | Mount control on 4400: `info`, `coord`, `track`, `goto`, `sync`, `park`. |
| `capture/guide.py` | Guiding on 4400: `state`, `connect`, `expose`, `loop`, `start`, `stop`. |
| `pointing/solve_center.py` | Plate-solve-and-center via native `start_auto_goto` (horizon-guarded). |
| `rig/telemetry.py` | Log supply voltage + the Air's undervolt flag to CSV, so a flat battery is distinguishable from a crash. |
| `rig/dewcheck.py` | Start-of-session dew check: one dry-run `dewctl` tick (margin, wanted duty) and whether a live `dewctl` is heating; run at the end of `rigstatus.py`. |
| `lib/main_image.py` | Native MainImageSocket client on 4800: pull the last captured frame. |
| `lib/guide_image.py` | Watch the guide camera live on 4500, without disturbing the main camera. |
| `lib/joystick.py` | Directional mount control on 4400 (`scope_move`) + slew-rate calibration. |
| `lib/starhunt.py` | Joystick-driven star search, for when plate solving isn't available. |
| `rig/demo_slew.py` | Small self-returning demonstration slew — a safe first move. |
| `rig/extract_key.py` | Pull the RSA interop key out of an ASIAIR APK/XAPK into `embedded_key.pem`. |
| `rig/handshake.py` | Standalone RSA handshake; proves it by reading `get_device_state`. |
| `rig/find_methods.py` | Enumerate implemented RPC methods (silence / `103`-vs-reply oracle). |
| `rig/smoke_test.py` | End-to-end Alpaca capture: connect, subframe, expose, read pixels. |
| `lib/airlog.py` | Logging core: levelled logger + the per-second progress ticker every slow operation uses. |
| `dashboard/dashboard.py` | Live rig dashboard on :8765 — weather, the Air's Wi-Fi link, focus, preview, guiding, and one timeline of commands out and messages in. |
| `dashboard/adc.html` | `/adc` on the dashboard: the live colour error from `planetary/adclive.py`, for turning the ADC. |
| `lib/recorder.py` | The tap inside `air_rpc.Air` that writes every command/reply/event to `~/ASICAP/dashboard/data/*.jsonl` (`ASICAP_DASHBOARD_DIR` moves it). |
| `dashboard/snapshot.py` | Freeze the dashboard into one self-contained HTML file. |
| `dashboard/weather.py` | Sky conditions now and 30 min out (Open-Meteo, RainViewer), with dew-point and Moon/Sun altitude. |
| `dashboard/fake_air.py`, `dashboard/demo_data.py` | A fake Air and synthetic data for developing the dashboard offline. |
| `horizon/ladder.py`, `horizon/refine.py`, `lib/skysurvey.py` | Horizon survey: solve-verified bisection of each roofline; `make_horizon.py` + `survey_report.py` render the mask and map. |
| `rig/recover.py`, `rig/restore_mount.py`, `pointing/resync.py` | Bring the rig back after an Air restart or a lost pointing model. |
| `rig/pcap_rpc.py` | Turn a tcpdump of the ASIAIR app into a readable RPC transcript: how the app's mount re-attach was found. |
| `rig/primecam.py` | After an Air boot, reopen the camera and take one frame, so `get_current_img` stops answering "there is no image now". |
| `rig/antennatest.py`, `rig/macwifi.py`, `rig/antenna_report.py` | Measure the Air's (or this Mac's) Wi-Fi link under one labelled condition, the same way every time; collect the runs into an antenna × band × place table. |
| `rig/wifi.py`, `pointing/lock.py` | Force the 2.4 GHz band and grade the signal per band; guarantee a single client on the mount. |
| `planetary/planet_track.py` | Closed-loop planet centring with joystick pulses, 1.5–2.8 Hz, runs during AVI recording. |
| `planetary/satseeing.py`, `planetary/cliploop.sh` | Hold Saturn and measure seeing every few minutes; record clips back to back with no gotos (safe past transit). |
| `planetary/clipseeing.py`, `planetary/pullbyseeing.py` | Tip-tilt seeing per finished clip; copy a night's AVIs off the Air best-seeing first. |
| `planetary/donutcentre_live.py`, `planetary/adclive.py` | Centre a planet from its defocused donut; live ADC readout that keeps the planet in the crop. |
| `moon/moonmosaic.py`, `moon/cloudwatch_limb.py` | Whole-Moon mosaic from register gotos; wait for clear sky at the limb, then measure sharpness. |
| `pointing/joyslew.py` | Joystick slew closed on the mount register, chunked and capped, aborts on a register jump. |
| `pointing/astapsolve.py` | Blind-solve a sparse, defocused frame with ASTAP, fed our own star detections as a synthetic image (0.2 s instead of 15 min); a focused frame falls back to ASTAP's own detector on the real image. |
| `pointing/scalesolve.py` | Solve a tiny field against a Gaia cone when the scale is known and the position only to a few degrees. |
| `pointing/fixpoint.py` | Solve, walk the sync in to the JNow truth, goto, repeat until the target is centred. |
| `pointing/drift.py` | Polar-alignment drift test: plate-solve one field for N minutes, fit the Dec drift. |
| `pointing/pa3p.py`, `pointing/paadjust.py`, `pointing/polehome.py` | Polar alignment by plate solving: fit the RA axis from 3+ solved points; a live readout while you turn the knobs; coarse tripod alignment from the home position. |
| `pointing/solvegoto.py`, `pointing/solvealign.py`, `pointing/fmalign.py` | Put a J2000 target on a chosen FMA pixel by solving and moving; finder alignment by plate solving, or live while you nudge the finder in its clamp. |
| `pointing/boresight.py`, `pointing/boreflex.py`, `pointing/scenebore.py` | Where each camera points: against the Moon, C8 vs FMA across poses (flexure), and the C8 inside the FMA field from any textured scene. |
| `pointing/c8centre.py`, `pointing/c8find.py` | Centre a bright extended target in the C8 without the FMA; find the Moon in the C8 from the FMA's measured sky mapping. |
| `pointing/mooncentre.py`, `pointing/moonfind.py`, `pointing/discscore.py` | Centre the Moon with a measured RA/Dec-to-pixel Jacobian; find it when the mount is not on the pole; tell the daytime Moon from lit cloud. |
| `pointing/brightraster.py` | Raster a small alt/az grid and report where the field is brightest (a narrow-field camera on lit windows). |
| `lib/planetephem.py` | Low-precision planet ephemeris (~1′), no library needed; same call shape as `moonephem`. |
| `capture/grab.py` | One fresh preview frame to a 16-bit FITS. |
| `capture/nightwatch.py` | Unattended deep-sky supervisor: measures each sub, restarts guiding or the sequence, refocuses, re-centres. `--no-guide` runs unguided. |
| `capture/subwatch.py` | Follow an autorun folder on the Air's share and measure each sub as it lands (FWHM, ecc, stars). |
| `capture/pnhold.py` | Lucky imaging of a small bright deep-sky target: hold it on the focus page and save every short sub. |
| `capture/fmarun.py`, `capture/nightplan.py` | Unguided FMA180 runs: short raw subs with a plate-solve re-centre every few minutes; a JSON plan of targets run back to back with joystick slews only (never a pier flip). |
| `capture/switchtarget.py` | Unattended C8 target switch at a set time: stop nightwatch and the autorun, temperature-correct the EAF, goto the next target. |
| `capture/previewwatch.py`, `capture/subpreview.py` | Show every new sub in the dashboard's preview pane (FMA `.npy` runs, autorun `.fit` subs) without touching the camera. |
| `capture/skywait.py` | Wait for a clear gap: count stars in a preview frame every few seconds; `CLEAR` after enough good frames in a row. |
| `capture/guidetest.py`, `capture/exposureladder.py` | Is guiding helping? Guided and unguided subs interleaved; star shape against exposure length (optics and vibration vs the mount). |
| `capture/landmark_mosaic.py`, `capture/moonburst.py` | Mosaic of a landmark on an alt/az grid; a short aligned and averaged burst from the main camera. |
| `planetary/venusshot.py` | Venus with the C8: guarded goto, spiral search, Jacobian centring, auto-exposed burst, shift-and-add of the sharpest frames. |
| `planetary/centre_planet.py`, `focus/focusstar.py`, `focus/focus_planet.py` | Goto-based centring; interleaved star focus sweep; V-curve focus on a planet's disc. |
| `focus/focus_blurscale.py`, `focus/focus_texture.py`, `focus/focus_descend.py` | Focus metrics on the lunar surface for when the image is a blur (superpixel-folded, cloud-tolerant). |
| `focus/fieldsweep.py`, `focus/texfocus.py` | Interleaved focus sweeps: median FWHM of SNR-gated stars on a rich field (shown live in the dashboard's Focus pane); lunar surface texture. |
| `focus/discscan.py` | Focus from far out: fit a grossly defocused star's disc at several EAF positions and extrapolate. |
| `focus/manualfocus.py`, `focus/starmeter.py`, `focus/starsize.py`, `focus/fieldfwhm.py` | Live meters for focusing by hand (a helical focuser, the guide knob): frame sharpness, star FWHM fitted on the raw Bayer pixels, the brightest star's size through a 3 nm filter, median FWHM of field stars. |
| `focus/donutsize.py`, `focus/donutstack.py` | Far from focus: a defocused star's diameter is linear in the distance to focus, so two readings give direction and distance; a stacked-star version for faint narrowband fields. |
| `focus/nbfocus.py` | Narrowband focus sweep on the brightest real stars, with hot pixels removed first (they fool `fieldsweep.py` through 3 nm). |
| `focus/guidescene.py`, `focus/guidestar.py` | Focus the 585 Air's on-axis guide sensor with its knob: on a far landmark by day, or on a star. |
| `focus/eafmove.py`, `focus/eafscan.py` | Move the EAF in hand-sized steps for visual focusing; scan for focus from scratch on any target with a new camera train. |
| `lib/focusrun.py`, `focus/focuslog2run.py` | The run folder the dashboard's Focus pane reads, so planet sweeps show there too; rebuild one from an old log. |
| `calibrate/collim.py` | Collimation and star test on a defocused star: shadow offset, ellipticity, ring brightness by sector. |
| `docs/RPC_METHODS.md` | Full method map for 4700 and 4400, extracted from the app. |

## Safety notes

- `air_rpc.py` keeps read-only methods (`PROBE_METHODS`) separate from
  state-changing ones (`WRITE_METHODS`); `probe` only ever sends the former.
- Mount `goto`/`sync`/`park` and guide calibration physically move the mount.
  `solve_center.py` refuses targets below the horizon — check before you slew.
- The RSA key is yours and stays local: `embedded_key.pem` is git-ignored, never
  commit it.

## License

Released under the [MIT License](LICENSE) © 2026 Mads Dørup.

The RSA-key handling is for interoperability with your own device, using an app
you are licensed to use, under the DMCA exemption at 17 U.S.C. § 1201(f). No key
material is included in this repository.
