"""THE HORIZON AT A PLACE (lab, 2026-12-01; asked: "if that is possible to do
with public data, yes", in the spirit of a minimal mountain-panorama app).

The ground round a place from the open Terrain Tiles (elevation in metres,
encoded in the colour of 256 px PNG tiles, Web Mercator; on AWS, no
account): fetched like the map tiles, kept on disk, so a horizon once seen
also works offline in the field. Sources by region: SRTM, GMTED2010, ETOPO1
(U.S. Geological Survey, NOAA) and national models; CREDIT has to be shown
with the result.

The horizon: for every direction (HORIZON_STEP degrees) the highest angle
above the eye's level at which the ground stands, out to RADIUS_KM, with the
Earth's curve and the usual terrestrial refraction (the light's path bent
with K_REFR of the Earth's curvature):
    angle = atan((h_ground - h_eye - d^2 (1 - k) / 2R) / d)
The eye stands at the height typed for the place, else on the ground the
tiles give, plus EYE_M. A tile at zoom ZOOM has cells of about 150 m at the
equator: hills and mountains, not trees, houses or tents next to you.

DATA FAULTS AT THE COAST (found 2026-12-01 on the real tiles round Al Lith):
along the Red Sea shore the tiles hold isolated spikes of 100 to 700 m
standing straight up from cells at sea level, each paired with a pit of
the same depth: an overshoot where land and sea data were joined, not
ground. One of them, 9.5 km from Al Lith, made a 3.5 degree "hill" on a
flat shore. Rule: a cell more than COAST_STEP_M above a neighbour at or
below SEA_M is left out (no height). Only the first row of cells against
the sea can be hit, so a real sea cliff still stands one cell inland at its
true height. The count of cells left out is given with the horizon.
"""
import io
import math
import os
import threading

import numpy as np

TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
CREDIT = ("Terrain: Terrain Tiles on AWS (Mapzen/Linux Foundation); SRTM and GMTED2010 courtesy of the U.S. Geological "
          "Survey; ETOPO1, U.S. National Oceanic and Atmospheric Administration; national elevation models by region.")
ZOOM = 10
RADIUS_KM = 100.0           # 60 km cut the escarpment inland of Al Lith short by 0.2 to 0.3 degrees (real tiles, 2026-12-01)
NEAR_KM = 0.15              # the nearest ground looked at
LAYERS_KM = (2.0, 6.0, 15.0, 40.0)   # the panorama's ridge lines: the ground up to 2 km, 2 to 6 km, ... and beyond 40 km
FAR_KM = 40.0               # beyond this drawn pale: often lost in haze
HORIZON_STEP = 0.5          # degrees of azimuth
EYE_M = 1.7
K_REFR = 0.13
R_EARTH_KM = 6371.0
COAST_STEP_M = 50.0
SEA_M = 5.0
_TILES = {}
_FAULTS = {}
_LOCK = threading.Lock()
_DOWN_UNTIL = 0.0


def _dirs():
    from . import cloudstats as _cs
    out = [os.path.join(_cs.USER_DIR, "terrain")]
    extra = os.environ.get("EFHDR_TERRAIN_DIR")
    if extra:
        out.append(extra)
    return out


def tile_xy(lat, lon, z=ZOOM):
    """Fractional tile coordinates of a place (Web Mercator)."""
    n = 2 ** z
    x = (lon + 180.0) / 360.0 * n
    la = math.radians(max(-85.05, min(85.05, lat)))
    y = (1.0 - math.log(math.tan(la) + 1.0 / math.cos(la)) / math.pi) / 2.0 * n
    return x, y


def decode(png_bytes):
    """A Terrarium tile -> metres (float32, 256 x 256): (R * 256 + G + B / 256) - 32768."""
    from PIL import Image
    a = np.asarray(Image.open(io.BytesIO(png_bytes)).convert("RGB"), np.float32)
    return a[..., 0] * 256.0 + a[..., 1] + a[..., 2] / 256.0 - 32768.0


def clean(arr):
    """The tile with the coast's data faults set to NaN (see the top of the
    file), and how many cells that took."""
    p = np.pad(arr, 1, mode="edge")
    low = np.min(np.stack([p[1 + dy:257 + dy, 1 + dx:257 + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1)
                           if dy or dx]), axis=0)
    bad = (low <= SEA_M) & (arr - low > COAST_STEP_M)
    out = arr.copy()
    out[bad] = np.nan
    return out, int(bad.sum())


