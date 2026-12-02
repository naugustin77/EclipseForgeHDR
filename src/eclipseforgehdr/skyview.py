"""THE SKY AT TOTALITY (lab, 2026-11-24): where the planets and the brightest
stars stood round the eclipsed Sun, for the statistics card.

Planets: the Keplerian elements for approximate positions (E. M. Standish,
JPL Solar System Dynamics, "Approximate Positions of the Planets", table for
1800-2050), heliocentric ecliptic J2000, minus the Earth-Moon barycentre, to
equatorial J2000. Good to a few arc minutes for these dates, which is far
finer than a drawing of half the sky needs. Light time, nutation and
aberration are left out (under 1 arc minute). Brightness: the standard
magnitude formulae (Meeus, Astronomical Algorithms ch. 41); Saturn without
its rings, so it reads up to a magnitude too faint.

Stars: 48 of the brightest by name, J2000 (Hipparcos / Bright Star Catalogue),
and for the background every star of the whole sky to V 5.5 (sky_stars.npz:
2848 stars from the Hipparcos Main Catalogue, ESA 1997, CDS I/239, moved from
epoch J1991.25 to J2000 with their proper motion; built by
tools/build_sky_stars.py). The app's own catalogue (starcat) only covers the
band of sky where eclipses happen, so it cannot fill a view of half the sky.

Constellation lines: the app's own figures (tools/constellation_figures.txt,
which stars are joined), with the star positions from the Bright Star
Catalogue (5th revised ed., 1991, J2000): constellation_lines.json, built by
tools/build_constellation_lines.py.

Altitude and azimuth through starcat.altaz_of_date_j2000 (precession applied),
the same routine the star match uses.
"""
import math
import os

import numpy as np

from . import starcat as SCAT

D2R = math.pi / 180.0
EPS_J2000 = 23.43928 * D2R

# a (au), e, I (deg), L (deg), long. of perihelion (deg), long. of node (deg);
# then their rates per Julian century
ELEMENTS = {
    "Mercury": ((0.38709927, 0.20563593, 7.00497902, 252.25032350, 77.45779628, 48.33076593),
                (0.00000037, 0.00001906, -0.00594749, 149472.67411175, 0.16047689, -0.12534081)),
    "Venus": ((0.72333566, 0.00677672, 3.39467605, 181.97909950, 131.60246718, 76.67984255),
              (0.00000390, -0.00004107, -0.00078890, 58517.81538729, 0.00268329, -0.27769418)),
    "Earth": ((1.00000261, 0.01671123, -0.00001531, 100.46457166, 102.93768193, 0.0),
              (0.00000562, -0.00004392, -0.01294668, 35999.37244981, 0.32327364, 0.0)),
    "Mars": ((1.52371034, 0.09339410, 1.84969142, -4.55343205, -23.94362959, 49.55953891),
             (0.00001847, 0.00007882, -0.00813131, 19140.30268499, 0.44441088, -0.29257343)),
    "Jupiter": ((5.20288700, 0.04838624, 1.30439695, 34.39644051, 14.72847983, 100.47390909),
                (-0.00011607, -0.00013253, -0.00183714, 3034.74612775, 0.21252668, 0.20469106)),
    "Saturn": ((9.53667594, 0.05386179, 2.48599187, 49.95424423, 92.59887831, 113.66242448),
               (-0.00125060, -0.00050991, 0.00193609, 1222.49362201, -0.41897216, -0.28867794)),
}
PLANETS = ("Mercury", "Venus", "Mars", "Jupiter", "Saturn")

