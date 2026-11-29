#!/usr/bin/env python3
"""Low-precision planet ephemeris (JPL Standish approximate Keplerian elements,
1800-2050, ~1' geocentric) with a crude precession to the equinox of date -- for
pointing a 3.5 x 2 deg finder when no ephemeris library is installed. Same call
shape as moonephem.moon(), and body('moon', ...) delegates to it.

    python3 lib/planetephem.py --body saturn               # now, Copenhagen
    python3 lib/planetephem.py --body venus --utc 2026-11-22T09:00:00

Ignores light time, aberration, nutation and refraction (all < 1' except
refraction, which is ~5' at alt 10 and is absorbed by a measured register offset).
"""
import argparse, datetime as dt, math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moonephem as me

D2R = math.pi / 180.0
LAT, LON = 55.689444, 12.555278
# a (AU), e, I, L, long. perihelion, long. node (deg, J2000 ecliptic); rates per Julian century
ELEMENTS = {
    "mercury": ((0.38709927, 0.20563593, 7.00497902, 252.25032350, 77.45779628, 48.33076593),
                (0.00000037, 0.00001906, -0.00594749, 149472.67411175, 0.16047689, -0.12534081)),
    "venus": ((0.72333566, 0.00677672, 3.39467605, 181.97909950, 131.60246718, 76.67984255),
              (0.00000390, -0.00004107, -0.00078890, 58517.81538729, 0.00268329, -0.27769418)),
    "earth": ((1.00000261, 0.01671123, -0.00001531, 100.46457166, 102.93768193, 0.0),
              (0.00000562, -0.00004392, -0.01294668, 35999.37244981, 0.32327364, 0.0)),
    "mars": ((1.52371034, 0.09339410, 1.84969142, -4.55343205, -23.94362959, 49.55953891),
             (0.00001847, 0.00007882, -0.00813131, 19140.30268499, 0.44441088, -0.29257343)),
    "jupiter": ((5.20288700, 0.04838624, 1.30439695, 34.39644051, 14.72847983, 100.47390909),
                (-0.00011607, -0.00013253, -0.00183714, 3034.74612775, 0.21252668, 0.20469106)),
    "saturn": ((9.53667594, 0.05386179, 2.48599187, 49.95424423, 92.59887831, 113.66242448),
               (-0.00125060, -0.00050991, 0.00193609, 1222.49362201, -0.41897216, -0.28867794)),
    "uranus": ((19.18916464, 0.04725744, 0.77263783, 313.23810451, 170.95427630, 74.01692503),
               (-0.00196176, -0.00004397, -0.00242939, 428.48202785, 0.40805281, 0.04240589)),
    "neptune": ((30.06992276, 0.00859048, 1.77004347, -55.12002969, 44.96476227, 131.78422574),
                (0.00026291, 0.00005105, 0.00035372, 218.45945325, -0.32241464, -0.00508664)),
}
DIAM_1AU = {"mercury": 6.74, "venus": 16.68, "mars": 9.36, "jupiter": 196.9, "saturn": 165.6, "uranus": 70.5, "neptune": 68.3}   # arcsec
BODIES = ["moon", "mercury", "venus", "mars", "jupiter", "saturn", "uranus", "neptune", "sun"]


def heliocentric(name, T):
    """Heliocentric J2000 ecliptic x, y, z (AU)."""
    (a, e, I, L, wb, Om), rate = ELEMENTS[name]
    a += rate[0] * T; e += rate[1] * T; I += rate[2] * T; L += rate[3] * T; wb += rate[4] * T; Om += rate[5] * T
    w = wb - Om
    M = ((L - wb + 180) % 360) - 180
    E = M + e / D2R * math.sin(M * D2R)
    for _ in range(10):
        E -= (E - e / D2R * math.sin(E * D2R) - M) / (1 - e * math.cos(E * D2R))
    xp = a * (math.cos(E * D2R) - e); yp = a * math.sqrt(1 - e * e) * math.sin(E * D2R)
    cw, sw, cO, sO, cI, sI = (math.cos(w * D2R), math.sin(w * D2R), math.cos(Om * D2R), math.sin(Om * D2R),
                              math.cos(I * D2R), math.sin(I * D2R))
    x = (cw * cO - sw * sO * cI) * xp + (-sw * cO - cw * sO * cI) * yp
    y = (cw * sO + sw * cO * cI) * xp + (-sw * sO + cw * cO * cI) * yp
    z = (sw * sI) * xp + (cw * sI) * yp
    return x, y, z


def geocentric(name, jd):
    """Geocentric RA, Dec (deg, equinox of date), distance (AU), Sun distance (AU)."""
    T = (jd - 2451545.0) / 36525.0
    ex, ey, ez = heliocentric("earth", T)
    if name == "sun":
        x, y, z, r = -ex, -ey, -ez, 0.0
    else:
        px, py, pz = heliocentric(name, T)
        r = math.sqrt(px * px + py * py + pz * pz); x, y, z = px - ex, py - ey, pz - ez
    d = math.sqrt(x * x + y * y + z * z)
    lon = (math.atan2(y, x) / D2R + 1.396971 * T) % 360          # general precession in longitude
    lat = math.asin(z / d) / D2R
    eps = 23.4392911 - 0.0130042 * T
    ra, dec = me.ecl_to_eq(lon, lat, eps)
    return ra, dec, d, r


