"""THE LAYERS' NOISE (lab, 2026-11-23; step 2 of the denoise work).

The noise map (noisemap.py) is the merge's own noise, measured from
half-stacks: fine grain, two thirds of it at the 1-px scale. The blotches of a
finished picture are made later, by the detail layers. This finds out which.

The detail layers are built twice in a scratch folder inside the work folder,
under the same conditions: once on the corona as merged, once on the corona
plus the measured noise realisation (noise_lum.npy). The difference of the two,
layer by layer, is what that layer makes of the noise -- per distance from the
Moon and per grain size (0-1 ... 8-16 px), set beside the layer's own
structure at the same scales. Nothing of the run's own layers is touched; the
scratch folder is removed afterwards and only layer_noise.json (and a small
sheet of tiles, layer_noise_tiles.png) remain.

Not measured: the inner-corona layer built on the short-exposure stack
(short_lum.npy), whose own noise the half-stacks do not give yet, and the
prominence and star layers (left out of both builds alike).
"""
import os
import json
import shutil
import contextlib

import numpy as np
from scipy import ndimage

from .noisemap import BANDS, R_STEP, _ring_std

SCRATCH = "_layernoise"
OUT = "layer_noise.json"
TILES = "layer_noise_tiles.png"
#: the layers compared, with a short name for the report
LAYERS = [("mgn.npy", "Multi-scale detail"), ("mgn_fine.npy", "Multi-scale detail, fine"), ("fnrgf.npy", "Outer streamers"),
          ("inner_detail.npy", "inner detail"), ("band_detail.npy", "band detail"),
          ("band_detail_fine.npy", "band detail fine"), ("pconv.npy", "streamer sharpening"),
          ("pconv_log.npy", "streamer sharpening base"), ("nafe.npy", "faint-detail lift"),
          ("tangential.npy", "rays only")]
#: copied into both builds (read by the layer build, never written by it)
INPUTS = ["geometry.json", "report.json", "merge_noise.npy", "nowt_mask.npy", "short_lum.npy",
          "long_lum.npy", "prom_rgb.npy"]
R_MAX = 4.5


@contextlib.contextmanager
def _fixed_corona(arr_path):
    """The layer build with the corona given: the prominence and star steps
    that would rebuild or change it write the given corona and do nothing else."""
    from . import promlayer as P
    from . import stars as S
    saved = (P.clean_corona, P.build_light, S.remove)

    def clean(wd, geo, progress=None):
        np.save(os.path.join(wd, P.CORONA_LUM), np.load(arr_path))
        return {"given": True}
    P.clean_corona = clean
    P.build_light = lambda wd, geo, progress=None: {"skipped": True}
    S.remove = lambda wd, progress=None: {}
    try:
        yield
    finally:
        P.clean_corona, P.build_light, S.remove = saved


class _Quiet:
    """Progress for the inner builds: their warnings as lines, their steps
    only as the bar moving (the build logs dozens of lines that would bury
    the comparison)."""

    def __init__(self, prog, lo, hi, tag):
        self.p, self.lo, self.hi, self.tag = prog, lo, hi, tag

    def log(self, msg, frac=None, level=None):
        if self.p.cancel_requested:
            self.p.log("layer noise: stopping", None)          # raises Cancelled
        if frac is not None:
            # the layer build reports in the full run's scale (its share is
            # detail._DETAIL_BAND, the last few per cent); stretched to this
            # build's own share, else the bar jumps to the end and sits there
            from .detail import _DETAIL_BAND as _B
            g = (float(frac) - _B[0]) / max(_B[1] - _B[0], 1e-9)
            f = self.lo + (self.hi - self.lo) * float(np.clip(g, 0, 1))
            self.p.frac = max(self.p.frac, self.p.bar(f))
        if str(msg).startswith("[warn]"):
            self.p.log(f"layer noise ({self.tag}): {msg}", None)

    def __getattr__(self, k):
        return getattr(self.p, k)