# name, RA, Dec (deg, J2000), V magnitude
BRIGHT_STARS = [
    ("Sirius", 101.287, -16.716, -1.46), ("Canopus", 95.988, -52.696, -0.74),
    ("Alpha Centauri", 219.902, -60.834, -0.27), ("Arcturus", 213.915, 19.182, -0.05),
    ("Vega", 279.235, 38.784, 0.03), ("Capella", 79.172, 45.998, 0.08), ("Rigel", 78.634, -8.202, 0.13),
    ("Procyon", 114.825, 5.225, 0.34), ("Betelgeuse", 88.793, 7.407, 0.42), ("Achernar", 24.429, -57.237, 0.46),
    ("Hadar", 210.956, -60.373, 0.61), ("Altair", 297.696, 8.868, 0.76), ("Acrux", 186.650, -63.099, 0.76),
    ("Aldebaran", 68.980, 16.509, 0.86), ("Antares", 247.352, -26.432, 0.96), ("Spica", 201.298, -11.161, 0.97),
    ("Pollux", 116.329, 28.026, 1.14), ("Fomalhaut", 344.413, -29.622, 1.16), ("Deneb", 310.358, 45.280, 1.25),
    ("Mimosa", 191.930, -59.689, 1.25), ("Regulus", 152.093, 11.967, 1.35), ("Adhara", 104.656, -28.972, 1.50),
    ("Castor", 113.650, 31.888, 1.58), ("Shaula", 263.402, -37.104, 1.62), ("Gacrux", 187.791, -57.113, 1.63),
    ("Bellatrix", 81.283, 6.350, 1.64), ("Elnath", 81.573, 28.608, 1.65), ("Miaplacidus", 138.300, -69.717, 1.67),
    ("Alnilam", 84.053, -1.202, 1.69), ("Alnair", 332.058, -46.961, 1.74), ("Alnitak", 85.190, -1.943, 1.77),
    ("Alioth", 193.507, 55.960, 1.77), ("Dubhe", 165.932, 61.751, 1.79), ("Mirfak", 51.081, 49.861, 1.79),
    ("Wezen", 107.098, -26.393, 1.84), ("Kaus Australis", 276.043, -34.385, 1.85), ("Avior", 125.628, -59.510, 1.86),
    ("Alkaid", 206.885, 49.313, 1.86), ("Sargas", 264.330, -42.998, 1.87), ("Menkalinan", 89.882, 44.947, 1.90),
    ("Atria", 252.166, -69.028, 1.92), ("Alhena", 99.428, 16.399, 1.93), ("Peacock", 306.412, -56.735, 1.94),
    ("Polaris", 37.954, 89.264, 1.98), ("Mirzam", 95.675, -17.956, 1.98), ("Alphard", 141.897, -8.659, 1.98),
    ("Hamal", 31.793, 23.462, 2.00), ("Algieba", 154.993, 19.842, 2.08), ("Denebola", 177.265, 14.572, 2.14),
]
LABEL_MAG = 1.5              # stars brighter than this are named in the drawing
FIELD_REACH = 110.0          # background stars: this far from the Sun (deg)
_FIELD = None
_LINES = None


CON_NAMES = {'And': 'Andromeda', 'Ant': 'Antlia', 'Aps': 'Apus', 'Aqr': 'Aquarius', 'Aql': 'Aquila', 'Ara': 'Ara', 'Ari': 'Aries', 'Aur': 'Auriga', 'Boo': 'Boötes', 'Cae': 'Caelum', 'Cam': 'Camelopardalis', 'Cnc': 'Cancer', 'CVn': 'Canes Venatici', 'CMa': 'Canis Major', 'CMi': 'Canis Minor', 'Cap': 'Capricornus', 'Car': 'Carina', 'Cas': 'Cassiopeia', 'Cen': 'Centaurus', 'Cep': 'Cepheus', 'Cet': 'Cetus', 'Cha': 'Chamaeleon', 'Cir': 'Circinus', 'Col': 'Columba', 'Com': 'Coma Berenices', 'CrA': 'Corona Australis', 'CrB': 'Corona Borealis', 'Crv': 'Corvus', 'Crt': 'Crater', 'Cru': 'Crux', 'Cyg': 'Cygnus', 'Del': 'Delphinus', 'Dor': 'Dorado', 'Dra': 'Draco', 'Equ': 'Equuleus', 'Eri': 'Eridanus', 'For': 'Fornax', 'Gem': 'Gemini', 'Gru': 'Grus', 'Her': 'Hercules', 'Hor': 'Horologium', 'Hya': 'Hydra', 'Hyi': 'Hydrus', 'Ind': 'Indus', 'Lac': 'Lacerta', 'Leo': 'Leo', 'LMi': 'Leo Minor', 'Lep': 'Lepus', 'Lib': 'Libra', 'Lup': 'Lupus', 'Lyn': 'Lynx', 'Lyr': 'Lyra', 'Men': 'Mensa', 'Mic': 'Microscopium', 'Mon': 'Monoceros', 'Mus': 'Musca', 'Nor': 'Norma', 'Oct': 'Octans', 'Oph': 'Ophiuchus', 'Ori': 'Orion', 'Pav': 'Pavo', 'Peg': 'Pegasus', 'Per': 'Perseus', 'Phe': 'Phoenix', 'Pic': 'Pictor', 'Psc': 'Pisces', 'PsA': 'Piscis Austrinus', 'Pup': 'Puppis', 'Pyx': 'Pyxis', 'Ret': 'Reticulum', 'Sge': 'Sagitta', 'Sgr': 'Sagittarius', 'Sco': 'Scorpius', 'Scl': 'Sculptor', 'Sct': 'Scutum', 'Ser': 'Serpens', 'Sex': 'Sextans', 'Tau': 'Taurus', 'Tel': 'Telescopium', 'Tri': 'Triangulum', 'TrA': 'Triangulum Australe', 'Tuc': 'Tucana', 'UMa': 'Ursa Major', 'UMi': 'Ursa Minor', 'Vel': 'Vela', 'Vir': 'Virgo', 'Vol': 'Volans', 'Vul': 'Vulpecula'}
_CENTRES = None


