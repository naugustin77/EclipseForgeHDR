"""COAST OUTLINE FOR THE PLAN TAB'S MAP, CUT FOR ONE ECLIPSE (lab, 2026-11-29;
data changed to Natural Earth on 2026-12-01).

The Plan tab's map takes its background from map tiles on the web. Without a
connection the cloud statistics and the path stand on nothing. This script
cuts a coast outline for one eclipse out of a global shoreline data set, so
that the app can carry it (coast_<date>.npz beside cloud_<date>.npz) and draw
land and sea offline.

THE DATA. Natural Earth, 1:10 million scale (the most detailed it has),
public domain: ne_10m_coastline (the boundary between land and ocean, as
lines) and ne_10m_lakes (as polygons). Made for maps at about that scale:
the line is right to a few hundred metres to about a kilometre, so it shows
where the coast runs, not single beaches or harbour walls. Not in it:
borders and rivers (separate files).

WHAT IS KEPT. Shorelines inside the eclipse's box (the box of its cloud
statistics, or --box, with MARGIN degrees around it), as open lines: a
shoreline that leaves the box is cut there. Two levels of detail:
  fine    a point about every FINE_KM along the shore; islands smaller than
          FINE_MIN_KM across are left out;
  coarse  a point about every COARSE_KM; no island smaller than COARSE_MIN_KM.
Lakes are kept from LAKE_MIN times those sizes on.
Thinning keeps original points (the first in every stretch of that length),
so no point is moved; the line can cut a corner by less than the spacing.
Where the data's own points lie further apart than FINE_KM, the fine level
simply keeps them all.

THE FILE. coast_<date>.npz: for each level lon, lat (float32, degrees) and
start (int32: where each line begins, with the total as last entry); box,
the spacings, source and credit.

Run (numpy only) on the folder the two Natural Earth zips were unzipped into:
  python3 tools/coast/make_coast.py --ne "<folder with ne_10m_coastline.shp>" --date 2027-08-02
"""
import argparse
import os
import struct

import numpy as np

MARGIN = 5.0                            # degrees round the cloud statistics' box
FINE_KM, FINE_MIN_KM = 0.5, 1.0
COARSE_KM, COARSE_MIN_KM = 3.0, 12.0
LAKE_MIN = 5.0                          # lakes: this many times the smallest size of a level
KM_DEG = 111.2
SOURCE = "Natural Earth 1:10m coastline and lakes (public domain), cut to the eclipse's box and thinned"
CREDIT = "Coastlines: Natural Earth (public domain)."
FILES = ("ne_10m_coastline.shp", "ne_10m_lakes.shp")
LINE, POLYGON = 3, 5                    # shapefile shape types read here


def records(path):
    """The lines or polygons of a shapefile (both are stored alike: box,
    parts, points): yields (bbox, record)."""
    with open(path, "rb") as f:
        buf = f.read()
    if struct.unpack(">i", buf[:4])[0] != 9994:
        raise ValueError("not a shapefile: " + path)
    pos, n = 100, len(buf)
    while pos + 8 <= n:
        clen = struct.unpack(">i", buf[pos + 4:pos + 8])[0] * 2
        c = pos + 8
        pos = c + clen
        if struct.unpack("<i", buf[c:c + 4])[0] not in (LINE, POLYGON):
            continue
        bbox = struct.unpack("<4d", buf[c + 4:c + 36])
        nparts, npts = struct.unpack("<2i", buf[c + 36:c + 44])
        yield bbox, (buf, c + 44, nparts, npts)


def points_of(rec):
    buf, off, nparts, npts = rec
    parts = np.frombuffer(buf, "<i4", nparts, off)
    pts = np.frombuffer(buf, "<f8", npts * 2, off + 4 * nparts).reshape(-1, 2)
    return parts, pts


def thin(p, step_km):
    """Points of a line about every step_km along it (original points only),
    with the first and the last."""
    if len(p) <= 2:
        return p
    d = np.hypot(np.diff(p[:, 0]) * np.cos(np.radians(p[:-1, 1])), np.diff(p[:, 1])) * KM_DEG
    k = np.floor(np.concatenate([[0.0], np.cumsum(d)]) / step_km).astype(np.int64)
    keep = np.concatenate([[True], np.diff(k) != 0])
    keep[-1] = True
    return p[keep]


