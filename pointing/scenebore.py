#!/usr/bin/env python3
"""Where does the C8 point inside the FMA's field? Measured on ANY textured scene.

The 11-22/23 nights left one question: the C8's boresight moved 7.2' relative to the FMA
(FMA/664 native px (967,423) on the Moon, pier east, against (1095,402) on Venus, pier west).
Mirror shift in the C8 would do that; so would the whole rig moving. This tool measures the
C8 frame centre in FMA pixels from ONE pointing, by matching the scene between the two cameras:
a far landmark by day, lit windows at dusk, a star field at night. No mount moves, no Moon,
no plate solve. Re-run it after each pose change (pier flip, altitude, refocus) and compare.

Per run: one FMA frame (664 opened as main), one C8 frame (585 opened as main), each with its own
auto-exposure; the C8 frame is resampled to the FMA's scale and matched with SIFT + RANSAC
(similarity transform, mirrored parity tried too). Prints the C8 centre in FMA native px, the fitted
scale/rotation (sanity: scale ~1.00, rotation ~52 deg), and the shift against the reference points.
Appends a record to <outdir>/scenebore.jsonl and writes an overlay PNG.

    ASIAIR_HOST=192.168.1.40 python3 -u pointing/scenebore.py --tag westA --outdir frames/scenebore/2026-11-23

    python3 pointing/scenebore.py --compare --outdir frames/scenebore/2026-11-23

Caveats that change what the numbers mean:
* PARALLAX. The scopes sit side by side, so a near target puts the C8 off by baseline/distance:
  20 cm at 100 m = 6.9', at 640 m = 1.1'. It is the same in pixel terms on both pier sides (it rotates
  with the tube), so pose-to-pose differences on ONE landmark are clean; comparing with the night
  references needs --distance-m and --baseline-cm.
* FOCUS. Moving the C8's EAF moves its pointing (~10' per 9600 steps on 11-22). Keep the EAF fixed
  between poses unless focus is the thing being tested; the EAF position is logged per record.
* TRACKING must be off on a terrestrial target (the scene would drift between the two grabs);
  the tool refuses otherwise unless --allow-tracking (for a star field at night).
"""
import argparse, json, math, os, sys, time
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import logging
from air_rpc import Air

ap = argparse.ArgumentParser()
ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST", "192.168.1.40"))
ap.add_argument("--outdir", required=True)
ap.add_argument("--tag", help="label for this pose, e.g. westA, eastA, west-alt40, west-eaf+2000")
ap.add_argument("--compare", action="store_true", help="print the table from <outdir>/scenebore.jsonl and exit")
ap.add_argument("--rematch", action="store_true", help="no capture: re-run the match on the saved frames of --tag")
ap.add_argument("--fma-cam", default="ZWO ASI664MC")
ap.add_argument("--c8-cam", default="ZWO ASI585MC Air")
ap.add_argument("--fma-exp", type=float, default=0.01, help="starting exposure, s (auto-exposure adjusts it)")
ap.add_argument("--c8-exp", type=float, default=0.5, help="starting exposure, s; the L-Ultimate needs seconds")
ap.add_argument("--fma-gain", type=int, default=100)
ap.add_argument("--c8-gain", type=int, default=300)
ap.add_argument("--c8-bin", type=int, default=2)
ap.add_argument("--fma-bin", type=int, default=1, help="2 = quarter the download on a weak link; results stay in native px")
ap.add_argument("--max-exp", type=float, default=20.0)
ap.add_argument("--fixed-exp", action="store_true", help="no auto-exposure: one frame each at the given exposures")
ap.add_argument("--fma-scale", type=float, default=3.313, help="arcsec per FMA/664 native px (11-22 Moon fit)")
ap.add_argument("--c8-scale", type=float, default=0.4226, help="arcsec per 585 native px on the C8 + reducer (11-22)")
ap.add_argument("--ref", action="append", default=None,
                help="x,y:label reference C8 centre in FMA native px (repeatable). Default: the 11-22 Moon and 11-23 Venus points")
