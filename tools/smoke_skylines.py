"""Smoke test of the sky's map in a picture (extras._sky_map), which the
Sky & Sun overlay draws its sky lines through: the coordinate grid, the
constellation figures, the ecliptic and a comet family's path.

  * with enough matched stars the map is fitted to them and gives their
    places back; with few it is the stored solution about the Moon's centre;
    without a solved match there is none;
  * a picture enlarged, turned and cropped carries the map along: a star's
    place through the map stays on the star;
  * a great circle is a straight line in the picture;
  * the overlay's three sky lines are off unless asked for.

Run:  python tools/smoke_skylines.py
"""
import math
import os
import sys

import numpy as np

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from eclipseforgehdr import extras as EX  # noqa: E402
from eclipseforgehdr import starcat as SC  # noqa: E402

RA0, DE0 = 17.6, 7.5                    # the Sun
SCALE = 7.5                             # arc seconds a pixel
NORTH, EAST = 6.0, 276.0                # degrees clockwise from up
SUN = (3197.0, 1369.0)                  # the Sun in the picture ...
MOON = (3187.0, 1370.0)                 # ... and the Moon's centre, 10 px from it (made up)


def picture_place(ra, de):
    xi, eta, _ = SC._gnomonic(np.atleast_1d(np.asarray(ra, float)), np.atleast_1d(np.asarray(de, float)), RA0, DE0)
    tn, te, kk = math.radians(NORTH), math.radians(EAST), SCALE / 3600.0
    A = np.array([[math.sin(te), -math.cos(te)], [math.sin(tn), -math.cos(tn)]])
    d = np.linalg.solve(A, np.vstack([xi, eta]) / kk)
    return SUN[0] + d[0], SUN[1] + d[1]


def stars(n, rng):
    ra, de = RA0 + rng.uniform(-5, 5, n), DE0 + rng.uniform(-3.5, 3.5, n)
    x, y = picture_place(ra, de)
    return dict(stars=[dict(x=float(a + rng.normal(0, 1.0)), y=float(b + rng.normal(0, 1.0)), **{"class": "star"},
                            catalogue=dict(ra=float(r), dec=float(d_), name="s%d" % i))
                       for i, (a, b, r, d_) in enumerate(zip(x, y, ra, de))])


def main():
    rng = np.random.default_rng(3)
    cat = dict(status="solved", sun_ra=RA0, sun_dec=DE0, arcsec_per_px=SCALE, north_deg_cw_from_up=NORTH,
               east_deg_cw_from_up=EAST)
    geo = dict(cx=MOON[0], cy=MOON[1], R=130.0)
    sj = stars(40, rng)
    sj["stars"][0]["x"] += 300.0                             # one wrong match: left out of the second fit
    m = EX._sky_map(sj, cat, geo, 1.0)
    assert m["how"] == "stars" and m["deg"] == 1 and m["n"] == 39, m      # a straight lens: no third order; the wrong match out
    # a lens that bends: 1.5e-9 px^-2 barrel distortion about the picture's middle, 60 stars
    sjd = stars(60, rng)
    for q in sjd["stars"]:
        dx, dy = q["x"] - 2676.0, q["y"] - 1850.0
        f_ = 1.0 - 1.5e-9 * (dx * dx + dy * dy)
        q["x"], q["y"] = 2676.0 + dx * f_, 1850.0 + dy * f_
    md = EX._sky_map(sjd, cat, geo, 1.0)
    rd = np.array([q["catalogue"]["ra"] for q in sjd["stars"]]); dd = np.array([q["catalogue"]["dec"] for q in sjd["stars"]])
    xd, yd, _ = EX._sky_xy(dict(skymap=md), rd, dd)
    resd = float(np.median(np.hypot(xd - np.array([q["x"] for q in sjd["stars"]]), yd - np.array([q["y"] for q in sjd["stars"]]))))
    assert md["deg"] == 3 and resd < 1.5, resd                 # the distortion is held (a straight map: several px)
    assert abs(m["ax"][0] - SUN[0]) < 1.5 and abs(m["ay"][0] - SUN[1]) < 1.5, m      # the Sun, not the Moon's centre
    ra = np.array([q["catalogue"]["ra"] for q in sj["stars"][1:]])
    de = np.array([q["catalogue"]["dec"] for q in sj["stars"][1:]])
    tx, ty = picture_place(ra, de)
    x, y, ok = EX._sky_xy(dict(skymap=m), ra, de)
    off = float(np.hypot(x - tx, y - ty).max())
    assert ok.all() and off < 2.0, off
    few = EX._sky_map(dict(stars=sj["stars"][1:6]), cat, geo, 1.0)
    assert few["how"] == "solution" and abs(few["ax"][0] - MOON[0]) < 1e-6, few
    x5, y5, _ = EX._sky_xy(dict(skymap=few), ra, de)
    off5 = float(np.hypot(x5 - tx, y5 - ty).max())
    assert 5.0 < off5 < 15.0, off5                           # the 10 px between Sun and Moon, nothing more
    assert EX._sky_map(sj, dict(cat, status="failed"), geo, 1.0) is None
    # enlarged, turned, cropped: the map stays on the stars
    ctx = dict(cx=MOON[0], cy=MOON[1], R=130.0, Rm=130.0, Rs=128.0, scale=1.0, skymap=m, solved=True, cat=cat,
               o=dict(zero_cw=0.0), north_solar_cw=350.0, north_cel_cw=NORTH,
               stars=[dict(x=float(a), y=float(b), name="s%d" % (i + 1)) for i, (a, b) in enumerate(zip(tx, ty))])
    c2 = EX._scale_ctx(ctx, 0.5)
    rgb = np.zeros((1850, 2676, 3), np.float32)
    worst = 0.0
    for turn, frame in (("none", "as"), ("celestial", "1:1"), ("cw90", "as"), ("r180", "4:5")):
        _, c3 = EX.reframe(rgb, c2, turn, frame)
        assert len(c3["stars"]) >= 5, (turn, frame)
        for st in c3["stars"]:
            k = int(st["name"][1:]) - 1
            x, y, _ = EX._sky_xy(c3, ra[k], de[k])
            worst = max(worst, math.hypot(x[0] - st["x"], y[0] - st["y"]))
    assert worst < 1.5, worst
    # a great circle (a meridian) is a straight line in the picture
    x, y, _ = EX._sky_xy(dict(skymap=m), np.full(9, RA0 + 3.0), np.linspace(DE0 - 4, DE0 + 4, 9))
    bend = float(np.abs((x - x[0]) * (y[-1] - y[0]) - (y - y[0]) * (x[-1] - x[0])).max() / math.hypot(x[-1] - x[0], y[-1] - y[0]))
    assert bend < 0.01, bend
    opt = {o["id"]: o for o in next(c for c in EX.CATALOGUE if c["id"] == "overlay")["options"]}
    assert all(opt[k]["default"] is False and opt[k].get("adv") for k in ("ecliptic", "constlines", "grid"))
    assert opt["cometpath"]["default"] is True
    print(f"fitted on {m['n']} of 40 stars: places within {off:.1f} px; with 5 stars the stored solution, {off5:.1f} px off "
          f"(Sun and Moon 10 px apart); enlarged, turned, cropped: within {worst:.2f} px; a meridian bends {bend:.4f} px")
    print("smoke_skylines: ok")


if __name__ == "__main__":
    main()