def constellation_centres():
    """{abbreviation: (ra, dec)} of every constellation figure: the middle of
    its stars (the mean of their directions), where its name is written."""
    global _CENTRES
    if _CENTRES is None:
        _CENTRES = {}
        try:
            import json
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "constellation_lines.json"), encoding="utf-8") as f:
                segs = json.load(f)["segments"]
            pts = {}
            for c, r1, d1, r2, d2 in segs:
                pts.setdefault(c, set()).update({(r1, d1), (r2, d2)})
            for c, ps in pts.items():
                v = np.zeros(3)
                for ra, de in ps:
                    v += (math.cos(de * D2R) * math.cos(ra * D2R), math.cos(de * D2R) * math.sin(ra * D2R), math.sin(de * D2R))
                n = np.linalg.norm(v)
                if n > 0:
                    _CENTRES[c] = (math.degrees(math.atan2(v[1], v[0])) % 360.0, math.degrees(math.asin(v[2] / n)))
        except Exception:
            _CENTRES = {}
    return _CENTRES


def constellation_segments():
    """(ra1, dec1, ra2, dec2) arrays of the constellation lines, J2000 (deg).
    Empty when the file is missing."""
    global _LINES
    if _LINES is None:
        try:
            import json
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "constellation_lines.json"), encoding="utf-8") as f:
                a = np.array([r[1:5] for r in json.load(f)["segments"]], np.float64)
            _LINES = tuple(a[:, k] for k in range(4))
        except Exception:
            _LINES = tuple(np.zeros(0) for _ in range(4))
    return _LINES