def run(wd, progress):
    """Build, compare, write layer_noise.json; returns its short form."""
    nz = os.path.join(wd, "noise_lum.npy")
    if not os.path.exists(nz):
        raise RuntimeError("this run has no noise map (tick 'Measure the noise' in tab 2 and Start)")
    from . import promlayer as P
    from . import detail
    # this job's bar is linear (the run's bar gives the merge half of it)
    progress.bar_pivot = progress.bar_detail = 0.5
    base_lum = os.path.join(wd, P.CORONA_LUM)
    if not os.path.exists(base_lum):
        base_lum = os.path.join(wd, "hdr_lum.npy")
    rep = json.load(open(os.path.join(wd, "report.json")))
    o = rep.get("options") or {}
    kw = dict(denoise=o.get("denoise", "off"), earthshine=False,
              fnrgf_preset=o.get("fnrgf_preset", "published"), partialconv=bool(o.get("partialconv", True)))
    root = os.path.join(wd, SCRATCH)
    if os.path.isdir(root):
        shutil.rmtree(root)
    dirs = {"base": os.path.join(root, "base"), "noisy": os.path.join(root, "noisy")}
    try:
        for k, d in dirs.items():
            os.makedirs(d)
            for f in INPUTS:
                s = os.path.join(wd, f)
                if os.path.exists(s):
                    shutil.copyfile(s, os.path.join(d, f))
        progress.log("layer noise: the corona with and without the measured noise ...", 0.02)
        L = np.load(base_lum)
        N = np.load(nz)
        if N.shape != L.shape:
            raise RuntimeError(f"noise map {N.shape} and corona {L.shape} differ in size")
        np.save(os.path.join(root, "base_lum.npy"), L)
        np.save(os.path.join(root, "noisy_lum.npy"), (L + N).astype(np.float32))
        for k in dirs:
            np.save(os.path.join(dirs[k], "hdr_lum.npy"), np.load(os.path.join(root, f"{k}_lum.npy")))
        del L, N
        for i, (k, d) in enumerate(dirs.items()):
            progress.log(f"layer noise: building the layers on the corona {'as merged' if k == 'base' else 'plus the measured noise'} ...", 0.05 + 0.4 * i)
            with _fixed_corona(os.path.join(root, f"{k}_lum.npy")):
                detail.build_layers(d, _Quiet(progress, 0.05 + 0.4 * i, 0.45 + 0.4 * i, k), **kw)
        progress.log("layer noise: comparing the layers ...", 0.87)
        res = compare(wd, dirs["base"], dirs["noisy"], N_path=nz)
        json.dump(res, open(os.path.join(wd, OUT), "w"), indent=1)
        try:
            tiles(wd, dirs["base"], dirs["noisy"])
        except Exception as e:
            progress.log(f"[warn] layer noise tiles not drawn ({e})", None)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    short = summary(res)
    progress.log("[ok] layer noise: " + "; ".join(f"{s['name']} {s['text']}" for s in short), 1.0)
    return short


def _bands(x):
    out, prev = [], x
    for lo, hi in BANDS:
        g = ndimage.gaussian_filter(x, hi)
        out.append(prev - g)
        prev = g
    return out


