"""PLANETS IN THE FRAME (lab, 2026-11-28).

A planet near the Sun is a bright point the star catalogue does not hold, so
the star search finds it and leaves it unnamed. Its place is computed
(skyview.planets) and carried into the picture with the star solution's scale
and directions. It is named only where the star search found a signal at that
place -- the same rule as for a star: nothing is marked that is not in the
picture.

The place is good to the star solution's own fit: on a 120 mm stack a
catalogue star 4.3 deg from the Sun fell 16 px from its computed place (the
lens is not modelled, and the Sun's computed place is good to 0.01 deg). The
search radius therefore grows with the distance from the Sun.

in_frame(wd, folder) returns [] without a catalogue solution or a time.
"""
import json
import math
import os

TOL_PX = 8.0                 # search radius at the Sun ...
TOL_FRAC = 0.008             # ... plus this share of the distance from it


def to_picture(cat, cy, cx, ra0, de0, ra, de):
    """(x, y, separation deg) of sky position (ra, de) in the picture, about the
    Sun at (ra0, de0) standing at (cy, cx): tangent plane, then the star
    solution's scale and its north and east directions."""
    a = math.radians(ra - ra0)
    d, d0 = math.radians(de), math.radians(de0)
    cosc = math.sin(d0) * math.sin(d) + math.cos(d0) * math.cos(d) * math.cos(a)
    if cosc <= 0.2:
        return None
    xi = math.cos(d) * math.sin(a) / cosc
    eta = (math.cos(d0) * math.sin(d) - math.sin(d0) * math.cos(d) * math.cos(a)) / cosc
    tn = math.radians(float(cat["north_deg_cw_from_up"]))
    te = math.radians(float(cat["east_deg_cw_from_up"]))
    k = math.degrees(1.0) * 3600.0 / float(cat["arcsec_per_px"])
    return (cx + k * (xi * math.sin(te) + eta * math.sin(tn)),
            cy + k * (-xi * math.cos(te) - eta * math.cos(tn)),
            math.degrees(math.acos(max(-1.0, min(1.0, cosc)))))


def in_frame(wd, folder=None):
    """Planets standing in the picture with a signal at their computed place:
    [dict(name, x, y, mag, sep_deg, r, z, miss_px)], full-resolution pixels."""
    try:
        sj = json.load(open(os.path.join(wd, "stars.json")))
        cat = sj.get("catalogue") or {}
        if cat.get("status") != "solved":
            return []
        cy, cx, R = (float(v) for v in sj["moon"])
        H, W = (int(v) for v in sj["shape"])
        from . import polarmap as _pm, skyview as _sv, starcat as _sc
        JD = _pm._time_jd(wd, folder or os.path.dirname(os.path.abspath(wd)))
        if JD is None:
            return []
        ra0, de0 = _sc.sun_j2000(JD)
        dets = [c for c in sj.get("stars", []) if c.get("class") != "artefact"]
        out = []
        for p in _sv.planets(JD):
            q = to_picture(cat, cy, cx, ra0, de0, float(p["ra"]), float(p["dec"]))
            if q is None:
                continue
            x, y, sep = q
            if not (0 <= x < W and 0 <= y < H):
                continue
            tol = TOL_PX + TOL_FRAC * math.hypot(x - cx, y - cy)
            best = None
            for c in dets:
                dd = math.hypot(float(c["x"]) - x, float(c["y"]) - y)
                if dd <= tol and (best is None or float(c.get("z") or 0) > float(best[1].get("z") or 0)):
                    best = (dd, c)
            if best is None:
                continue
            c = best[1]
            out.append(dict(name=str(p["name"]), x=float(c["x"]), y=float(c["y"]), mag=float(p["mag"]),
                            sep_deg=round(sep, 3), r=round(math.hypot(float(c["x"]) - cx, float(c["y"]) - cy) / R, 2),
                            z=float(c.get("z") or 0.0), miss_px=round(best[0], 1)))
        return out
    except Exception:
        return []
