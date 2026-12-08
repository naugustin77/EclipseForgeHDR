"""Frame rotation: measured on the corona, corrected only where it is there.

On an equatorial mount the field does not turn, and on every set measured
(2026-11-24: eight sets, 5-87 s of totality) the frames lay within about
0.03 deg of each other, under 0.3 px at the Sun's edge. On an alt-az mount
the field turns about the guided point at

    15.04 deg/h x cos(latitude) x cos(azimuth) / cos(altitude),

which for a high Sun is half a degree a minute: 7 px at the edge of a 600 px
Sun over one minute of totality. Shifts cannot take that out.

How it is measured. The corona is cut into sectors round the Sun; each
sector's shift between two frames is found by phase correlation of the log,
high-passed corona; a full affine is fitted to the shifts. Its antisymmetric
part is the rotation; the symmetric part (the refraction oval, a scale) does
not bias it. The error comes from resampling the sectors (bootstrap).

When it is applied. Rotation is a property of time, so it is fitted as one
rate, rad per second, through the frames' clock times. It is applied only
when that rate stands ROT_MIN_SIG errors clear of zero AND it moves the Sun's
edge by ROT_MIN_LIMB_PX or more in some frame. Every set measured so far stays
below both, and is left exactly as it was.
"""
import math
import os

import numpy as np
from scipy import ndimage

ROT_MIN_SIG = 5.0          # the fitted rate, in errors
ROT_MIN_LIMB_PX = 0.3      # full-res px at the Sun's edge, in the frame furthest out
ROT_MAX_DEG = 6.0          # a measurement beyond this is not believed
RATE_MAX_DEG_MIN = 2.0     # the fastest field rotation looked for (alt-az, Sun 70 deg high)
FRAME_ERR_FLOOR = math.radians(0.03)   # a frame's turn is not known better than this (0.047 deg rms against two stars)
FRAME_MIN_PX = 2.0         # a frame this far (full-res px at the Sun's edge) off the fitted rate: turned in steps
REPOINT_FRAC = 0.01        # frames off a straight drift line by this share of the frame's long side: re-pointed
SIG_HP = 6.0               # px of the fitted image: structure finer than this is kept
SIG_LP = 1.5               # and the noise finer than this smoothed away


def enabled():
    return os.environ.get("ECLIPSEFORGE_NO_ROTATION", "") in ("", "0")


def bench_rate():
    """Bench only: ECLIPSEFORGE_ROTATE_TEST = deg per minute imposed on the
    frames as they are read, so the mechanics can be checked on a set that
    does not turn. None when unset."""
    v = os.environ.get("ECLIPSEFORGE_ROTATE_TEST", "")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def matrix(theta):
    """(y, x) rotation: the point q goes to M (q - C) + C."""
    c, s = math.cos(theta), math.sin(theta)
    return np.array([[c, -s], [s, c]], float)


def rotate(img, theta, cy, cx, dy=0.0, dx=0.0, order=3, mode="nearest", cval=0.0):
    """Shift by (dy, dx), then turn by theta about (cy, cx) of the shifted
    image, in one resample: out[o] = in[M^-1 (o - C) + C - d]."""
    Mi = matrix(-theta)
    C = np.array([cy, cx], float)
    off = C - Mi @ C - np.array([dy, dx], float)
    return ndimage.affine_transform(img, Mi, offset=off, order=order, mode=mode, cval=cval)


def rotate_bayer(a, theta, cy, cx, dy=0.0, dx=0.0, keep=None):
    """The same on a Bayer mosaic, each CFA plane on its own grid, so every
    photosite stays on its colour. (cy, cx), (dy, dx) in full-res px. `keep`
    marks clipped photosites: there the nearest value is used, never a
    spline of a clipped one."""
    Mi = matrix(-theta)
    C = np.array([cy, cx], float)
    d = np.array([dy, dx], float)
    out = np.empty_like(a)
    near = np.empty_like(a) if (keep is not None and keep.any()) else None
    for oy in (0, 1):
        for ox in (0, 1):
            o = np.array([oy, ox], float)
            # plane pixel p sits at full-res 2p + o
            off = (Mi @ o - o + C - Mi @ C - d) / 2.0
            out[oy::2, ox::2] = ndimage.affine_transform(a[oy::2, ox::2], Mi, offset=off,
                                                         order=3, mode="nearest")
            if near is not None:
                near[oy::2, ox::2] = ndimage.affine_transform(a[oy::2, ox::2], Mi, offset=off,
                                                              order=0, mode="nearest")
    if near is not None:
        out[keep] = near[keep]
    return out


