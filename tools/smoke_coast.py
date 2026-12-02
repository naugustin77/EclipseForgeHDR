"""Smoke test of tools/coast/make_coast.py and of the coast outline the app
carries for the Plan tab's map.

  * a made-up shapefile of polygons: a shoreline that leaves the box is cut
    there, a small island is left out of the coarse level and a tiny one of
    both, thinning keeps original points about one spacing apart;
  * a made-up shapefile of lines (as Natural Earth's coastline): a short open
    piece of a longer coast is kept in both levels, a small closed island
    is still left out of the coarse level;
  * the file for 2 August 2027, when it is there: both levels load, and the
    shore passes within 3 km of two places known to lie on the coast.

Run:  python tools/smoke_coast.py
"""
import os
import struct
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "coast"))
import make_coast as MC  # noqa: E402


def write_shp(path, polys, kind=5):
    recs = b""
    for i, p in enumerate(polys):
        p = np.asarray(p, "<f8")
        body = struct.pack("<i4d2ii", kind, p[:, 0].min(), p[:, 1].min(), p[:, 0].max(), p[:, 1].max(), 1, len(p), 0) + p.tobytes()
        recs += struct.pack(">2i", i + 1, len(body) // 2) + body
    head = struct.pack(">i5i", 9994, 0, 0, 0, 0, 0) + struct.pack(">i", (100 + len(recs)) // 2) + struct.pack("<2i", 1000, kind) + b"\0" * 64
    with open(path, "wb") as f:
        f.write(head + recs)


def ring(cx, cy, r_deg, n):
    t = np.linspace(0, 2 * np.pi, n)
    return np.c_[cx + r_deg * np.cos(t), cy + r_deg * np.sin(t)]


def main():
    d = tempfile.mkdtemp()
    shp = os.path.join(d, "t.shp")
    big = ring(10.0, 10.0, 6.0, 40001)                        # leaves the box 5..15 on all four sides
    isle = ring(8.0, 9.0, 0.03, 801)                          # 6.7 km across: fine level only
    rock = ring(12.0, 11.0, 0.002, 101)                       # 0.4 km across: neither
    away = ring(40.0, 40.0, 1.0, 101)                         # outside the box
    write_shp(shp, [big, isle, rock, away])
    box = (5.0, 5.0, 15.0, 15.0)
    (fine, coarse), seen = MC.cut(shp, box, [(MC.FINE_KM, MC.FINE_MIN_KM), (MC.COARSE_KM, MC.COARSE_MIN_KM)])
    assert seen == 2, seen
    assert len(coarse) == 4 and len(fine) == 5, (len(coarse), len(fine))          # four arcs of the big ring; plus the island
    for q in fine + coarse:
        assert (q[:, 0] >= 5).all() and (q[:, 0] <= 15).all() and (q[:, 1] >= 5).all() and (q[:, 1] <= 15).all()
    arc = max(coarse, key=len)
    step = np.hypot(np.diff(arc[:, 0]) * np.cos(np.radians(arc[:-1, 1])), np.diff(arc[:, 1])) * MC.KM_DEG
    assert 0.9 * MC.COARSE_KM < np.median(step) < 1.4 * MC.COARSE_KM, np.median(step)
    src = big.astype(np.float32)
    assert all((np.abs(src - p).sum(1) < 1e-6).any() for p in arc[::25]), "thinning moved a point"
    lon, lat, start = MC.pack(coarse)
    assert start[0] == 0 and start[-1] == len(lon) == len(lat) and len(start) == 5
    # lines, as Natural Earth's coastline: an open piece 5 km long, a closed 6.7 km island
    shl = os.path.join(d, "l.shp")
    piece = np.c_[np.linspace(6.0, 6.045, 31), np.full(31, 6.0)]
    write_shp(shl, [piece, isle], kind=3)
    (fine, coarse), seen = MC.cut(shl, box, [(MC.FINE_KM, MC.FINE_MIN_KM), (MC.COARSE_KM, MC.COARSE_MIN_KM)])
    assert seen == 2 and len(fine) == 2 and len(coarse) == 1, (seen, len(fine), len(coarse))
    assert abs(coarse[0][0, 0] - 6.0) < 1e-6 and abs(coarse[0][-1, 0] - 6.045) < 1e-5
    sub = os.path.join(d, "unzipped")
    os.makedirs(sub)
    os.replace(shl, os.path.join(sub, "l.shp"))
    assert MC.find(d, "l.shp") == os.path.join(sub, "l.shp") and MC.find(d, "none.shp") is None
    msg = "made-up shores: cut at the box, small island in the fine level only, points kept; open line pieces kept"
    real = os.path.join(HERE, "..", "src", "eclipseforgehdr", "coast_2027-08-02.npz")
    if os.path.exists(real):
        z = np.load(real)
        for lv in ("fine", "coarse"):
            assert z[lv + "_start"][-1] == len(z[lv + "_lon"]) == len(z[lv + "_lat"]) > 1000
        near = []
        for name, la, lo in (("Jeddah corniche", 21.54, 39.11), ("Al Lith", 20.15, 40.27)):
            km = float((np.hypot((z["fine_lon"] - lo) * np.cos(np.radians(la)), z["fine_lat"] - la) * MC.KM_DEG).min())
            assert km < 3.0, (name, km)
            near.append("%s %.1f km" % (name, km))
        if "Natural Earth" not in str(z["credit"]):
            print("note: the 2027 coast file is still the old one (%s); rebuild it with make_coast.py --ne" % z["credit"])
        msg += "; 2027 file: %d fine and %d coarse points, shore from %s" % (len(z["fine_lon"]), len(z["coarse_lon"]), ", ".join(near))
    print(msg)
    print("smoke_coast: ok")


if __name__ == "__main__":
    main()