def _fetch(z, x, y, fetch=True):
    """One tile as metres, from memory, the disk or the web; None when it
    cannot be had."""
    key = (z, x, y)
    if key in _TILES:
        return _TILES[key]
    names = [os.path.join(d, f"{z}_{x}_{y}.png") for d in _dirs()]
    for fn in names:
        if os.path.isfile(fn) and os.path.getsize(fn) > 100:
            try:
                arr, _FAULTS[key] = clean(decode(open(fn, "rb").read()))
                _TILES[key] = arr
                return arr
            except Exception:
                pass
    global _DOWN_UNTIL
    import time as _t
    if not fetch or _t.time() < _DOWN_UNTIL:      # no connection a moment ago: do not wait for every tile again
        return None
    import urllib.request
    from . import __version__
    try:
        from .server import _tile_ssl
        ctx = _tile_ssl()
    except Exception:
        ctx = None
    req = urllib.request.Request(TILE_URL.format(z=z, x=x, y=y), headers={
        "User-Agent": f"EclipseForgeHDR/{__version__} (eclipse planning; horizon)"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            body = r.read()
        arr, _FAULTS[key] = clean(decode(body))
        os.makedirs(os.path.dirname(names[0]), exist_ok=True)
        tmp = names[0] + ".part"
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, names[0])
        _TILES[key] = arr
        return arr
    except Exception as e:
        if not hasattr(e, "code"):                # no answer at all (not a missing tile): wait a minute before trying again
            _DOWN_UNTIL = _t.time() + 60.0
        return None


def heights(lat, lon, z=ZOOM, fetch=True, used=None):
    """Ground heights (m) at arrays of places, bilinear in the tiles; NaN
    where a tile is missing or a cell was left out. Also the tiles that were
    missing. used: a set that receives the tiles read."""
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    n = 2 ** z
    x = (lon + 180.0) / 360.0 * n
    la = np.radians(np.clip(lat, -85.05, 85.05))
    y = (1.0 - np.log(np.tan(la) + 1.0 / np.cos(la)) / math.pi) / 2.0 * n
    px, py = x * 256.0 - 0.5, y * 256.0 - 0.5
    x0, y0 = np.floor(px).astype(np.int64), np.floor(py).astype(np.int64)
    fx, fy = px - x0, py - y0
    out = np.full(lat.shape, np.nan, np.float64)
    missing = set()
    # the four neighbours of every place, each read from its own tile
    acc = np.zeros(lat.shape, np.float64)
    ok = np.ones(lat.shape, bool)
    for dx, dy, w in ((0, 0, (1 - fx) * (1 - fy)), (1, 0, fx * (1 - fy)), (0, 1, (1 - fx) * fy), (1, 1, fx * fy)):
        gx, gy = x0 + dx, y0 + dy
        tx, ty = (gx // 256) % n, np.clip(gy // 256, 0, n - 1)
        ix, iy = gx % 256, np.clip(gy - ty * 256, 0, 255)
        v = np.full(lat.shape, np.nan)
        for t in set(zip(tx.ravel().tolist(), ty.ravel().tolist())):
            m = (tx == t[0]) & (ty == t[1])
            arr = _fetch(z, int(t[0]), int(t[1]), fetch)
            if used is not None and arr is not None:
                used.add((z, int(t[0]), int(t[1])))
            if arr is None:
                missing.add(t)
                continue
            v[m] = arr[iy[m], ix[m]]
        ok &= np.isfinite(v)
        acc += np.where(np.isfinite(v), v, 0.0) * w
    out[ok] = acc[ok]
    return out, sorted(missing)


def horizon(lat, lon, height_m=None, radius_km=RADIUS_KM, step=HORIZON_STEP, fetch=True):
    """The horizon at a place: dict(az, alt (degrees above the eye's level),
    dist_km of the ground that makes it, ground_m, eye_m, missing tiles,
    credit). height_m: the eye's height above sea level when known (typed);
    else the ground the tiles give, plus EYE_M."""
    with _LOCK:
        g, miss0 = heights(np.array([lat]), np.array([lon]), fetch=fetch)
        ground = float(g[0]) if np.isfinite(g[0]) else None
        if height_m:
            eye = float(height_m) + (EYE_M if ground is not None and abs(float(height_m) - ground) < 30.0 else 0.0)
        else:
            eye = (ground if ground is not None else 0.0) + EYE_M
        az = np.arange(0.0, 360.0, step)
        # distances: 50 m steps near the eye, growing to about 1.5 % of the distance
        d = [NEAR_KM]
        while d[-1] < radius_km:
            d.append(d[-1] + max(0.05, 0.015 * d[-1]))
        d = np.array(d)
        A, D = np.meshgrid(np.radians(az), d, indexing="ij")
        # the place D km away in direction A on the sphere
        la1, lo1, dr = math.radians(lat), math.radians(lon), D / R_EARTH_KM
        la2 = np.arcsin(np.sin(la1) * np.cos(dr) + np.cos(la1) * np.sin(dr) * np.cos(A))
        lo2 = lo1 + np.arctan2(np.sin(A) * np.sin(dr) * np.cos(la1), np.cos(dr) - np.sin(la1) * np.sin(la2))
        used = set()
        hg, miss = heights(np.degrees(la2), (np.degrees(lo2) + 540.0) % 360.0 - 180.0, fetch=fetch, used=used)
        faults = sum(_FAULTS.get(t, 0) for t in used)
        drop = D * D * (1.0 - K_REFR) / (2.0 * R_EARTH_KM) * 1000.0           # metres the Earth's curve takes away
        ang = np.degrees(np.arctan2(np.where(np.isfinite(hg), hg, -1e9) - eye - drop, D * 1000.0))
        k = np.argmax(ang, axis=1)
        best = ang[np.arange(len(az)), k]
        best = np.where(best < -89.0, np.nan, best)
        # the ridge lines by distance, for drawing near ground bold and far ground faint
        edges = [0.0] + [e for e in LAYERS_KM if e < radius_km] + [radius_km + 1.0]
        layers = []
        for a0, a1 in zip(edges[:-1], edges[1:]):
            sel = (d > a0) & (d <= a1)
            if not sel.any():
                continue
            la = ang[:, sel].max(axis=1)
            layers.append(dict(from_km=a0, to_km=min(a1, radius_km),
                               alt=[None if v < -89.0 else round(float(v), 3) for v in la]))
    return dict(az=[round(float(a), 2) for a in az], alt=[None if not np.isfinite(b) else round(float(b), 3) for b in best],
                dist_km=[round(float(d[i]), 2) for i in k], ground_m=(round(ground) if ground is not None else None),
                eye_m=round(eye, 1), radius_km=radius_km, missing=len(set(miss) | set(miss0)), faults=faults, layers=layers, far_km=FAR_KM,
                credit=CREDIT)
