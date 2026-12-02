#!/usr/bin/env python3
"""Rebuild src/eclipseforgehdr/constellation_lines.json: the constellation
figures drawn faintly in the statistics card "The sky at totality".

The figures are the app's own (tools/constellation_figures.txt: which stars
are joined). The star positions come from the Bright Star Catalogue, 5th
revised edition (Hoffleit & Warren 1991, CDS V/50, file "catalog"), J2000.
Bytes per the V/50 ReadMe: Name 5-14 (Flamsteed 5-7, Bayer 8-10,
superscript 11, constellation 12-14), RA J2000 76-83, Dec J2000 84-90,
Vmag 103-107.

Usage:
  python3 tools/build_constellation_lines.py FIGURES_TXT BSC_CATALOG OUT.json

Stops with a list of every star it cannot find, and warns about any line
longer than 30 degrees (a likely typing error in the figures).
"""
import gzip
import json
import math
import sys


def _open(path):
    with open(path, "rb") as f:
        gz = f.read(2) == b"\x1f\x8b"
    return gzip.open(path, "rt", encoding="latin-1") if gz else open(path, "rt", encoding="latin-1")


def read_bsc(path):
    """{(con, key): [(vmag, ra, dec), ...]} with key the Bayer letter, the
    letter plus superscript, or the Flamsteed number."""
    idx = {}
    with _open(path) as f:
        for line in f:
            if len(line) < 107 or not line[75:77].strip():
                continue
            con = line[11:14].strip()
            if not con:
                continue
            try:
                ra = 15.0 * (int(line[75:77]) + int(line[77:79]) / 60 + float(line[79:83]) / 3600)
                de = (int(line[84:86]) + int(line[86:88]) / 60 + int(line[88:90]) / 3600) * (-1 if line[83] == "-" else 1)
                v = float(line[102:107])
            except ValueError:
                continue
            fl, bay, sup = line[4:7].strip(), line[7:10].strip(), line[10].strip()
            keys = []
            if bay:
                keys.append(bay)
                if sup:
                    keys.append(bay + sup)
            if fl:
                keys.append(fl)
            for k in keys:
                idx.setdefault((con, k), []).append((v, ra, de))
    return idx


def _sep(a, b):
    r1, d1, r2, d2 = (math.radians(x) for x in a + b)
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    idx = read_bsc(argv[1])
    missing, rows, seen = [], [], set()
    for raw in open(argv[0], encoding="utf-8"):
        raw = raw.split("#", 1)[0].strip()
        if not raw:
            continue
        con, rest = raw.split(None, 1)
        for chain in rest.split("|"):
            pts = []
            for tok in chain.split():
                star, c = (tok.split("/") + [con])[:2]
                hit = idx.get((c, star))
                if not hit:
                    missing.append(f"{con}: {tok}")
                    pts.append(None)
                    continue
                v, ra, de = min(hit)              # the brightest of that name
                pts.append((round(ra, 4), round(de, 4)))
            for a, b in zip(pts[:-1], pts[1:]):
                if a is None or b is None or a == b:
                    continue
                key = (min(a, b), max(a, b))
                if key in seen:
                    continue
                seen.add(key)
                if _sep(a, b) > 30.0:
                    print(f"warning: {con} line of {_sep(a, b):.1f} deg from {a} to {b}")
                rows.append([con, a[0], a[1], b[0], b[1]])
    if missing:
        print("not found in the catalogue:\n  " + "\n  ".join(missing))
        return 1
    out = {"source": "EclipseForgeHDR's own constellation figures (tools/constellation_figures.txt); star positions "
                     "from the Bright Star Catalogue, 5th rev. ed. (Hoffleit & Warren 1991), J2000",
           "columns": ["constellation", "ra1", "dec1", "ra2", "dec2"], "segments": rows}
    json.dump(out, open(argv[2], "w", encoding="utf-8"), separators=(",", ":"))
    print(f"{len(rows)} lines -> {argv[2]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