ap.add_argument("--distance-m", type=float, help="landmark distance, for the parallax note")
ap.add_argument("--baseline-cm", type=float, default=None, help="C8-to-FMA axis separation, for the parallax note")
ap.add_argument("--allow-tracking", action="store_true", help="sky targets: do not refuse when tracking is on")
ap.add_argument("--leave", default=None, help="camera to leave open as main afterwards (default: --c8-cam)")
a = ap.parse_args()
REFS = a.ref or ["967,423:moon-1122-pier-east", "1095,402:venus-1123-pier-west"]
JL = os.path.join(a.outdir, "scenebore.jsonl")
T0 = time.time()
def say(*x): print("%s +%6.1fs " % (time.strftime("%H:%M:%S"), time.time() - T0), *x, flush=True)


def compare():
    if not os.path.exists(JL):
        sys.exit("no %s yet" % JL)
    recs = [json.loads(l) for l in open(JL) if l.strip()]
    print("%-16s %-8s %-5s %6s %6s %6s %7s %7s %5s %6s %6s %5s" % (
        "tag", "time", "pier", "alt", "az", "EAF", "C8 x", "C8 y", "inl", "scale", "rot", "rms"))
    base = None
    for r in recs:
        m = r.get("match") or {}
        if not m.get("ok"):
            print("%-16s %-8s %-5s %6.1f %6.1f %6s   match FAILED (%s)" % (
                r["tag"], r["time"][11:19], r["pier"], r["alt"], r["az"], r.get("eaf"), m.get("why"))); continue
        print("%-16s %-8s %-5s %6.1f %6.1f %6s %7.1f %7.1f %5d %6.3f %6.1f %5.2f" % (
            r["tag"], r["time"][11:19], r["pier"], r["alt"], r["az"], r.get("eaf"), m["cx"], m["cy"],
            m["inliers"], m["scale"], m["rot_deg"], m["rms_px"]))
        if base is None:
            base = r
    ok = [r for r in recs if (r.get("match") or {}).get("ok")]
    if len(ok) >= 2:
        b = ok[0]["match"]
        print("\nshift of the C8 centre against %r (FMA native px -> arcmin at %.3f\"/px):" % (ok[0]["tag"], a.fma_scale))
        for r in ok[1:]:
            m = r["match"]; dx, dy = m["cx"] - b["cx"], m["cy"] - b["cy"]
            print("  %-16s dx %+7.1f dy %+7.1f px  = %5.2f'" % (r["tag"], dx, dy, math.hypot(dx, dy) * a.fma_scale / 60))


if a.compare:
    compare(); sys.exit(0)
if not a.tag:
    sys.exit("--tag is required (a label for this pose)")
os.makedirs(a.outdir, exist_ok=True)
import cv2


# ---------------------------------------------------------------- matching ----
def to_gray(img):
    """Bayer mosaic -> gray (bilinear), mono -> as is. Detects the mosaic from the row autocorrelation."""
    c = img[::3, :].astype(np.float64); c = c - c.mean(axis=1, keepdims=True); v = (c * c).mean() or 1.0
    r1 = (c[:, :-1] * c[:, 1:]).mean() / v; r2 = (c[:, :-2] * c[:, 2:]).mean() / v
    if r2 > r1 + 0.05:
        g = cv2.cvtColor(np.clip(img, 0, 65535).astype(np.uint16), cv2.COLOR_BayerBG2GRAY).astype(np.float32)
        return g, True
    return img.astype(np.float32), False


def to8(g):
    """Robust stretch + CLAHE, so daylight facades and lit windows at dusk both give features."""
    lo, hi = np.percentile(g, 0.5), np.percentile(g, 99.8)
    x = np.clip((g - lo) / max(hi - lo, 1e-6), 0, 1)
    x = np.log1p(30 * x) / np.log1p(30)               # lifts dark facades next to bright windows
    u = (x * 255).astype(np.uint8)
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(u)


SIFT = None