def field_stars():
    """(ra, dec, mag) arrays of the background stars (whole sky to V 5.5),
    without the ones BRIGHT_STARS already holds. Empty when the file is missing."""
    global _FIELD
    if _FIELD is None:
        try:
            z = np.load(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sky_stars.npz"))
            ra, de, mg = (np.asarray(z[k], np.float64) for k in ("ra", "dec", "mag"))
            keep = np.ones(len(ra), bool)
            for _, bra, bde, _m in BRIGHT_STARS:        # the named ones (and their companions) are drawn from the list
                d = np.hypot((ra - bra + 180.0) % 360.0 - 180.0, de - bde) if abs(bde) > 85 else \
                    np.hypot(((ra - bra + 180.0) % 360.0 - 180.0) * math.cos(bde * D2R), de - bde)
                keep &= ~((d < 0.2) & (mg < 3.5))
            _FIELD = (ra[keep], de[keep], mg[keep])
        except Exception:
            _FIELD = (np.zeros(0), np.zeros(0), np.zeros(0))
    return _FIELD


def _helio(name, JD):
    """Heliocentric ecliptic J2000 position (au) of a planet (or "Earth")."""
    el, rt = ELEMENTS[name]
    T = (JD - 2451545.0) / 36525.0
    a, e, I, L, lp, ln = (el[k] + rt[k] * T for k in range(6))
    M = ((L - lp + 180.0) % 360.0 - 180.0) * D2R
    w, O, I = (lp - ln) * D2R, ln * D2R, I * D2R
    E = M + e * math.sin(M)
    for _ in range(12):
        E -= (E - e * math.sin(E) - M) / (1.0 - e * math.cos(E))
    xp, yp = a * (math.cos(E) - e), a * math.sqrt(1.0 - e * e) * math.sin(E)
    cw, sw, cO, sO, cI, sI = math.cos(w), math.sin(w), math.cos(O), math.sin(O), math.cos(I), math.sin(I)
    return np.array([(cw * cO - sw * sO * cI) * xp + (-sw * cO - cw * sO * cI) * yp,
                     (cw * sO + sw * cO * cI) * xp + (-sw * sO + cw * cO * cI) * yp,
                     (sw * sI) * xp + (cw * sI) * yp])


def _radec(v):
    """Ecliptic J2000 vector -> RA, Dec (deg, J2000)."""
    ce, se = math.cos(EPS_J2000), math.sin(EPS_J2000)
    x, y, z = v[0], v[1] * ce - v[2] * se, v[1] * se + v[2] * ce
    return math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.atan2(z, math.hypot(x, y)))


def _sep(ra1, de1, ra2, de2):
    a1, d1, a2, d2 = ra1 * D2R, de1 * D2R, ra2 * D2R, de2 * D2R
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def planets(JD):
    """[{name, ra, dec (J2000), mag, elong (deg from the Sun), east (bool)}]."""
    e = _helio("Earth", JD)
    sra, sde = _radec(-e)
    R = float(np.linalg.norm(e))
    out = []
    for nm in PLANETS:
        h = _helio(nm, JD)
        g = h - e
        r, dl = float(np.linalg.norm(h)), float(np.linalg.norm(g))
        ra, de = _radec(g)
        ci = max(-1.0, min(1.0, (r * r + dl * dl - R * R) / (2.0 * r * dl)))
        i = math.degrees(math.acos(ci))
        lg = 5.0 * math.log10(r * dl)
        mag = {"Mercury": -0.42 + lg + 0.0380 * i - 0.000273 * i * i + 0.000002 * i ** 3,
               "Venus": -4.40 + lg + 0.0009 * i + 0.000239 * i * i - 0.00000065 * i ** 3,
               "Mars": -1.52 + lg + 0.016 * i,
               "Jupiter": -9.40 + lg + 0.005 * i,
               "Saturn": -8.88 + lg + 0.044 * i}[nm]
        east = ((ra - sra + 540.0) % 360.0 - 180.0) > 0
        out.append(dict(name=nm, ra=ra, dec=de, mag=round(mag, 1), elong=_sep(ra, de, sra, sde), east=bool(east),
                        rough_mag=(nm == "Saturn")))
    return out


