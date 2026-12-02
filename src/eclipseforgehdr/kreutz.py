"""THE KREUTZ SUNGRAZERS' PATH ON THE SKY (lab, 2026-11-29).

Most comets seen close to the Sun belong to one family, the Kreutz group:
pieces of one parent comet, all on nearly the same orbit, each arriving at
its own time. The small ones are found in coronagraph pictures hours before
they reach the Sun and mostly get neither an orbit nor a designation, so no
orbit file holds them. What can be said without one: at a given date the
family's orbit is a narrow fan of curves on the sky, running into the Sun,
and a comet of the family is somewhere on it -- where, depends only on how
long it has until perihelion.

This module computes that fan for the eclipse's date and says how far a
picture's fuzzy patch lies from it. comets.py uses the answer for a name of
last resort: a patch the user confirmed as a comet, on the path and without
a known or typed name, is called "Kreutz sungrazer".

THE ORBITS. MEMBERS holds six comets of the family with a computed orbit,
one or two for each of its branches (the branches differ mainly in the
direction of the node, from 326 through 0 to 8 degrees). Elements: JPL
Small-Body Database, equinox J2000, read 2026-11-29. Each is taken as a
parabola: the published eccentricities are 0.9999, and within days of
perihelion the difference does not show. Between two members next to each
other in node, FILL orbits with elements in between are added (family): the
small comets fill the space between the branches.

THE CURVE (track). For times from DAYS before perihelion up to perihelion:
place on the parabola, seen from the Earth's place at the eclipse (skyview's
planetary elements), as an offset from the Sun in degrees east and north
(J2000, the directions the catalogue solution gives a picture). Only the way
in: a small sungrazer does not come out again, and one that does is a great
comet with a name of its own. The Earth moves a degree a day, so the curve
of one date is not the curve of another; within half a day it shifts by 0.01
to 0.04 degrees at 2.5 degrees from the Sun (measured), which is why a date
without a time of day is enough.

CHECKED against a published ephemeris of C/2011 W3 (JPL, geocentric, three
times from 3.5 days to 12 hours before perihelion): the curve passes within
0.001 to 0.005 degrees of the ephemeris places; with the light's travel time
taken into account the places themselves agree to 0.001 to 0.006 degrees.
The light's travel time (8 minutes, 0.02 degrees along the curve) is left
out here: it moves a comet along the curve, not off it.

THE TOLERANCE. A patch is "on the path" when it lies within
max(TOL_DEG, TOL_FRAC * its distance from the Sun) of a curve of the family.
Neighbouring curves of the family are 0.07 to 0.19 degrees apart from 1 to 12
degrees from the Sun, so the fan has no gaps at this tolerance. Measured on
the one eclipse comet at hand (2024-04-08, 2.5 degrees from the Sun): 0.03
degrees from the curve of C/1963 R1, 0.12 from that of C/1843 D1, 0.6 to 0.9
from the four members with a node below 350 degrees.

WHAT IT IS NOT. Not a proof of membership: a place on the path is what one
picture can show; the motion along it, which would settle it, is not in one
stack. The path covers 13 % of the sky from 0.7 to 2 degrees around the Sun,
8 % from 2 to 5 and 6 % from 5 to 10 (random places, eclipse of 2024-04-08),
so a patch that is no comet lies on it by chance about one time in twelve.
That is why the path names a comet only after the user has confirmed it.
"""
import math

import numpy as np

K_GAUSS = 0.01720209895                 # Gaussian gravitational constant (au^1.5 / day)
DAYS = 4.0                              # the curve starts this long before perihelion
STEP_H = 0.25                           # step along the curve (hours); distances are taken to the segments
TOL_DEG = 0.15                          # on the path: within this of a curve of the family ...
TOL_FRAC = 0.05                         # ... or this share of the patch's distance from the Sun
FILL = 4                                # orbits filled in between two members next to each other in node
R_SUN_AU = 0.0046505                    # the Sun's radius in au

# designation, q (au), argument of perihelion, node, inclination (deg, J2000);
# sorted by node, running from 326 through 0 to 8 degrees
MEMBERS = [
    ("C/2011 W3", 0.005554, 53.5092, 326.3691, 134.3558),
    ("C/1970 K1", 0.008844, 61.1029, 336.8197, 138.9522),
    ("C/1965 S1", 0.007786, 69.0486, 346.9947, 141.8642),
    ("C/1882 R1", 0.007750, 69.5843, 347.6563, 142.0112),
    ("C/1843 D1", 0.005527, 82.6390, 3.5272, 144.3548),
    ("C/1963 R1", 0.005021, 86.2309, 8.0519, 144.5948),
]