def _fit(kc, dc, f8, x0=0, y0=0):
    """Ratio-test matches of the C8 keypoints against f8 (a crop at x0,y0 of the FMA frame), RANSAC similarity."""
    kf, df = SIFT.detectAndCompute(f8, None)
    if dc is None or df is None or len(kf) < 6:
        return None, 0, 0, len(kf or [])
    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(dc, df, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < 0.8 * p[1].distance]
    if len(good) < 4:
        return None, 0, len(good), len(kf)
    src = np.float32([kc[m.queryIdx].pt for m in good])
    dst = np.float32([kf[m.trainIdx].pt for m in good]) + np.float32([x0, y0])
    M, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0,
                                         maxIters=20000, confidence=0.999)
    if M is None:
        return None, 0, len(good), len(kf)
    inl = inl.ravel().astype(bool)
    pred = (M[:, :2] @ src[inl].T).T + M[:, 2]
    rms = float(np.sqrt(np.mean(np.sum((pred - dst[inl]) ** 2, axis=1)))) if inl.any() else 99.0
    return (M, rms), int(inl.sum()), len(good), len(kf)


def match(fma, c8, c8_px_scale, fma_bin=1):
    """Similarity transform mapping the resampled C8 frame into the FMA frame.
    Pass 1 matches against the whole FMA frame; pass 2 re-matches inside the predicted footprint (+50%),
    where the FMA's own keypoints are dense enough to give many inliers.
    Returns the C8 centre in FMA NATIVE px (cx, cy) plus fit diagnostics; corners are in frame px."""
    global SIFT
    SIFT = SIFT or cv2.SIFT_create(nfeatures=0, contrastThreshold=0.02)
    s0 = c8_px_scale / (a.fma_scale * fma_bin)       # C8 px -> FMA frame px, nominal
    h, w = c8.shape
    small = cv2.resize(c8, (max(8, int(round(w * s0))), max(8, int(round(h * s0)))), interpolation=cv2.INTER_AREA)
    f8, c8u = to8(fma), to8(small)
    sh, sw = small.shape
    best = None
    for mirror in (False, True):
        img = cv2.flip(c8u, 1) if mirror else c8u
        kc, dc = SIFT.detectAndCompute(img, None)
        if dc is None or len(kc) < 6:
            continue
        r, n, ng, nkf = _fit(kc, dc, f8)
        passes = 1
        if r is not None and abs(math.hypot(r[0][0, 0], r[0][1, 0]) - 1) < 0.15:
            M = r[0]
            pts = np.array([M @ np.array([u, v, 1.0]) for u, v in ((0, 0), (sw, 0), (sw, sh), (0, sh))])
            c, half = pts.mean(axis=0), (pts.max(axis=0) - pts.min(axis=0)) * 0.75
            x0, y0 = [int(max(0, v)) for v in c - half]
            x1, y1 = int(min(f8.shape[1], c[0] + half[0])), int(min(f8.shape[0], c[1] + half[1]))
            if x1 - x0 > 16 and y1 - y0 > 16:
                r2, n2, ng2, nkf2 = _fit(kc, dc, f8[y0:y1, x0:x1], x0, y0)
                if r2 is not None and n2 > n:
                    r, n, ng, nkf, passes = r2, n2, ng2, nkf2, 2
        if r is None:
            cand = dict(ok=False, mirror=mirror, inliers=n, matches=ng,
                        why="%d ratio-test matches (%d C8 / %d FMA keypoints)" % (ng, len(kc), nkf))
            if best is None:
                best = cand
            continue
        M, rms = r
        sc = float(math.hypot(M[0, 0], M[1, 0])); rot = float(math.degrees(math.atan2(M[1, 0], M[0, 0])))
        # C8 frame centre: native-frame centre -> resampled (and mirrored) coords -> FMA px
        cx_s, cy_s = (w - 1) / 2 * sw / w, (h - 1) / 2 * sh / h
        if mirror:
            cx_s = sw - 1 - cx_s
        cx, cy = M @ np.array([cx_s, cy_s, 1.0])
        corners = [(M @ np.array([u, v, 1.0])).tolist() for (u, v) in ((0, 0), (sw - 1, 0), (sw - 1, sh - 1), (0, sh - 1))]
        ok = abs(sc - 1) < 0.15 and (n >= 8 or (n >= 5 and abs(sc - 1) < 0.05 and rms < 1.0))
        cand = dict(ok=ok, mirror=mirror, inliers=n, matches=ng, passes=passes, scale=sc, rot_deg=rot,
                    rms_px=rms * fma_bin, cx=float(cx) * fma_bin, cy=float(cy) * fma_bin, M=M.tolist(),
                    corners=corners, fma_bin=fma_bin, kp_c8=len(kc), kp_fma=nkf)
        if not ok:
            cand["why"] = "%d inliers, scale %.3f, rms %.2f px" % (n, sc, rms)
        if best is None or (cand.get("inliers", 0) > best.get("inliers", 0)):
            best = cand
    return best or dict(ok=False, why="no keypoints"), f8, c8u


