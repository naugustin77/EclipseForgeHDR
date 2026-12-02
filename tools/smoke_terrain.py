"""Smoke test of terrain.py (the horizon at a place) on made-up tiles: a
ridge 1000 m high and 3 km wide, 20 km east of a place at sea level. No
network: the tiles are written into a temporary folder first."""
import math
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))


def main():
    from PIL import Image
    td = tempfile.mkdtemp()
    os.environ["EFHDR_TERRAIN_DIR"] = td
    from eclipseforgehdr import cloudstats as CS, terrain as T
    CS.USER_DIR = os.path.join(td, "user")
    lat0, lon0, z = 20.15, 40.27, 10
    n = 2 ** z
    for x in range(624, 629):
        for y in range(451, 456):
            I, J = np.meshgrid(np.arange(256), np.arange(256))
            px, py = (x * 256 + I + 0.5) / 256 / n, (y * 256 + J + 0.5) / 256 / n
            lon, lat = px * 360 - 180, np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * py))))
            de, dn = (lon - lon0) * 111.32 * math.cos(math.radians(lat0)), (lat - lat0) * 111.32
            h = 1000 * np.exp(-((de - 20) / 3) ** 2) * (np.abs(dn) < 40)
            v = h + 32768
            R = np.floor(v / 256); G = np.floor(v - R * 256); B = (v - R * 256 - G) * 256
            Image.fromarray(np.dstack([R, G, B]).astype(np.uint8)).save(os.path.join(td, f"{z}_{x}_{y}.png"))
    # the decoding: a tile written and read back
    g, miss = T.heights(np.array([lat0, lat0]), np.array([lon0, lon0 + 20 / (111.32 * math.cos(math.radians(lat0)))]), fetch=False)
    assert abs(g[0]) < 1 and abs(g[1] - 1000) < 15 and not miss, (g, miss)
    H = T.horizon(lat0, lon0, radius_km=60.0, fetch=False)          # the made-up tiles reach about 90 km
    az, al, d = np.array(H["az"]), np.array([np.nan if a is None else a for a in H["alt"]]), np.array(H["dist_km"])
    east = int(np.argmin(abs(az - 90)))
    want = math.degrees(math.atan((1000 - 1.7 - 20 ** 2 * (1 - T.K_REFR) / (2 * T.R_EARTH_KM) * 1000) / 20000))
    assert abs(al[east] - want) < 0.08 and 18 < d[east] < 22, (al[east], want, d[east])
    west = int(np.argmin(abs(az - 270)))
    assert -0.06 < al[west] < -0.02, al[west]                  # the sea's horizon dips a little below the eye's level
    assert H["eye_m"] == 1.7 and H["ground_m"] == 0 and H["missing"] == 0
    # the coast's data faults: a spike standing up from the sea goes, a sea cliff stays one cell inland
    t = np.full((256, 256), -1.0)
    t[:, 128:] = 20.0                                          # land to the east, 20 m
    t[:, 200:] = 300.0                                         # a 280 m cliff inland
    t[50:200, 140:] = np.where(np.arange(140, 256) < 150, 300.0, t[50:200, 140:])  # a 300 m sea cliff at column 140..149
    t[10, 60] = 600.0                                          # a spike in the sea
    c, nbad = T.clean(t)
    assert np.isnan(c[10, 60]) and np.isfinite(c[100, 141]) and c[100, 141] == 300.0, (c[10, 60], c[100, 141])
    assert np.isfinite(c[100, 200]) and np.isfinite(c[100, 128]) and nbad == 1, nbad
    t[50:200, 128:140] = -1.0                                  # now the cliff stands right at the sea
    c, nbad = T.clean(t)
    assert np.isnan(c[100, 140]) and c[100, 141] == 300.0 and nbad > 100, nbad
    print(f"ridge 20 km east: {al[east]:.3f} deg (wanted {want:.3f}) at {d[east]} km; west, open ground: {al[west]:.3f} deg")
    print("smoke_terrain: ok")


if __name__ == "__main__":
    main()
