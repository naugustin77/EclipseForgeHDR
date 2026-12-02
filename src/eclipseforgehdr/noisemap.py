"""THE NOISE MAP (lab, 2026-11-23).

With "Measure the noise" on, every exposure step is also stacked from its
frames in two interleaved halves A and B. (A - B), scaled to the noise of the
full stack, holds no corona, only noise; merged with the merge's own weights it
is one honest realisation of the picture's noise, in the merge's linear units
(noise_lum.npy, noise_rgb.npy beside hdr_lum.npy). Measured, not modelled.

This module summarises it round the Sun:
  - sigma per ring (in Moon radii from the Moon's centre), in the
    linear units of the merge, and relative to the corona's brightness there;
  - sigma per scale band (differences of Gaussians: 0-1, 1-2, 2-4, 4-8,
    8-16 px), which says whether the noise is fine grain or blotches;
  - the photon-noise model the layers use (merge_noise.npy) beside the
    measurement, scaled to agree in the far field, so where the model is
    wrong shows as a ratio away from 1.
Written to noise_map.json; the run report carries a short form.
"""
import os
import json

import numpy as np
from scipy import ndimage

BANDS = [(0.0, 1.0), (1.0, 2.0), (2.0, 4.0), (4.0, 8.0), (8.0, 16.0)]
R_STEP = 0.1
R_MAX = 6.0


def _ring_std(v, ring, nr, keep):
    """Robust-ish sigma per ring: the std after cutting at 5 x a first std."""
    ok = keep & np.isfinite(v)
    r = ring[ok]
    x = v[ok].astype(np.float64)
    n = np.bincount(r, minlength=nr).astype(np.float64)
    s1 = np.bincount(r, x, minlength=nr)
    s2 = np.bincount(r, x * x, minlength=nr)
    with np.errstate(all="ignore"):
        m = s1 / n
        sd = np.sqrt(np.maximum(s2 / n - m * m, 0))
    lim = 5.0 * sd[r]
    k2 = np.abs(x - m[r]) <= lim
    n = np.bincount(r[k2], minlength=nr).astype(np.float64)
    s1 = np.bincount(r[k2], x[k2], minlength=nr)
    s2 = np.bincount(r[k2], x[k2] * x[k2], minlength=nr)
    with np.errstate(all="ignore"):
        m = s1 / n
        sd = np.sqrt(np.maximum(s2 / n - m * m, 0))
    sd[n < 200] = np.nan
    return sd, n