def overlay(f8, m, path, fma_bin=1):
    img = cv2.cvtColor(f8, cv2.COLOR_GRAY2BGR)
    if m.get("corners"):
        pts = np.int32(m["corners"]).reshape(-1, 1, 2)
        cv2.polylines(img, [pts], True, (0, 255, 0) if m.get("ok") else (0, 0, 255), 3)
        cv2.circle(img, (int(m["cx"] / fma_bin), int(m["cy"] / fma_bin)), 10, (0, 255, 0), 2)
    for r in REFS:
        xy, lab = r.split(":", 1) if ":" in r else (r, "")
        x, y = [float(v) / fma_bin for v in xy.split(",")]
        cv2.drawMarker(img, (int(x), int(y)), (0, 200, 255), cv2.MARKER_CROSS, 30, 2)
        cv2.putText(img, lab, (int(x) + 12, int(y) - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 200, 255), 2)
    cv2.imwrite(path, cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA))


def report(m, rec):
    if not m.get("ok"):
        say("MATCH FAILED: %s -- look at the PNGs; the scene may be too plain or the C8 off the FMA's field" % m.get("why"))
        return
    say("C8 centre = FMA native px (%.1f, %.1f)   [%d inliers of %d matches, rms %.2f px, scale %.3f, rot %+.1f deg%s]" % (
        m["cx"], m["cy"], m["inliers"], m["matches"], m["rms_px"], m["scale"], m["rot_deg"], ", MIRRORED" if m["mirror"] else ""))
    for r in REFS:
        xy, lab = r.split(":", 1) if ":" in r else (r, "")
        x, y = [float(v) for v in xy.split(",")]
        dx, dy = m["cx"] - x, m["cy"] - y
        say("  vs %-24s dx %+7.1f dy %+7.1f px = %5.2f'" % (lab, dx, dy, math.hypot(dx, dy) * a.fma_scale / 60))
    if a.distance_m and a.baseline_cm:
        say("  parallax at %.0f m with a %.0f cm baseline: %.2f' (constant across poses on this landmark)" % (
            a.distance_m, a.baseline_cm, a.baseline_cm / 100 / a.distance_m * 180 / math.pi * 60))


if a.rematch:
    fma = np.load(os.path.join(a.outdir, "%s_fma.npy" % a.tag)); c8 = np.load(os.path.join(a.outdir, "%s_c8.npy" % a.tag))
    recs = [json.loads(l) for l in open(JL) if l.strip()] if os.path.exists(JL) else []
    rec = next((r for r in recs if r["tag"] == a.tag), None)
    binc = (rec or {}).get("c8_bin", a.c8_bin); binf = (rec or {}).get("fma_bin", a.fma_bin)
    fg, _ = to_gray(fma); cg, _ = to_gray(c8)
    m, f8, c8u = match(fg, cg, a.c8_scale * binc, binf)
    overlay(f8, m, os.path.join(a.outdir, "%s_overlay.png" % a.tag), binf); report(m, rec); sys.exit(0)


# ---------------------------------------------------------------- capture ----
from daypipes import Pipes
logging.getLogger("image").setLevel(logging.WARNING)

mnt = Air(a.host, 4400, timeout=15)
def mount_info():
    return mnt.call("scope_get_info", [], timeout=15)["result"]

mi = mount_info()
say("mount: pier %s  alt %.2f az %.2f  RA %.4f Dec %+.3f  tracking %s" % (
    mi["pier_side"], mi["Alt"], mi["Az"], mi["RA"], mi["Dec"], mi["is_enable_track"]))
if mi["is_enable_track"] and not a.allow_tracking:
    sys.exit("ABORT: tracking is ON -- a terrestrial scene would move between the two grabs. "
             "Turn it off (scope_set_track_state false), or pass --allow-tracking on a sky target.")

p = Pipes(a.host)
s = p.s