def _hp(img, valid, s=4.0):
    L = np.log(np.maximum(img, 1e-6)).astype(np.float32)
    L = np.where(valid, L, 0)
    w = ndimage.gaussian_filter(valid.astype(np.float32), s)
    Lb = ndimage.gaussian_filter(L, s) / np.maximum(w, 1e-3)
    return np.where(valid, L - Lb, 0).astype(np.float32)


def valid_mask(img, sat, cy, cx, R, snr=15.0):
    """Corona pixels worth correlating: unclipped, well above the sky, 1.12-3.2 R."""
    H, W = img.shape
    yy, xx = np.ogrid[0:H, 0:W]
    rr = np.hypot(yy - cy, xx - cx) / R
    far = rr > 3.5
    sky = float(np.median(img[far])) if far.sum() > 1000 else float(np.percentile(img, 5))
    c = img[:min(200, H), :min(200, W)].astype(np.float32)
    noise = float(np.std(c - ndimage.uniform_filter(c, 5)))
    ok = (img - sky > snr * max(noise, 1e-6)) & (rr > 1.12) & (rr < 3.2)
    if sat is not None:
        ok &= ~ndimage.binary_dilation(sat, iterations=3)
    return ok, sky


def _coarse(A, B, ok, cy, cx, R, span_deg=ROT_MAX_DEG, step_deg=0.25):
    """The turn, to a quarter degree, that correlates best: a start for the
    sector fit, whose sector shifts are only good to a fraction of a patch."""
    r = int(3.2 * R) + 2
    y0, x0 = max(int(cy) - r, 0), max(int(cx) - r, 0)
    a = A[y0:int(cy) + r, x0:int(cx) + r]
    b = B[y0:int(cy) + r, x0:int(cx) + r]
    m = ok[y0:int(cy) + r, x0:int(cx) + r]
    f = max(1, int(R // 60))                       # about 60 px per Sun radius is plenty
    if f > 1:
        a = ndimage.uniform_filter(a, f)[::f, ::f]; b = ndimage.uniform_filter(b, f)[::f, ::f]
        m = m[::f, ::f]
    c = ((cy - y0) / f, (cx - x0) / f)
    best, bt = -2.0, 0.0
    for t in np.arange(-span_deg, span_deg + 1e-9, step_deg):
        th = math.radians(t)
        bb = rotate(b, th, c[0], c[1], order=1, mode="constant")
        mm = m & (rotate(m.astype(np.float32), th, c[0], c[1], order=0, mode="constant") > 0.5)
        if mm.sum() < 200:
            continue
        x, y = a[mm], bb[mm]
        cc = float(np.corrcoef(x, y)[0, 1])
        if cc > best:
            best, bt = cc, th
    return bt


def _gn(A, B, wA, okB, C, rr, p0, iters, sel=None):
    """Gauss-Newton fit of the turn and shift q = M(-theta)(o - C) + C + t that
    lays B on A: B(q) ~ A(o). p = (ty, tx, theta). A rigid fit: the frames
    share the atmosphere's oval and the scale, and freeing them lets the
    different clipping of two exposures pass for a scale. `sel` restricts the
    fit to a subset of the pixels (for the jackknife)."""
    H, W = A.shape
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    oy, ox = yy - C[0], xx - C[1]
    p = np.array(p0, float)
    for _ in range(iters):
        c, s_ = math.cos(p[2]), math.sin(p[2])
        M = np.array([[c, s_], [-s_, c]])
        off = np.asarray(C) - M @ np.asarray(C) + p[:2]
        Bw = ndimage.affine_transform(B, M, offset=off, order=1, mode="nearest")
        Ow = ndimage.affine_transform(okB.astype(np.float32), M, offset=off, order=0,
                                      mode="constant") > 0.5
        m = wA & Ow & rr
        if sel is not None:
            m &= sel
        if m.sum() < 500:
            return None
        gy, gx = np.gradient(Bw)
        gy, gx, r = gy[m], gx[m], (Bw - A)[m]
        y_, x_ = oy[m], ox[m]
        J = np.stack([gy, gx, gy * (-s_ * y_ + c * x_) + gx * (-c * y_ - s_ * x_)], 1).astype(np.float64)
        JTJ = J.T @ J
        dp = -np.linalg.solve(JTJ + 1e-9 * np.eye(3) * np.trace(JTJ), J.T @ r)
        p += dp
        if abs(dp[2]) < 1e-6 and np.hypot(dp[0], dp[1]) < 2e-3:
            break
    return p


def measure(ref, mov, ok_ref, ok_mov, cy, cx, R, iters=12, seed=1, coarse=True):
    """The turn (rad) that lays `mov` on `ref`, both already shifted onto each
    other, about (cy, cx) with Sun radius R (px of these images). Returns
    dict(theta, err, n) or None when the corona carries too little.

    A direct (Gauss-Newton) fit of an affine warp on the log, high-passed
    corona: every pixel of 1.25-3.0 R counts, and no sub-pixel peak has to be
    interpolated (sector phase correlation is pulled towards whole pixels and
    under-reads a turn by 10-20 %). Each image is high-passed under its OWN
    mask; a shared mask would print the same edges into both and pull the fit
    towards no turn. The error is a jackknife over eight sectors of the ring."""
    if (ok_ref & ok_mov).sum() < 2000:
        return None
    r = int(3.1 * R) + 4
    y0, x0 = max(int(cy) - r, 0), max(int(cx) - r, 0)
    y1, x1 = min(int(cy) + r, ref.shape[0]), min(int(cx) + r, ref.shape[1])
    f = max(1, int(round(R / 160.0)))              # about 160 px per radius is plenty
    def cut(img, ok):
        a, o = img[y0:y1, x0:x1].astype(np.float32), ok[y0:y1, x0:x1]
        if f > 1:
            h, w = a.shape[0] // f * f, a.shape[1] // f * f
            a = a[:h, :w].reshape(h // f, f, w // f, f).mean(axis=(1, 3))
            o = o[:h, :w].reshape(h // f, f, w // f, f).all(axis=(1, 3))
        return a, o
    a, oa = cut(ref, ok_ref)
    b, ob = cut(mov, ok_mov)
    C = ((cy - y0) / f - 0.5 * (f - 1) / f, (cx - x0) / f - 0.5 * (f - 1) / f)
    Rf = R / f
    # band-passed: the noise is smoothed BEFORE the warp, so that resampling
    # (which smooths a little more at a fractional position than at a whole
    # one) cannot make one position correlate better than another
    A = ndimage.gaussian_filter(_hp(a, oa, SIG_HP), SIG_LP)
    B = ndimage.gaussian_filter(_hp(b, ob, SIG_HP), SIG_LP)
    # the band-pass is unreliable within its own width of a mask edge
    _e = int(math.ceil(SIG_HP))
    oa = ndimage.binary_erosion(oa, iterations=_e); ob = ndimage.binary_erosion(ob, iterations=_e)
    H, W = A.shape
    yy, xx = np.ogrid[0:H, 0:W]
    rad = np.hypot(yy - C[0], xx - C[1]) / Rf
    ring = (rad > 1.25) & (rad < 3.0)
    t0 = _coarse(A, B, oa & ob, C[0], C[1], Rf) if coarse else 0.0
    p = _gn(A, B, oa, ob, C, ring, [0.0, 0.0, t0], iters)
    if p is None:
        return None
    th = float(p[2])
    ang = np.arctan2(xx - C[1], -(yy - C[0]))
    oct_ = ((ang + math.pi) / (2 * math.pi) * 8).astype(int) % 8
    ths = []
    for k in range(8):
        q = _gn(A, B, oa, ob, C, ring, p, 2, sel=(oct_ != k))
        if q is not None:
            ths.append(float(q[2]))
    if len(ths) < 6:
        return None
    ths = np.array(ths)
    err = float(math.sqrt((len(ths) - 1) / len(ths) * np.sum((ths - ths.mean()) ** 2)))
    if abs(th) > math.radians(ROT_MAX_DEG):
        return None
    # ty, tx: the shift fitted with the turn, in px of the images given. The
    # turn about (cy, cx) and this shift lay `mov` on `ref`: with `mov` moved
    # by s before the call, rotate(frame, theta, cy, cx, s - (ty, tx)) does both.
    return dict(theta=float(th), err=max(err, 1e-5), n=int((oa & ob & ring).sum()),
                shift_px=float(np.hypot(p[0], p[1]) * f), ty=float(p[0] * f), tx=float(p[1] * f),
                jack=[float(x) for x in ths])


def fit_rate(rows):
    """rows: (dt seconds, theta rad, err rad). The rate (rad/s) through zero,
    weighted, with outliers dropped; its error is widened by the scatter when
    the scatter is larger than the errors say. Returns dict or None."""
    rows = [(float(t), float(a), max(float(e), 1e-5)) for t, a, e in rows
            if t is not None and abs(t) > 1e-3]
    if not rows:
        return None
    t = np.array([r[0] for r in rows]); a = np.array([r[1] for r in rows])
    e = np.array([r[2] for r in rows])
    keep = np.ones(len(t), bool)
    for _ in range(3):
        w = 1.0 / e[keep] ** 2
        om = float(np.sum(w * a[keep] * t[keep]) / np.sum(w * t[keep] ** 2))
        res = (a - om * t) / e
        chi = float(np.sum(res[keep] ** 2) / max(keep.sum() - 1, 1))
        new = np.abs(res) < 4.0 * max(1.0, math.sqrt(chi))
        if new.sum() < max(1, (len(t) + 1) // 2) or (new == keep).all():
            break
        keep = new
    w = 1.0 / e[keep] ** 2
    om = float(np.sum(w * a[keep] * t[keep]) / np.sum(w * t[keep] ** 2))
    sig = float(1.0 / math.sqrt(np.sum(w * t[keep] ** 2)))
    if keep.sum() >= 2:
        res = (a[keep] - om * t[keep]) / e[keep]
        chi = float(np.sum(res ** 2) / max(keep.sum() - 1, 1))
        sig *= max(1.0, math.sqrt(chi))
    return dict(rate=om, err=sig, n=int(keep.sum()), of=len(t))


def decide(fit, dts, R_full):
    """(apply?, reason). dts: the time offsets the rate would be applied at."""
    if fit is None:
        return False, "not measured"
    worst = max((abs(fit["rate"] * d) for d in dts), default=0.0) * R_full
    sig = abs(fit["rate"]) / max(fit["err"], 1e-12)
    dpm = math.degrees(fit["rate"]) * 60.0
    if sig < ROT_MIN_SIG:
        return False, (f"{dpm:+.3f} deg/min ({sig:.1f} errors, {worst:.2f} px at the Sun's edge): "
                       f"not significant, left alone")
    if worst < ROT_MIN_LIMB_PX:
        return False, (f"{dpm:+.3f} deg/min ({sig:.1f} errors): {worst:.2f} px at the Sun's edge, "
                       f"too small to matter, left alone")
    return True, f"{dpm:+.3f} deg/min ({sig:.1f} errors), up to {worst:.1f} px at the Sun's edge"


def repoint_px(points):
    """How far the frames of one exposure lie off a straight drift line.
    points: (t seconds, y, x) of every frame, the reference frame included.
    A camera left alone drifts in a line (or not at all, when it tracks); one
    re-pointed by hand jumps. Returns the largest distance from the fitted
    line (same unit as y, x), or None with fewer than three frames."""
    pts = [(float(t), float(y), float(x)) for t, y, x in points if t is not None]
    if len(pts) < 3:
        return None
    t = np.array([q[0] for q in pts]); y = np.array([q[1] for q in pts]); x = np.array([q[2] for q in pts])
    if float(np.ptp(t)) < 1e-6:
        return float(np.max(np.hypot(y - y.mean(), x - x.mean())))
    A = np.stack([t - t.mean(), np.ones_like(t)], 1)
    ry = y - A @ np.linalg.lstsq(A, y, rcond=None)[0]
    rx = x - A @ np.linalg.lstsq(A, x, rcond=None)[0]
    return float(np.max(np.hypot(ry, rx)))


def frame_turns(rows, fit, R_full):
    """EACH FRAME ITS OWN TURN (2026-12-05), for a camera re-pointed by
    hand. Its roll then changes in steps, with the pointing, not at a rate:
    on a test set (fixed tripod, re-pointed twice) the roll measured
    from two stars 1400 px apart was constant within each pointing (0.02 deg)
    and stepped +0.76 and -1.68 deg between them; a rate through that leaves
    up to 0.9 deg, 10 px at the Sun's edge and 30 px at the stars. The turns
    measured on the corona (measure) agreed with the stars to 0.047 deg rms
    over 16 frames, although the rate fitted through them was "not
    significant".

    rows: [(key, dt, theta, err)] against the exposure's reference frame;
    fit: fit_rate() of the same rows, or None. When some frame lies clearly
    off the fitted rate (5 errors with the floor below, and FRAME_MIN_PX at
    the Sun's edge), every frame gets its own measured angle, where that
    angle is itself clear of zero. Returns ({key: theta}, sentence) or
    (None, sentence) when the rate describes the frames."""
    rate = float(fit["rate"]) if fit else 0.0
    off = []
    for k, dt, th, er in rows:
        res = float(th) - rate * float(dt)
        if abs(res) >= 5.0 * max(float(er), FRAME_ERR_FLOOR) and abs(res) * R_full >= FRAME_MIN_PX:
            off.append((k, res))
    if not off:
        return None, "the frames follow one rate"
    out = {}
    for k, dt, th, er in rows:
        ok = abs(float(th)) >= 5.0 * max(float(er), FRAME_ERR_FLOOR) and abs(float(th)) * R_full >= ROT_MIN_LIMB_PX
        out[k] = float(th) if ok else 0.0
    worst = max(abs(r) for _, r in off)
    return out, (f"{len(off)} of {len(rows)} frames lie up to {math.degrees(worst):.2f} deg "
                 f"({worst * R_full:.1f} px at the Sun's edge) off one rate: turned in steps")


def solve_turns(n, ref, links):
    """The turn of each of n exposures from pairwise measurements.
    links: [(i, j, theta, err)] with theta = turn[j] - turn[i] (rad).
    Weighted least squares with turn[ref] = 0 and the error floor; a link
    more than 4 scaled errors off the solution is dropped once. Returns
    (turns, per-link residuals, kept mask); exposures no link reaches come
    back as nan."""
    L = [(int(i), int(j), float(t), max(float(e), FRAME_ERR_FLOOR)) for i, j, t, e in links]
    if not L:
        return None
    keep = np.ones(len(L), bool)
    sol = None
    for _ in range(2):
        A, b, w = [], [], []
        for (i, j, t, e), kq in zip(L, keep):
            if not kq:
                continue
            r = np.zeros(n); r[j] = 1.0; r[i] = -1.0
            A.append(r); b.append(t); w.append(1.0 / e)
        r = np.zeros(n); r[ref] = 1.0
        A.append(r); b.append(0.0); w.append(1e3)
        A = np.array(A); b = np.array(b); w = np.array(w)
        sol = np.linalg.lstsq(A * w[:, None], b * w, rcond=None)[0]
        res = np.array([t - (sol[j] - sol[i]) for i, j, t, e in L])
        z = np.abs(res) / np.array([e for *_x, e in L])
        chi = float(np.sqrt(np.mean(z[keep] ** 2))) if keep.any() else 1.0
        new = z < 4.0 * max(1.0, chi)
        if (new == keep).all() or new.sum() < max(1, len(L) // 2):
            break
        keep = new
    touched = np.zeros(n, bool); touched[ref] = True
    # reached from the reference through kept links
    for _ in range(n):
        for (i, j, t, e), kq in zip(L, keep):
            if kq and (touched[i] or touched[j]):
                touched[i] = touched[j] = True
    out = np.where(touched, sol, np.nan)
    return out, res, keep


def contradicted(intra, k=4.0):
    """THE CAMERA TURNS, NOT ONE EXPOSURE (2026-12-01; the wide-field set,
    where one exposure measured -0.451 deg/min and the other two about 0).
    A real turn of the frames is the camera's, so every exposure turns alike.
    intra: {exposure: dict(rate_deg_min, err_deg_min, applied)} as the
    stacking measured each exposure within itself. Each turn applied is set
    against the weighted mean of the other exposures' measured rates; more
    than k combined errors apart and it is refused. Returns a list of
    (exposure, its rate, the others' rate, errors apart)."""
    out = []
    for s, v in intra.items():
        if not v.get("applied") or v.get("rate_deg_min") is None or not v.get("err_deg_min"):
            continue
        if v.get("per_frame"):       # turned frame by frame (re-pointed camera): no rate to compare
            continue
        oth = [(o["rate_deg_min"], o["err_deg_min"]) for t, o in intra.items()
               if t != s and o.get("rate_deg_min") is not None and o.get("err_deg_min")]
        if not oth:
            continue
        w = [1.0 / e ** 2 for _, e in oth]
        m = sum(r * wi for (r, _), wi in zip(oth, w)) / sum(w)
        em = (1.0 / sum(w)) ** 0.5
        d = abs(v["rate_deg_min"] - m) / math.hypot(v["err_deg_min"], em)
        if d > k:
            out.append((s, v["rate_deg_min"], m, d))
    return out


def altaz_rate(lat_deg, az_deg, alt_deg):
    """Field rotation on an alt-az mount, deg per minute (sign aside)."""
    return (15.041 / 60.0 * math.cos(math.radians(lat_deg)) * math.cos(math.radians(az_deg))
            / max(math.cos(math.radians(alt_deg)), 1e-3))