def sky(JD, lat, lon, reach_deg=75.0):
    """The sky round the Sun at JD (UT) from the site: the Sun, the planets
    and the bright stars within reach_deg of it and above the horizon, each
    with altitude, azimuth and its distance from the Sun."""
    sra, sde = SCAT.sun_j2000(JD)
    salt, saz = SCAT.altaz_of_date_j2000(sra, sde, JD, lat, lon)
    objs = []
    for p in planets(JD):
        alt, az = SCAT.altaz_of_date_j2000(p["ra"], p["dec"], JD, lat, lon)
        objs.append(dict(name=p["name"], kind="planet", mag=p["mag"], alt=alt, az=az,
                         sep=_sep(p["ra"], p["dec"], sra, sde), rough_mag=p["rough_mag"]))
    for nm, ra, de, mag in BRIGHT_STARS:
        alt, az = SCAT.altaz_of_date_j2000(ra, de, JD, lat, lon)
        objs.append(dict(name=nm, kind="star", mag=mag, alt=alt, az=az, sep=_sep(ra, de, sra, sde)))
    objs = [o for o in objs if o["alt"] > 0.5 and o["sep"] <= reach_deg]
    objs.sort(key=lambda o: o["mag"])
    # the background: [azimuth, altitude, magnitude] of every star to V 5.5 round the Sun
    field = []
    fra, fde, fmg = field_stars()
    if len(fra):
        a1, d1 = fra * D2R, fde * D2R
        c = np.sin(d1) * math.sin(sde * D2R) + np.cos(d1) * math.cos(sde * D2R) * np.cos(a1 - sra * D2R)
        for i in np.nonzero(c >= math.cos(FIELD_REACH * D2R))[0]:
            alt, az = SCAT.altaz_of_date_j2000(float(fra[i]), float(fde[i]), JD, lat, lon)
            if alt > 0.5:
                field.append([round(float(az), 2), round(float(alt), 2), round(float(fmg[i]), 1)])
    # the constellation lines round the Sun: [az1, alt1, az2, alt2]; ends a little
    # below the horizon are kept so the lines run down to it (the ground covers the rest)
    lines = []
    r1, d1, r2, d2 = constellation_segments()
    if len(r1):
        cr = math.cos(FIELD_REACH * D2R)
        def near(ra, de):
            return np.sin(de * D2R) * math.sin(sde * D2R) + np.cos(de * D2R) * math.cos(sde * D2R) * np.cos((ra - sra) * D2R) >= cr
        for i in np.nonzero(near(r1, d1) | near(r2, d2))[0]:
            al1, az1 = SCAT.altaz_of_date_j2000(float(r1[i]), float(d1[i]), JD, lat, lon)
            al2, az2 = SCAT.altaz_of_date_j2000(float(r2[i]), float(d2[i]), JD, lat, lon)
            if max(al1, al2) > 0.0 and min(al1, al2) > -25.0:
                lines.append([round(float(az1), 2), round(float(al1), 2), round(float(az2), 2), round(float(al2), 2)])
    # the constellations' names, at the middle of each figure near the Sun and above the ground
    cnames = []
    crr = math.cos(FIELD_REACH * D2R)
    for c, (ra, de) in constellation_centres().items():
        if math.sin(de * D2R) * math.sin(sde * D2R) + math.cos(de * D2R) * math.cos(sde * D2R) * math.cos((ra - sra) * D2R) < crr:
            continue
        al, az = SCAT.altaz_of_date_j2000(float(ra), float(de), JD, lat, lon)
        if al > 1.0:
            cnames.append([CON_NAMES.get(c, c), round(float(az), 2), round(float(al), 2)])
    # THE ECLIPTIC AND THE COORDINATE GRID (2026-12-01, the Statistics sky cards' switches):
    # polylines of [az, alt] within FIELD_REACH of the Sun, cut where they dip under the ground
    def poly(ras, des):
        out, cur = [], []
        cr = math.cos(FIELD_REACH * D2R)
        for ra, de in zip(ras, des):
            near_ = math.sin(de * D2R) * math.sin(sde * D2R) + math.cos(de * D2R) * math.cos(sde * D2R) * math.cos((ra - sra) * D2R) >= cr
            al, az = SCAT.altaz_of_date_j2000(float(ra), float(de), JD, lat, lon)
            if near_ and al > -25.0:
                cur.append([round(float(az), 2), round(float(al), 2)])
            elif len(cur) > 1:
                out.append(cur); cur = []
            else:
                cur = []
        if len(cur) > 1:
            out.append(cur)
        return out
    ce, se = math.cos(EPS_J2000), math.sin(EPS_J2000)
    lam = np.radians(np.arange(0.0, 361.0, 2.0))
    ecl = poly(np.degrees(np.arctan2(np.sin(lam) * ce, np.cos(lam))) % 360.0, np.degrees(np.arcsin(np.sin(lam) * se)))
    grid = []
    for de in range(-75, 76, 15):
        grid += [dict(k="dec", v=de, pts=q) for q in poly(np.arange(0.0, 361.0, 3.0), np.full(121, float(de)))]
    for h in range(0, 24, 2):
        grid += [dict(k="ra", v=h, pts=q) for q in poly(np.full(61, h * 15.0), np.linspace(-87.0, 87.0, 61))]
    return dict(sun=dict(alt=salt, az=saz), objects=objs, stars=field, lines=lines, ecliptic=ecl, grid=grid, con_names=cnames)
