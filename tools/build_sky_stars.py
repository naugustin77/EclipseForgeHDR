#!/usr/bin/env python3
"""Rebuild src/eclipseforgehdr/sky_stars.npz: every star of the whole sky to
V 5.5, for the background of the statistics card "The sky at totality".

Source: I/239 hip_main.dat, The Hipparcos Main Catalogue (ESA 1997), from the
CDS (cdsarc.cds.unistra.fr). Positions (ICRS, epoch J1991.25) are moved to
J2000 with the proper motions. Bytes per the I/239 ReadMe: Vmag 42-46,
RAdeg 52-63, DEdeg 65-76, pmRA 88-95, pmDE 97-104 (mas/yr).

Usage:
  python3 tools/build_sky_stars.py HIP_MAIN [--mag V] OUT.npz
"""
import math
import sys

import numpy as np

MAG_LIMIT = 5.5
EPOCH_HIP = 1991.25


def _f(s):
    s = s.strip()
    return float(s) if s else None


def main(argv):
    args, mag = [], MAG_LIMIT
    it = iter(argv)
    for a in it:
        if a == "--mag":
            mag = float(next(it))
        else:
            args.append(a)
    if len(args) != 2:
        print(__doc__)
        return 2
    rows, dt = [], 2000.0 - EPOCH_HIP
    with open(args[0], "rt", encoding="latin-1") as f:
        for line in f:
            if len(line) < 396 or line[0] != "H":
                continue
            v, ra, de = _f(line[41:46]), _f(line[51:63]), _f(line[64:76])
            if v is None or ra is None or de is None or v > mag:
                continue
            pmra, pmde = _f(line[87:95]) or 0.0, _f(line[96:104]) or 0.0
            rows.append(((ra + pmra * dt / 3.6e6 / max(math.cos(math.radians(de)), 1e-6)) % 360.0,
                         de + pmde * dt / 3.6e6, v))
    a = np.array(rows)
    a = a[np.argsort(a[:, 2])]
    np.savez_compressed(args[1], ra=a[:, 0].astype(np.float32), dec=a[:, 1].astype(np.float32),
                        mag=a[:, 2].astype(np.float32))
    print(f"{len(a)} stars to V {mag} -> {args[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