def compare(wd, dbase, dnoisy, N_path=None):
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    Rmask = float(geo.get("Rmask", R))
    out = {"r": None, "band_px": [list(b) for b in BANDS], "layers": [],
           "note": "sigma of (layer on corona + noise) - (layer on corona), per ring and grain band; "
                   "'structure' is the base layer's own sigma in the same ring and band"}
    ring = keep = None
    nr = int(R_MAX / R_STEP) + 1
    for fn, name in LAYERS:
        pb, pn = os.path.join(dbase, fn), os.path.join(dnoisy, fn)
        if not (os.path.exists(pb) and os.path.exists(pn)):
            continue
        A = np.load(pb, mmap_mode="r")
        B = np.load(pn, mmap_mode="r")
        planes = [None] if A.ndim == 2 else list(range(A.shape[0]))
        for k in planes:
            a = np.asarray(A if k is None else A[k], np.float32)
            b = np.asarray(B if k is None else B[k], np.float32)
            if ring is None or ring.shape != a.shape:
                H, W = a.shape
                yy = (np.arange(H, dtype=np.float32) - cy)[:, None]
                xx = (np.arange(W, dtype=np.float32) - cx)[None, :]
                rr = np.sqrt(yy * yy + xx * xx) / R
                ring = np.minimum((rr / R_STEP).astype(np.int32), nr - 1)
                keep = (rr * R > Rmask + 3.0) & (rr < R_MAX)
                out["r"] = [round(float(x), 3) for x in np.arange(nr) * R_STEP + R_STEP / 2]
            d = b - a
            tot_n, _ = _ring_std(d, ring, nr, keep)
            tot_s, _ = _ring_std(a, ring, nr, keep)
            bn = [_ring_std(x, ring, nr, keep)[0] for x in _bands(d)]
            bs = [_ring_std(x, ring, nr, keep)[0] for x in _bands(a)]
            nm = name if k is None else f"{name} {k}"
            out["layers"].append({"file": fn, "plane": k, "name": nm,
                                  "noise": [None if not np.isfinite(v) else float(v) for v in tot_n],
                                  "structure": [None if not np.isfinite(v) else float(v) for v in tot_s],
                                  "noise_bands": [[None if not np.isfinite(v) else float(v) for v in x] for x in bn],
                                  "structure_bands": [[None if not np.isfinite(v) else float(v) for v in x] for x in bs]})
            del a, b, d
    return out


def summary(res, radii=(1.5, 2.5, 3.5)):
    """Per layer and distance: what the noise makes of the layer, against
    the layer's own structure, over all scales and at blotch size (4-16 px)."""
    out = []
    r = res.get("r") or []
    ib = [k for k, (lo, hi) in enumerate(BANDS) if lo >= 4.0]
    for L in res["layers"]:
        parts = []
        for r0 in radii:
            i = int(r0 / R_STEP)
            if i >= len(r):
                continue
            n, s = L["noise"][i], L["structure"][i]
            if n is None or not s:
                continue
            nb = float(np.sqrt(sum((L["noise_bands"][k][i] or 0.0) ** 2 for k in ib)))
            sb = float(np.sqrt(sum((L["structure_bands"][k][i] or 0.0) ** 2 for k in ib)))
            parts.append(f"{r0:g} R {100 * n / s:.0f}%" + (f" (blotch size {100 * nb / sb:.0f}%)" if sb > 0 else ""))
        if parts:
            out.append({"name": L["name"], "text": ", ".join(parts)})
    return out


def tiles(wd, dbase, dnoisy, T=160):
    """A small sheet: for a few layers, a tile at 2.5 R of the layer and of
    what it made of the noise, each on its own scale."""
    from PIL import Image
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    names = [n for n in ("mgn.npy", "fnrgf.npy", "band_detail.npy", "band_detail_fine.npy", "inner_detail.npy",
                         "pconv.npy") if os.path.exists(os.path.join(dbase, n))]
    y, x = int(cy - 2.0 * R * 0.7071), int(cx + 2.0 * R * 0.7071)
    cols = []
    for n in names:
        A = np.load(os.path.join(dbase, n), mmap_mode="r")
        B = np.load(os.path.join(dnoisy, n), mmap_mode="r")
        if A.ndim == 3:
            A, B = A[min(1, A.shape[0] - 1)], B[min(1, B.shape[0] - 1)]
        if not (T <= y < A.shape[0] - T and T <= x < A.shape[1] - T):
            continue
        a = np.asarray(A[y - T:y + T, x - T:x + T], np.float32)
        d = np.asarray(B[y - T:y + T, x - T:x + T], np.float32) - a
        s1 = float(np.percentile(np.abs(a - np.median(a)), 99)) or 1.0
        im1 = np.clip(0.5 + (a - np.median(a)) / (2 * s1), 0, 1)
        im2 = np.clip(0.5 + d / (2 * s1), 0, 1)          # the noise on the layer's own scale
        cols.append(np.vstack([im1, np.full((4, 2 * T), 0.1), im2]))
    if cols:
        sheet = np.hstack([np.hstack([c, np.full((c.shape[0], 4), 0.1)]) for c in cols])
        Image.fromarray((sheet * 255).astype(np.uint8)).save(os.path.join(wd, TILES))