def _parabola(q, w, node, inc, dt_days):
    """Heliocentric ecliptic position (au) on a parabolic orbit, dt_days from
    perihelion (negative: before). Barker's equation, solved in closed form."""
    W = 3.0 * K_GAUSS / math.sqrt(2.0) * dt_days / q ** 1.5
    Y = (W / 2.0 + math.sqrt(W * W / 4.0 + 1.0)) ** (1.0 / 3.0)     # the root is > |W/2|: always positive
    s = Y - 1.0 / Y                      # tan(true anomaly / 2)
    nu, r = 2.0 * math.atan(s), q * (1.0 + s * s)
    u, O, i = math.radians(w) + nu, math.radians(node), math.radians(inc)
    return np.array([r * (math.cos(O) * math.cos(u) - math.sin(O) * math.sin(u) * math.cos(i)),
                     r * (math.sin(O) * math.cos(u) + math.cos(O) * math.sin(u) * math.cos(i)),
                     r * math.sin(u) * math.sin(i)])


def track(JD, member, days=DAYS, step_h=STEP_H):
    """One member's curve at JD: array of rows (hours from perihelion,
    east_deg, north_deg from the Sun, distance from the Sun in au)."""
    from . import skyview as _sv
    e = np.asarray(_sv._helio("Earth", JD), float)
    ra0, de0 = _sv._radec(-e)
    _, q, w, node, inc = member
    rows = []
    for h in np.arange(-days * 24.0, 1e-9, step_h):
        p = _parabola(q, w, node, inc, h / 24.0)
        ra, de = _sv._radec(p - e)
        rows.append((h, ((ra - ra0 + 180.0) % 360.0 - 180.0) * math.cos(math.radians(de0)), de - de0,
                     float(np.linalg.norm(p))))
    return np.asarray(rows, float)


def _to_track(tr, east, north):
    """Nearest point of a curve (its segments) to (east, north): distance in
    degrees, hours from perihelion and au from the Sun there."""
    a, b = tr[:-1, 1:3], tr[1:, 1:3]
    d = b - a
    p = np.array([east, north], float)
    L2 = np.maximum((d * d).sum(1), 1e-18)
    t = np.clip(((p - a) * d).sum(1) / L2, 0.0, 1.0)
    c = a + d * t[:, None]
    dist = np.hypot(*(p - c).T)
    k = int(np.argmin(dist))
    return (float(dist[k]), float(tr[k, 0] + t[k] * (tr[k + 1, 0] - tr[k, 0])),
            float(tr[k, 3] + t[k] * (tr[k + 1, 3] - tr[k, 3])))


def family(steps=FILL):
    """The members and, between each two next to each other in node, steps
    orbits with elements in between: (name or None, q, w, node, inc)."""
    out = []
    for a, b in zip(MEMBERS[:-1], MEMBERS[1:]):
        out.append(a)
        dn = (b[3] - a[3] + 180.0) % 360.0 - 180.0
        for k in range(1, steps + 1):
            t = k / (steps + 1.0)
            out.append((None, a[1] + t * (b[1] - a[1]), a[2] + t * (b[2] - a[2]),
                        (a[3] + t * dn) % 360.0, a[4] + t * (b[4] - a[4])))
    out.append(MEMBERS[-1])
    return out


def nearest(JD, east_deg, north_deg):
    """Where (east_deg, north_deg from the Sun) lies against the group's path
    at JD: dict(on_path, off_deg, tol_deg, orbit, orbit_off_deg, hours,
    r_sun). off_deg: to the nearest curve of the family (members and the
    orbits between them); orbit, orbit_off_deg: the member whose own curve
    passes closest; hours: from perihelion at that curve's nearest point
    (negative: before); r_sun: solar radii from the Sun's centre there.
    None if the place cannot be computed."""
    try:
        res = [(_to_track(track(JD, m), east_deg, north_deg), m) for m in family()]
    except Exception:
        return None
    off = min(r[0][0] for r in res)
    (m_off, hours, r_au), m = min((r for r in res if r[1][0]), key=lambda r: r[0][0])
    tol = max(TOL_DEG, TOL_FRAC * math.hypot(east_deg, north_deg))
    return dict(on_path=bool(off <= tol), off_deg=round(off, 3), tol_deg=round(tol, 3),
                orbit=m[0], orbit_off_deg=round(m_off, 3), hours=round(hours, 1),
                r_sun=round(r_au / R_SUN_AU, 1))


def path_for(JD, east_deg, north_deg):
    """The curve of the family that passes closest to (east_deg, north_deg):
    array of rows (hours from perihelion, east_deg, north_deg, au from the
    Sun), in the order of time; None if it cannot be computed. For drawing
    the path through a confirmed comet's surroundings."""
    try:
        trs = [track(JD, m) for m in family()]
    except Exception:
        return None
    return min(trs, key=lambda tr: _to_track(tr, east_deg, north_deg)[0])