def open_cam(name):
    st = p.c("get_camera_state")
    if isinstance(st, dict) and st.get("name") == name and st.get("state") != "close":
        return
    for k in range(3):
        p.c("stop_exposure"); p.c("close_camera"); time.sleep(1.5); p.c("get_connected_cameras")
        r = p.c("open_camera", [name]); time.sleep(2.0)
        st = p.c("get_camera_state")
        say("open_camera %r -> %s, state %s" % (name, r, st))
        if isinstance(st, dict) and st.get("name") == name and st.get("state") != "close":
            p.page = p.bin = p.exp = p.gain = None        # new camera: Pipes must set everything again
            return
    raise RuntimeError("could not open %s" % name)


def shoot(name, exp, gain, binning, what):
    open_cam(name)
    for k in range(6):
        p.setup("preview", exp, gain, binning)
        img, w, h, info = p.grab(timeout=exp + 40)
        full = 65535.0 if info["depth"] == 16 else 255.0
        q = float(np.percentile(img, 99.5)) / full
        say("%s %dx%d  exp %.4fs g%d bin%d  p99.5 %.0f%% of full%s" % (
            what, w, h, exp, gain, binning, 100 * q, "" if info.get("fresh") else "  (STALE?)"))
        if a.fixed_exp or 0.08 <= q <= 0.85:            # SIFT needs texture, not a full well; every retry costs a download
            return img, exp
        if q > 0.97:
            nexp = exp * 0.15
        else:
            nexp = exp * 0.45 / max(q, 0.003)
        nexp = min(max(nexp, 0.0002), a.max_exp)
        if abs(nexp - exp) / exp < 0.05:
            return img, exp
        exp = nexp
    return img, exp


leave = a.leave or a.c8_cam
try:
    eaf = p.c("get_focuser_position")
    fi = p.c("get_focuser_info"); temp = fi.get("temperature") if isinstance(fi, dict) else None
    say("EAF %s  (%s C)   cameras: %s" % (eaf, temp, p.c("get_connected_cameras")))
    fma, fexp = shoot(a.fma_cam, a.fma_exp, a.fma_gain, a.fma_bin, "FMA")
    c8, cexp = shoot(a.c8_cam, a.c8_exp, a.c8_gain, a.c8_bin, "C8 ")
    mi2 = mount_info()
    moved = math.hypot((mi2["Az"] - mi["Az"]) * math.cos(math.radians(mi["Alt"])), mi2["Alt"] - mi["Alt"]) * 60
    if moved > 0.5:
        say("WARNING: the mount register moved %.1f' between start and end -- result is suspect" % moved)
finally:
    try:
        open_cam(leave)
    except Exception as e:
        say("could not reopen %s: %s" % (leave, e))
    p.close(); mnt.close()

np.save(os.path.join(a.outdir, "%s_fma.npy" % a.tag), fma.astype(np.uint16))
np.save(os.path.join(a.outdir, "%s_c8.npy" % a.tag), c8.astype(np.uint16))
fg, fmos = to_gray(fma); cg, cmos = to_gray(c8)
say("FMA %s, C8 %s -> matching" % ("Bayer" if fmos else "mono", "Bayer" if cmos else "mono/binned"))
m, f8, c8u = match(fg, cg, a.c8_scale * a.c8_bin, a.fma_bin)
cv2.imwrite(os.path.join(a.outdir, "%s_c8.png" % a.tag), c8u)
overlay(f8, m, os.path.join(a.outdir, "%s_overlay.png" % a.tag), a.fma_bin)
rec = dict(tag=a.tag, time=time.strftime("%Y-%m-%dT%H:%M:%S"), pier=mi["pier_side"], alt=mi["Alt"], az=mi["Az"],
           ra=mi["RA"], dec=mi["Dec"], tracking=mi["is_enable_track"], eaf=eaf, eaf_temp=temp,
           fma_exp=fexp, c8_exp=cexp, c8_bin=a.c8_bin, fma_bin=a.fma_bin, distance_m=a.distance_m, baseline_cm=a.baseline_cm,
           match={k: v for k, v in m.items() if k != "M"} | ({"M": m["M"]} if "M" in m else {}))
with open(JL, "a") as f:
    f.write(json.dumps(rec) + "\n")
report(m, rec)
say("wrote %s_overlay.png, %s" % (os.path.join(a.outdir, a.tag), JL))