def cut(shp, box, levels):
    """levels: [(step_km, min_km), ...] -> for each a list of lines."""
    w, s, e, n = box
    out = [[] for _ in levels]
    seen = 0
    for bbox, rec in records(shp):
        x0, y0, x1, y1 = bbox
        if x1 < w or x0 > e or y1 < s or y0 > n:
            continue
        size = float(np.hypot((x1 - x0) * np.cos(np.radians(0.5 * (y0 + y1))), y1 - y0)) * KM_DEG
        parts, pts = points_of(rec)
        if not np.array_equal(pts[0], pts[-1]):
            size = np.inf               # an open line is a piece of a longer coast: never left out for its size
        if size < min(m for _, m in levels):
            continue
        seen += 1
        ends = list(parts[1:]) + [len(pts)]
        for a, b in zip(parts, ends):
            p = pts[a:b]
            inside = (p[:, 0] >= w) & (p[:, 0] <= e) & (p[:, 1] >= s) & (p[:, 1] <= n)
            if not inside.any():
                continue
            # the runs of points inside the box
            edge = np.flatnonzero(np.diff(np.concatenate([[False], inside, [False]]).astype(np.int8)))
            for r0, r1 in zip(edge[::2], edge[1::2]):
                run = p[r0:r1]
                if len(run) < 2:
                    continue
                for li, (step, mn) in enumerate(levels):
                    if size < mn:
                        continue
                    q = thin(run, step)
                    if len(q) >= 3 or (len(q) == 2 and (len(run) == 2 or size == np.inf)):
                        out[li].append(q.astype(np.float32))
    return out, seen


def pack(lines):
    if not lines:
        return np.zeros(0, np.float32), np.zeros(0, np.float32), np.zeros(1, np.int32)
    start = np.concatenate([[0], np.cumsum([len(q) for q in lines])]).astype(np.int32)
    a = np.concatenate(lines)
    return a[:, 0].copy(), a[:, 1].copy(), start


def find(folder, name):
    """name in folder, or in a folder one level down (as unzipped)."""
    fp = os.path.join(folder, name)
    if os.path.exists(fp):
        return fp
    for sub in sorted(os.listdir(folder)):
        fp = os.path.join(folder, sub, name)
        if os.path.exists(fp):
            return fp
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ne", required=True, help="folder with ne_10m_coastline.shp (and ne_10m_lakes.shp), also searched one level down")
    ap.add_argument("--date", default="2027-08-02")
    ap.add_argument("--box", type=float, nargs=4, metavar=("W", "S", "E", "N"), default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    pkg = os.path.join(here, "..", "..", "src", "eclipseforgehdr")
    if a.box:
        box = list(a.box)
    else:
        z = np.load(os.path.join(pkg, f"cloud_{a.date}.npz"))
        box = [float(z["lon"].min()) - MARGIN, float(z["lat"].min()) - MARGIN,
               float(z["lon"].max()) + MARGIN, float(z["lat"].max()) + MARGIN]
    box = [max(-180.0, box[0]), max(-90.0, box[1]), min(180.0, box[2]), min(90.0, box[3])]
    sea = [(FINE_KM, FINE_MIN_KM), (COARSE_KM, COARSE_MIN_KM)]
    lake = [(FINE_KM, FINE_MIN_KM * LAKE_MIN), (COARSE_KM, COARSE_MIN_KM * LAKE_MIN)]
    fine, coarse = [], []
    for name, levels in ((FILES[0], sea), (FILES[1], lake)):
        fp = find(a.ne, name)
        if fp is None:
            if name == FILES[0]:
                raise SystemExit("not found: " + name + " in " + a.ne)
            print("   missing:", name)
            continue
        (f_, c_), seen = cut(fp, box, levels)
        print(f"   {name}: {seen} shores in the box; fine {len(f_)} lines, {sum(len(q) for q in f_)} points; "
              f"coarse {len(c_)} lines, {sum(len(q) for q in c_)} points")
        fine += f_
        coarse += c_
    flon, flat, fstart = pack(fine)
    clon, clat, cstart = pack(coarse)
    out = a.out or os.path.join(pkg, f"coast_{a.date}.npz")
    np.savez_compressed(out, date=a.date, box=np.array(box, np.float32), fine_km=FINE_KM, coarse_km=COARSE_KM,
                        fine_lon=flon, fine_lat=flat, fine_start=fstart,
                        coarse_lon=clon, coarse_lat=clat, coarse_start=cstart, source=SOURCE, credit=CREDIT)
    print(f"box {box[0]:.1f} to {box[2]:.1f} E, {box[1]:.1f} to {box[3]:.1f} N -> {out} ({os.path.getsize(out) / 1e6:.2f} MB)")


if __name__ == "__main__":
    main()