def summarize(wd, progress=None):
    N = np.load(os.path.join(wd, "noise_lum.npy"), mmap_mode="r")
    L = np.load(os.path.join(wd, "hdr_lum.npy"), mmap_mode="r")
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    Rmask = float(geo.get("Rmask", R))
    H, W = N.shape
    N = np.asarray(N, np.float32)
    yy = (np.arange(H, dtype=np.float32) - cy)[:, None]
    xx = (np.arange(W, dtype=np.float32) - cx)[None, :]
    rr = np.sqrt(yy * yy + xx * xx) / R
    nr = int(R_MAX / R_STEP) + 1
    ring = np.minimum((rr / R_STEP).astype(np.int32), nr - 1)
    keep = (rr * R > Rmask + 3.0) & (rr < R_MAX)
    # the whole noise and its scale bands
    tot, cnt = _ring_std(N, ring, nr, keep)
    g_prev = N
    bands = []
    for lo, hi in BANDS:
        g = ndimage.gaussian_filter(N, hi)
        b = g_prev - g
        sd, _ = _ring_std(b, ring, nr, keep)
        bands.append(sd)
        g_prev = g
        del b
    del g_prev
    # the corona's brightness per ring (median, from a reduced grid)
    st = 4
    Ls = np.asarray(L[::st, ::st], np.float32)
    rs = ring[::st, ::st]
    ks = keep[::st, ::st]
    med = np.full(nr, np.nan)
    for i in range(nr):
        m = ks & (rs == i)
        if m.sum() >= 50:
            med[i] = float(np.median(Ls[m]))
    rel = tot / med
    # the photon model the layers use, as a relative sigma, scaled to the
    # measurement in the far field (its gain is calibrated elsewhere)
    model = np.full(nr, np.nan)
    mp = os.path.join(wd, "merge_noise.npy")
    if os.path.exists(mp):
        M = np.asarray(np.load(mp, mmap_mode="r")[::st, ::st], np.float32)
        if M.shape == Ls.shape:
            for i in range(nr):
                m = ks & (rs == i) & np.isfinite(M)
                if m.sum() >= 50:
                    model[i] = float(np.median(M[m]))
    ok = np.isfinite(rel) & np.isfinite(model) & (model > 0)
    rings = np.arange(nr) * R_STEP + R_STEP / 2
    far = ok & (rings > 2.5)
    k = float(np.median(rel[far] / model[far])) if far.sum() >= 3 else float("nan")
    model_s = model * k
    out = dict(r=[round(float(x), 3) for x in rings],
               sigma=[None if not np.isfinite(v) else float(v) for v in tot],
               rel=[None if not np.isfinite(v) else float(v) for v in rel],
               bands=[[None if not np.isfinite(v) else float(v) for v in b] for b in bands],
               band_px=[list(b) for b in BANDS],
               model_rel=[None if not np.isfinite(v) else float(v) for v in model_s],
               model_scale=k, n=[int(x) for x in cnt],
               units="the merge's linear units (hdr_lum.npy); r in Moon radii from the Moon's centre")
    try:
        out["tiers"] = json.load(open(os.path.join(wd, "noise_tiers.json")))
    except Exception:
        pass
    json.dump(out, open(os.path.join(wd, "noise_map.json"), "w"), indent=1)

    def at(arr, r0):
        i = int(r0 / R_STEP)
        return arr[i] if 0 <= i < nr and np.isfinite(arr[i]) else None
    short = {}
    for r0 in (1.1, 1.5, 2.0, 3.0, 4.0):
        v = at(rel, r0)
        if v is not None:
            short[f"{r0:g}"] = {"rel_pct": round(100 * v, 3),
                                "model_ratio": (round(float(v / at(model_s, r0)), 2)
                                                if at(model_s, r0) else None),
                                "fine_share": (round(float(at(bands[0], r0) / at(tot, r0)), 2)
                                               if at(bands[0], r0) and at(tot, r0) else None)}
    if progress is not None:
        parts = [f"{k} R {v['rel_pct']:.2f}%" for k, v in short.items()]
        progress.log("[ok] noise map: noise relative to the corona's brightness " + ", ".join(parts)
                     + (f"; photon model / measured at 1.1 R: "
                        f"{1.0 / short['1.1']['model_ratio']:.2f}" if short.get("1.1", {}).get("model_ratio") else ""),
                     None)
    return {"rings": short, "model_scale": k}


def display(wd, decim=1):
    """The Noise view: the measured noise relative to the local brightness,
    mid-grey = none, full black/white = 4x the typical relative noise between
    1.1 and 3 radii. Float 0..1 at 1/decim, or None."""
    p = os.path.join(wd, "noise_lum.npy")
    if not os.path.exists(p):
        return None
    N = np.asarray(np.load(p, mmap_mode="r")[::decim, ::decim], np.float32)
    L = np.asarray(np.load(os.path.join(wd, "hdr_lum.npy"), mmap_mode="r")[::decim, ::decim], np.float32)
    if L.shape != N.shape:
        return None
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = float(geo["cy"]) / decim, float(geo["cx"]) / decim, float(geo["R"]) / decim
    Ls = ndimage.gaussian_filter(L, max(4.0 / decim, 1.0))
    floor = float(np.percentile(Ls[Ls > 0], 5)) if (Ls > 0).any() else 1e-6
    rel = N / np.maximum(Ls, floor)
    H, W = N.shape
    yy = (np.arange(H, dtype=np.float32) - cy)[:, None]
    xx = (np.arange(W, dtype=np.float32) - cx)[None, :]
    rr = np.sqrt(yy * yy + xx * xx) / R
    band = (rr > 1.1) & (rr < 3.0)
    s = 4.0 * float(np.median(np.abs(rel[band]))) if band.any() else 1.0
    v = 0.5 + 0.5 * np.clip(rel / max(s, 1e-12), -1, 1)
    v[rr < float(geo.get("Rmask", geo["R"])) / float(geo["R"])] = 0.5
    return v.astype(np.float32)
