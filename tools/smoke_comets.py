"""Smoke test for comets.py: a synthetic wide-field stack with stars, a fuzzy
patch and a streamer.

  * the patch is found, the stars and the streamer's knots are not;
  * the answer file switches it off and on and carries the name;
  * the gain at 1 changes nothing; above 1 it raises the patch and leaves the
    sky's grain away from it untouched.;
  * the Kreutz path (kreutz.py): passes through a published ephemeris place
    of one member, holds the recorded place of the 2024 eclipse comet with
    and without a time of day, and does not hold a place well off it; a
    confirmed patch on the path without a name gets the family's name.

Run: python tools/smoke_comets.py
"""
import json
import os
import sys
import tempfile

import numpy as np

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from eclipseforgehdr import comets as C  # noqa: E402
from eclipseforgehdr import kreutz as K  # noqa: E402
from eclipseforgehdr import starcat as SC  # noqa: E402


def kreutz_checks():
    # C/2011 W3, geocentric, 2011-12-15 12:00 UT (JPL ephemeris): 0.951 deg
    # east, 2.902 deg south of the Sun
    tr = K.track(SC._jd(2011, 12, 15, 12.0), K.MEMBERS[0])
    d = K._to_track(tr, 0.951, -2.902)[0]
    assert d < 0.01, d
    JD = SC._jd(2024, 4, 8, 18.87)
    a = K.nearest(JD, 2.43, -0.76)
    b = K.nearest(C._jd_of_date("2024-04-08"), 2.43, -0.76)
    assert a["on_path"] and a["off_deg"] < 0.05 and a["hours"] < 0, a
    assert b["on_path"] and abs(b["off_deg"] - a["off_deg"]) < 0.05, b
    for e, n in ((2.43, 0.76), (-2.43, -0.76), (0.0, 2.5)):
        assert not K.nearest(JD, e, n)["on_path"], (e, n)
    assert C._kreutz_name({"kreutz": a}) == C.KREUTZ_NAME and C._kreutz_name({}) == ""
    # the curve drawn in the overlay is the one nearest() measured against,
    # runs in the order of time and ends at perihelion, at the Sun's rim
    # (about a solar radius from its centre: at most 0.3 deg on the sky)
    p = K.path_for(JD, 2.43, -0.76)
    assert abs(K._to_track(p, 2.43, -0.76)[0] - a["off_deg"]) < 0.001
    assert (p[1:, 0] > p[:-1, 0]).all() and abs(p[-1, 0]) < 1e-6 and float((p[-1, 1:3] ** 2).sum()) ** 0.5 < 0.3
    print(f"Kreutz path: {d:.4f} deg from the ephemeris place of {K.MEMBERS[0][0]}; the 2024 comet's place "
          f"{a['off_deg']:.2f} deg off (with the time), {b['off_deg']:.2f} (date only); three places off the path are off")


def main():
    kreutz_checks()
    rng = np.random.default_rng(3)
    H, W, R = 1400, 1800, 130.0
    cy, cx = 700.0, 900.0
    yy, xx = np.mgrid[:H, :W].astype(np.float32)
    r = np.hypot(yy - cy, xx - cx) / R
    L = 200.0 + 4000.0 / np.maximum(r, 1.0) ** 2.6
    # a streamer with knots, running out to the right
    L += 60.0 * np.exp(-((yy - cy - 0.05 * (xx - cx)) / 14.0) ** 2) * (xx > cx + R) / np.maximum(r, 1.0) ** 1.2 \
        * (1.0 + 0.5 * np.sin((xx - cx) / 30.0))
    stars = []
    for k in range(30):
        while True:
            y, x = rng.uniform(80, H - 80), rng.uniform(80, W - 80)
            if np.hypot(y - cy, x - cx) / R > 2.8 and abs(y - cy - 0.05 * (x - cx)) > 60:
                break
        a = rng.uniform(40, 400)
        L += a * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * 1.8 ** 2))
        stars.append({"y": int(round(y)), "x": int(round(x)), "class": "star", "flux_snr": float(a),
                      "catalogue": {"mag": 7.0, "name": "s%d" % k}})
    py_, px_ = 330.0, 420.0                       # the fuzzy patch
    L += 30.0 * np.exp(-((yy - py_) ** 2 + (xx - px_) ** 2) / (2 * 4.5 ** 2))
    L += rng.normal(0, 3.0, L.shape).astype(np.float32)
    with tempfile.TemporaryDirectory() as folder:
        wd = os.path.join(folder, ".work")
        os.makedirs(wd)
        np.save(os.path.join(wd, "hdr_lum.npy"), L.astype(np.float32))
        json.dump({"cy": cy, "cx": cx, "R": R}, open(os.path.join(wd, "geometry.json"), "w"))
        json.dump({"stars": stars, "shape": [H, W], "moon": [cy, cx, R],
                   "catalogue": {"status": "solved", "arcsec_per_px": 7.4, "north_deg_cw_from_up": 0.0,
                                 "east_deg_cw_from_up": 270.0}}, open(os.path.join(wd, "stars.json"), "w"))
        lst = C.listing(wd)
        assert len(lst) == 1, lst
        c = lst[0]
        assert abs(c["y"] - py_) < 3 and abs(c["x"] - px_) < 3, c
        assert c["status"] == "open" and "east_deg" in c, c
        print(f"found: 1 patch at ({c['y']:.0f}, {c['x']:.0f}), {c['z']:.0f} noise units, "
              f"half-light radius {c['half_px']:.1f} px against {c['star_half_px']:.1f} px for the stars")
        assert not C.patches(wd)
        assert C.answer(wd, 0, True, "Test")[0]["status"] == "comet"
        assert C.confirmed(wd)[0]["name"] == "Test"
        assert C.answer(wd, 0, False)[0]["status"] == "no" and not C.patches(wd)
        C.answer(wd, 0, True, "Test")
        pt = C.patches(wd)
        # a display-like picture
        d = np.clip((L - 190.0) / 400.0, 0, 1).astype(np.float32)
        rgb = np.stack([d, d, d], -1)
        a = rgb.copy()
        C.overlay(a, pt, {"cometStrength": 1.0})
        assert np.array_equal(a, rgb)
        b = rgb.copy()
        C.overlay(b, pt, {"cometStrength": 4.0})
        diff = b - rgb
        rr = np.hypot(yy - py_, xx - px_)
        peak = float(diff[int(py_), int(px_)].mean())
        assert peak > 0.1, peak
        assert float(np.abs(diff[rr > C.LIFT_R * c["half_px"] + 1]).max()) == 0.0
        far = (rr > 3.5 * c["half_px"]) & (rr < C.LIFT_R * c["half_px"])
        assert float((np.abs(diff[far]).max(axis=-1) > 0).mean()) < 0.05
        print(f"gain 1: unchanged; gain 4: centre +{peak:.3f}, nothing outside the lift disc, "
              f"{100 * float((np.abs(diff[far]).max(axis=-1) > 0).mean()):.1f} % of the sky pixels in its outer part touched")
    print("smoke_comets: ok")


if __name__ == "__main__":
    main()