def magnitude(name, r, d, i):
    k = 5 * math.log10(r * d)
    if name == "venus": return -4.384 + k - 1.044e-3 * i + 3.687e-4 * i**2 - 2.814e-6 * i**3 + 8.938e-9 * i**4
    if name == "jupiter": return -9.395 + k + 3.7e-4 * i + 6.16e-4 * i**2
    if name == "mars": return -1.601 + k + 0.02267 * i - 0.0001302 * i**2
    if name == "saturn": return -8.914 + k + 0.13 + 0.026 * i          # rings near edge-on 2025-27
    if name == "uranus": return -7.11 + k + 0.0005 * i
    if name == "neptune": return -7.00 + k
    if name == "mercury":
        return -0.613 + k + 6.328e-2 * i - 1.6336e-3 * i**2 + 3.3644e-5 * i**3 - 3.4265e-7 * i**4 + 1.6893e-9 * i**5
    return float("nan")


def separation(ra1, d1, ra2, d2):
    c = math.sin(d1 * D2R) * math.sin(d2 * D2R) + math.cos(d1 * D2R) * math.cos(d2 * D2R) * math.cos((ra1 - ra2) * D2R)
    return math.acos(max(-1.0, min(1.0, c))) / D2R


def body(name, t, lat=LAT, lon=LON):
    """Topocentric (Moon) / geocentric (planets: parallax < 1") position at UTC datetime t.
    Returns ra_h, dec, alt, az, lst_h, elong (deg from the Sun), mag, diam_arcsec, illum, track."""
    name = name.lower()
    jd = me.jd_from_utc(t)
    sra, sdec, _, _ = geocentric("sun", jd)
    if name.startswith("radec:"):
        # fixed J2000 target, precessed to date (Meeus 21.1, low-precision annual rates: < 1' for decades)
        ra0, dec0 = [float(v) for v in name[6:].split(",")]
        yrs = (jd - 2451545.0) / 365.25
        a = ra0 * 15
        ra = a + (3.075 + 1.336 * math.sin(math.radians(a)) * math.tan(math.radians(dec0))) * 15 / 3600 * yrs
        dec = dec0 + 20.04 * math.cos(math.radians(a)) / 3600 * yrs
        lst = (me.gmst_deg(jd) + lon) % 360
        alt, az = me.altaz(ra, dec, lst, lat)
        return dict(name=name, ra_h=(ra % 360) / 15, dec=dec, alt=alt, az=az, lst_h=lst / 15,
                    elong=separation(ra, dec, sra, sdec), mag=float("nan"), diam_arcsec=0.0, illum=1.0, track="Sidereal")
    if name == "moon":
        m = me.moon(t, lat, lon)
        return dict(name=name, ra_h=m["ra_h"], dec=m["dec"], alt=m["alt"], az=m["az"], lst_h=m["lst_h"],
                    elong=separation(m["ra_h"] * 15, m["dec"], sra, sdec), mag=-12.0, diam_arcsec=m["diam_arcmin"] * 60,
                    illum=m["illum"], track="Lunar")
    ra, dec, d, r = geocentric(name, jd)
    lst = (me.gmst_deg(jd) + lon) % 360
    alt, az = me.altaz(ra, dec, lst, lat)
    if name == "sun":
        return dict(name=name, ra_h=ra / 15, dec=dec, alt=alt, az=az, lst_h=lst / 15, elong=0.0, mag=-26.7,
                    diam_arcsec=1919.0 / d, illum=1.0, track="Solar")
    ci = (r * r + d * d - 1) / (2 * r * d); i = math.acos(max(-1.0, min(1.0, ci))) / D2R
    return dict(name=name, ra_h=ra / 15, dec=dec, alt=alt, az=az, lst_h=lst / 15, elong=separation(ra, dec, sra, sdec),
                mag=magnitude(name, r, d, i), diam_arcsec=DIAM_1AU[name] / d, illum=(1 + math.cos(i * D2R)) / 2,
                dist_au=d, track="Sidereal")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--body", default="saturn", choices=BODIES)
    ap.add_argument("--lat", type=float, default=LAT); ap.add_argument("--lon", type=float, default=LON)
    ap.add_argument("--utc", default=None, help="ISO time, default now")
    a = ap.parse_args()
    t = dt.datetime.fromisoformat(a.utc).replace(tzinfo=dt.timezone.utc) if a.utc else dt.datetime.now(dt.timezone.utc)
    b = body(a.body, t, a.lat, a.lon); s = body("sun", t, a.lat, a.lon)
    print("UTC %s  LST %.4f h" % (t.strftime("%Y-%m-%d %H:%M:%S"), b["lst_h"]))
    print("%s: RA %.4f h  Dec %+.3f  alt %.2f  az %.2f  mag %+.1f  diam %.1f\"  illum %.0f%%  %.1f deg from the Sun (Sun alt %.1f)" % (
        a.body, b["ra_h"], b["dec"], b["alt"], b["az"], b["mag"], b["diam_arcsec"], 100 * b["illum"], b["elong"], s["alt"]))
