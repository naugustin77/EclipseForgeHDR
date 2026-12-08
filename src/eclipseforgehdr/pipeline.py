"""Full pipeline: quality selection, alignment, calibration, HDR merge, layers.

All intermediate products are cached in <folder>/.eclipseforgehdr/ so re-renders
and exports don't repeat the heavy work.
"""
from __future__ import annotations
import os, json, time, math
import numpy as np
from scipy import ndimage
from .parallel import gaussian_filter as _pgauss   # scipy's, on several threads
from skimage.registration import phase_cross_correlation

from . import align

# A prominence link is trusted only while its anchors agree with each other.
# Measured on the reference set the spread stays under ~1.9 px out to 1/13 s
# and then climbs to 4-9 px as inner-corona glare swallows the prominences,
# so the gate sits just above the good regime rather than at a tier index.
PROM_MAX_SPREAD = 2.0
PROM_WEIGHT = 1.0


def _exp_name(s):
    # A broken or missing ExposureTime reaches here as 0 and used to raise
    # ZeroDivisionError from inside a log line (0.22.78).
    if not s or not np.isfinite(s) or s <= 0:
        return "unknown exposure"
    return f"1/{1 / s:.0f}s" if s < 0.4 else f"{s:g}s"


def input_fingerprint(folder):
    """Identity of the raw files a cached run was built from.

    The cache used to be validated on the render OPTIONS alone, so adding a
    frame to the folder, deleting a bad one, or replacing a file and pressing
    Start (without force) silently reused the previous stack -- and the report
    exported alongside it quoted the previous frame count.
    """
    from .raw import list_raws
    out = []
    for p in sorted(list_raws(folder)):
        try:
            st = os.stat(p)
            out.append([os.path.basename(p), int(st.st_size), int(st.st_mtime)])
        except OSError:
            out.append([os.path.basename(p), -1, -1])
    # frames forced in past the automatic checks change the stack as much as
    # an added file does (switched-off ones are already missing from the list)
    try:
        from .frameselect import fingerprint_extra
        out += fingerprint_extra(folder)
    except Exception:
        pass
    return out


def short_fingerprint(folder):
    """The same for the short-exposure subfolder (0.24 lab), which feeds the
    prominence layer: a replaced frame there reused the cached layer silently
    (audit 2026-10-10). [] when there is no such folder."""
    out = []
    try:
        for p in sorted(short_frames(folder)[1]):
            st = os.stat(p)
            out.append([os.path.basename(p), int(st.st_size), int(st.st_mtime)])
    except Exception:
        pass
    return out


def env_switches():
    """The ECLIPSEFORGE_* bisect switches in force, for the cache key: a stack
    made during an A/B used to be reused as a normal run afterwards (audit
    2026-10-10)."""
    return {k: v for k, v in sorted(os.environ.items())
            if k.startswith("ECLIPSEFORGE_") and v not in ("", "0")}


from .raw import (open_frame, list_raws, read_exif, demosaic_rggb,
                  demosaic as _demosaic,
                  cfa_clip_max, hot_pixel_map, repair_hot, read_camera_info,
                  isolated_hot, repair_at)
from . import report as _report
from . import __version__


# Where the detail stage begins, in the fractions the pipeline code writes
# (_BAR_PIVOT) and on the bar the user sees (_BAR_DETAIL). Timing on synthetic
# frames (see detail.py) puts the detail stage at 22 minutes on a 43 Mpx frame,
# so handing it the last 6.5% of the bar was never going to look like progress.
# Rather than renumber every frac in this file, the two scales are joined by one
# piecewise-linear map: everything before the pivot is compressed into
# 0.._BAR_DETAIL, everything after is stretched over the rest.
#
# 0.14.1 set _BAR_DETAIL to 0.78 on an assumption -- that stacking costs about
# 3.5x the detail stage -- because the stacking side had never been timed on real
# RAWs. The run-time summary added in the same release then measured it, on a
# 50-frame 14-tier bracket from a 45 Mpx body, 12m27s end to end:
#
#     141s  inner corona: raw pass
#     140s  inner corona: denoised pass
#      31s  MGN
#     ----
#     312s  = 42% of the run in the three NAMED detail steps alone
#
# The other eight detail steps are each below the report's 6th-slowest entry
# (21s), which brackets the whole stage between 42% and 64% of the run. So
# stacking and detail are roughly equal, not 3.5:1, and 0.78 was out by more
# than a factor of two: the bar reached 78% around the halfway mark and crawled
# the rest. 0.52 sits at the low end of the measured bracket, because a bar that
# lags is better than one that arrives at 100% and waits.
#
# One real dataset, so this is an estimate with a range, not a constant. It will
# move with frame count (more frames = more stacking) and with sensor size
# (detail grows faster than pixel count). The report now lists every step over a
# second, so the next few runs can narrow it without guesswork.
#
# A run that IMPORTS a finished HDR skips the stacking entirely, so the detail
# stage is nearly the whole job there; that path lowers bar_detail on its own
# Progress rather than pretending the first half of its bar meant something.
_BAR_PIVOT = 0.935
_BAR_DETAIL = 0.52


class Cancelled(Exception):
    """The user pressed Cancel. Raised from Progress.log at the next logged
    step, so a job stops between steps (a long single step finishes first)."""


# LOG LEVELS (2026-10-07). A message may start with a tag -- "[ok] ",
# "[warn] ", "[fail] ", "[odd] ", "[step] " -- which is stripped and kept as the
# line's level; the page colours the line by it. The tag rides inside the
# string so it passes through every log wrapper unchanged. Untagged lines are
# classified from their wording.
import re as _re
_LEVEL_TAG = _re.compile(r"^\[(ok|warn|fail|odd|step|info)\]\s*")
_LV_FAIL = _re.compile(r"\b(failed|error|exception|traceback|aborted)\b", _re.I)
_LV_WARN = _re.compile(r"\b(rejected|skipped|not written|not measurable|not used|"
                       r"falls? back|fell back|no usable|too dark|too few|warning|"
                       r"ignored|unavailable|missing)\b", _re.I)
_LV_OK = _re.compile(r"(^saved\b|^ready$|\b(done|complete|saved|written|built|repaired)\b)", _re.I)


def split_level(msg, level=None):
    """(message without its tag, level). See the note above."""
    msg = str(msg)
    m = _LEVEL_TAG.match(msg)
    if m:
        msg = msg[m.end():]
        level = level or m.group(1)
    if level:
        return msg, level
    # RED MEANS THE RUN STOPPED (2026-11-14). A line that merely mentions a
    # failure ("patch link failed", "... skipped (error)") while the run carries
    # on is orange: the run has a fallback for it. Red was read, rightly, as
    # "something broke" -- and a run that then carried on to a finished picture
    # taught the user that red can be ignored. Only an explicit [fail] tag is red,
    # and those lines are followed by a stop (RunStopped).
    if _LV_FAIL.search(msg):
        return msg, "warn"
    if _LV_WARN.search(msg):
        return msg, "warn"
    if msg.rstrip().endswith("..."):
        return msg, "step"
    if _LV_OK.search(msg):
        return msg, "ok"
    return msg, "info"


class Progress:
    """Log lines plus the two clocks the GUI needs to show it is alive.

    A progress bar alone cannot distinguish "working on a slow step" from
    "hung": the merge sits at one frac for minutes on a big set. t0 and t_line
    let the GUI say how long the run has been going and how long since anything
    last happened, which is the honest liveness signal -- a spinner on its own
    only proves the browser is alive.
    """

    def __init__(self):
        self.lines = []
        self.levels = []          # one per line: ok / warn / fail / odd / step / info
        self.stamps = []          # seconds since t0, one per line
        self.frac = 0.0
        self.done = False
        self.error = None
        self.t0 = time.time()
        self.t_line = self.t0
        self.bar_pivot = _BAR_PIVOT
        self.bar_detail = _BAR_DETAIL
        self.cancel_requested = False
        self.cancelled = False

    def cancel(self):
        """Ask the job to stop at its next logged step (see Cancelled)."""
        self.cancel_requested = True

    def bar(self, f):
        """Authored frac -> the frac the bar shows. See _BAR_DETAIL above."""
        f = float(np.clip(f, 0.0, 1.0))
        p, d = self.bar_pivot, self.bar_detail
        if f <= p:
            return f * (d / p)
        return d + (f - p) * (1.0 - d) / (1.0 - p)

    def log(self, msg, frac=None, level=None):
        msg, level = split_level(msg, level)
        self.t_line = time.time()
        self.lines.append(msg)
        self.levels.append(level)
        self.stamps.append(self.t_line - self.t0)
        if frac is not None:
            # never go backwards: a stage that reports a lower frac than one
            # already passed would make the bar jump back and read as a restart
            self.frac = max(self.frac, self.bar(frac))
        # every log line is a point where the job may stop; raised again on
        # every later line too, so a handler that logs and carries on stops there
        if self.cancel_requested:
            self.cancelled = True
            raise Cancelled("cancelled by the user")

    def elapsed(self):
        return time.time() - self.t0

    def since(self):
        return time.time() - self.t_line


def _fmt_dur(s):
    s = int(round(float(s)))
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def _timing_summary(progress, top=5, floor=1.0):
    """Where this run's wall time went, from the progress line timestamps.

    Every step announces itself before it works, so the cost of the step named
    by line i is the gap to line i+1.

    The first version of this reported only the six slowest, which was enough to
    show that the progress bar's split was wrong but not enough to say by how
    much: the named steps accounted for 42% of the run and everything else was
    only known to be "under 21 seconds each", bracketing the answer between 42%
    and 64%. So `steps` now carries every step over a second -- that is what
    makes the next run's weights a measurement instead of another estimate --
    while `slowest` stays short for the one-line log message.
    """
    lines = getattr(progress, "lines", None) or []
    st = getattr(progress, "stamps", None) or []
    if len(st) != len(lines) or len(st) < 3:
        return None
    def _label(m):
        return m.strip().rstrip(".:").split(",")[0][:52]

    durs = sorted(((st[i] - st[i - 1], lines[i - 1]) for i in range(1, len(st))),
                  key=lambda t: -t[0])
    steps = [[round(d, 1), _label(m)] for d, m in durs if d >= floor]
    if not steps:
        return None
    acc = sum(d for d, _ in steps)
    return {"total_s": round(st[-1], 1),
            "slowest": steps[:top],
            "steps": steps,
            # what the listed steps add up to, so a reader can see how much of
            # the run is accounted for rather than having to assume it is all
            "accounted_s": round(acc, 1)}


def load_big(path):
    """np.load, memory-mapped when the filesystem allows it.

    mmap keeps a 45 Mpx three-channel float32 out of RAM, and a plain read is
    the fallback when a filesystem will not map -- network drives and some
    exotic mounts genuinely refuse.

    WHAT THIS WAS ORIGINALLY WRITTEN FOR, AND WHY THAT WAS WRONG. A Windows
    tester reported

        sky gradient removal skipped ([Errno 22] Invalid argument:
        'C:\\Users\\...\\OneDrive\\Desktop\\...\\hdr_rgb.npy')

    and the OneDrive in that path was taken as the cause -- cloud-synced folders
    are known to refuse mmap. Two things later showed that was a coincidence.
    The folder was named that way but was an ordinary local one, not synced at
    all. And this fallback was already shipping when a second Windows run
    produced the same Errno 22 on a path with no OneDrive in it, which on its
    own rules out the load: if opening the map were what failed, the except
    below would have caught it.

    The real fault was at the other end of the same file -- `np.save` over a
    mapping still held open, which Windows refuses and POSIX allows. It is
    fixed where it happens, in `remove_sky_gradient` and
    `neutralise_corona_colour`. This function is kept because the fallback is
    cheap insurance for filesystems that really cannot map, but it never fixed
    the bug it was written for, and one folder's name is not evidence about the
    folder.
    """
    try:
        return np.load(path, mmap_mode="r")
    except (OSError, ValueError):
        return np.load(path)


def workdir(folder):
    from .brand import WORKDIR_NAME
    d = os.path.join(folder, WORKDIR_NAME)
    os.makedirs(d, exist_ok=True)
    from .oldnames import migrate_workdir
    migrate_workdir(d)
    return d


# ---------- helpers on half-res superpixel luma ----------

def half_luma(bayer):
    h, w = bayer.shape
    b = bayer[: h // 2 * 2, : w // 2 * 2].reshape(h // 2, 2, w // 2, 2)
    return b.mean(axis=(1, 3))


def find_disc(lum, target=520.0):
    """Locate the occulting disc from the LIMB EDGE, not from brightness.

    Returns (cy, cx, R) in the input's own pixels, or None.

    Why not brightness. The old centre estimator took the centroid of the
    brightest 0.05% of pixels. That is only the disc centre while the bright
    inner corona rings the disc evenly. When one sector dominates -- a big
    prominence, an active region, a lopsided inner corona -- every one of those
    pixels sits on the same arc and the centroid lands ON THE LIMB. Measured on
    the reference set: 646 px out on a 620 px disc, i.e. 1.04 R. The half-level
    fit downstream tolerates a seed up to 0.81 R off and fails past ~1.0 R, so
    that estimator was sitting a few percent from a cliff, and a 3% change in
    the limb ring (a flat-field correction) was enough to push it over. The
    result was a disc mask 1000 px from the Moon.

    What replaces it is geometric. The limb is a huge RELATIVE step -- 93x over
    ~20 px on the reference set -- while the corona's own falloff is smooth, so
    in log intensity the limb dominates the gradient no matter how the frame is
    exposed or how bright one side is. Strong-gradient pixels are collected and
    a circle is fitted to them with iterative trimming. Nothing here refers to
    the frame size, so it does not care whether the disc is 3% or 30% of the
    frame: the radius comes out of the data. The one thing demanded of the
    answer is that the inliers go most of the way ROUND, which is what stops a
    streamer edge or a frame border from passing as a limb.
    """
    h, w = lum.shape
    dec = max(1, int(round(min(h, w) / float(target))))
    s = np.asarray(lum[::dec, ::dec], np.float32)
    s = _pgauss(np.nan_to_num(s, nan=0.0, posinf=0.0, neginf=0.0), 1.5)
    lo = float(np.percentile(s, 1.0))
    span = float(np.percentile(s, 99.9)) - lo
    if not np.isfinite(span) or span <= 0:
        return None
    # log, floored well below the corona: a RELATIVE contrast measure, so it is
    # independent of exposure, of units and of the sky level
    L = np.log(np.maximum(s - lo, span * 1e-4) + span * 1e-4)
    gy, gx = np.gradient(L)
    g = np.hypot(gy, gx)

    # ...but relative contrast has unbounded variance as the signal goes to
    # zero, and `lo` is the 1st percentile of the WHOLE FRAME. When the disc is
    # darker than the sky and covers more than 1% of the picture -- true of any
    # imported stack whose sky sits well above black -- p1 lands INSIDE the
    # disc, so the flooring never flattens it and the shadow's own noise
    # becomes the strongest edge in the image. Measured on the first imported
    # stack that failed: the disc interior sat 23 units above the floor against
    # 2892 at the limb, yet produced 4548 strong-gradient pixels to the limb's
    # 2092, and the circle fit collapsed to R=37px on a 500px disc.
    #
    # So require SIGNAL as well as contrast: an edge means nothing where there
    # is no light on either side of it. This leaves a bright limb untouched
    # (weight 0.97 there) and takes the dark shadow's noise down fivefold.
    g *= (np.maximum(s - lo, 0.0) /
          (np.maximum(s - lo, 0.0) + 0.002 * span)).astype(np.float32)
    hs, ws = s.shape

    # Start from a wide bright mask -- not the extreme tail. Measured across the
    # sweep this lands 0-15 px from the centre, which is plenty to begin with.
    thr = float(np.percentile(s, 98.0))
    ys, xs = np.nonzero(s >= thr)
    if ys.size < 20:
        return None
    cy, cx = float(ys.mean()), float(xs.mean())

    # Then alternate: measure the radius from the azimuthal gradient profile
    # about the current centre, keep only the strong-gradient pixels in a band
    # around THAT radius, and refit the centre to them. Restricting to the band
    # is what makes this work at any disc size -- it is what stops streamers and
    # the corona's own falloff from being fitted along with the limb.
    def _from_seed(cy, cx):
        R = None
        for _ in range(4):
            Rn = _limb_radius_from_gradient(g, cy, cx, R or 0.25 * min(hs, ws))
            if Rn is None or not (2.0 < Rn < 0.48 * min(hs, ws)):
                return None
            R = Rn
            gthr = float(np.percentile(g, 96.0))
            yy = np.arange(hs, dtype=np.float32)[:, None] - cy
            xx = np.arange(ws, dtype=np.float32)[None, :] - cx
            rr = np.hypot(yy, xx)
            band = (g >= gthr) & (np.abs(rr - R) < max(0.25 * R, 3.0))
            py, px = np.nonzero(band)
            if py.size < 40:
                return None
            y = py.astype(np.float64)
            x = px.astype(np.float64)
            for _t in range(4):
                A = np.stack([2 * x, 2 * y, np.ones(x.size)], axis=1)
                try:
                    sol, *_ = np.linalg.lstsq(A, x * x + y * y, rcond=None)
                except np.linalg.LinAlgError:
                    return None
                ccx, ccy = float(sol[0]), float(sol[1])
                rad = sol[2] + ccx * ccx + ccy * ccy
                if not np.isfinite(rad) or rad <= 0:
                    return None
                cR = float(np.sqrt(rad))
                d = np.abs(np.hypot(x - ccx, y - ccy) - cR)
                keep = d <= max(2.0 * float(np.median(d)), 1.0)
                if keep.sum() < 40 or keep.all():
                    break
                x, y = x[keep], y[keep]
            if not (0 <= ccy < hs and 0 <= ccx < ws):
                return None
            cy, cx = ccy, ccx

        # Validate. Coverage alone is not enough: where the edge set is noise rather
        # than structure -- the short-exposure stack, whose fast tiers see nothing
        # outside the inner corona -- noise covers every azimuth and a meaningless
        # circle scores a full 360 degrees. The SCATTER of the inliers about the
        # circle is what separates them: measured on the reference set a real limb
        # sits at 0.04 R and the noise-fitted circles at 0.16-0.23 R.
        ang = np.arctan2(y - cy, x - cx)
        bins = np.zeros(36, bool)
        bins[((ang + np.pi) / (2 * np.pi) * 36).astype(int) % 36] = True
        med = float(np.median(np.abs(np.hypot(x - cx, y - cy) - cR)))
        if bins.mean() < 0.75 or med > max(0.10 * cR, 1.5):
            return None
        if not (0.008 * min(hs, ws) < cR < 0.48 * min(hs, ws)):
            return None
        return cy, cx, cR

    # MORE THAN ONE SEED (0.32.0). The bright-mask centroid is a good start
    # while the corona rings the disc evenly. With the Moon filling most of the
    # frame and one limb much brighter (a big prominence, frames near a
    # contact), it lands far towards that side and the loop settles on a
    # smaller circle inside the disc: R 343 for 627 on a test frame, 300 px
    # off. So the frame centre and the centroid of the strongest edges are
    # tried as well. The first seed's circle stands unless another is larger
    # and carries more edge all round -- the limb is the strongest and longest
    # closed edge in the frame.
    seeds = [(cy, cx), (hs / 2.0, ws / 2.0)]
    _gq = float(np.percentile(g, 99.0))
    gy_, gx_ = np.nonzero(g >= _gq)
    if gy_.size >= 20:
        seeds.append((float(gy_.mean()), float(gx_.mean())))
    best, best_sc, _rough = None, -1.0, None
    _a = np.linspace(0, 2 * np.pi, 360, endpoint=False)
    for k, (sy, sx) in enumerate(seeds):
        if best is not None and k > 0 and np.hypot(sy - best[0], sx - best[1]) < 0.05 * best[2]:
            continue
        r = _from_seed(sy, sx)
        if r is None:
            continue
        py = np.round(r[0] + r[2] * np.sin(_a)).astype(int)
        px = np.round(r[1] + r[2] * np.cos(_a)).astype(int)
        ins = (py >= 0) & (py < hs) & (px >= 0) & (px < ws)
        if ins.sum() < 90:
            continue
        # THE LIMB IS DARK INSIDE (0.32.0). In a long exposure the corona is
        # clipped out to well past the limb, and the plateau's outer edge is a
        # strong, larger closed edge too -- bright inside, dark outside. On a
        # synthetic disc clipped to 1.17 R with a lopsided corona the larger-
        # circle rule took it (R +6 %, centre 60 px off), and on a real 0.5 s
        # tier that put two frames 160 px off. A candidate counts only when the
        # light just outside it exceeds the light just inside on 3/4 of the rays.
        _pi = np.round(r[0] + 0.95 * r[2] * np.sin(_a)).astype(int)
        _xi = np.round(r[1] + 0.95 * r[2] * np.cos(_a)).astype(int)
        _po = np.round(r[0] + 1.05 * r[2] * np.sin(_a)).astype(int)
        _xo = np.round(r[1] + 1.05 * r[2] * np.cos(_a)).astype(int)
        _ok = ((_pi >= 0) & (_pi < hs) & (_xi >= 0) & (_xi < ws)
               & (_po >= 0) & (_po < hs) & (_xo >= 0) & (_xo < ws))
        _dark_in = (_ok.sum() >= 90
                    and float(np.mean(s[_po[_ok], _xo[_ok]] > s[_pi[_ok], _xi[_ok]])) >= 0.75)
        if not _dark_in:
            # NOT THROWN AWAY WHEN IT IS THE FIRST SEED'S (STACK_BUILD 12). The
            # first seed's circle is a rough one and the limb fit that follows
            # refines it: on a test set it came out 6-14 % too large and 20 px
            # off on the middle exposures (the fit then gave the limb to 0.8 px
            # rms). At 0.95 of such a radius the "inside" samples already lie
            # in the corona, the test failed, and the frame was left with no
            # disc at all: the Moon was placed per frame on 5 of 11 exposures
            # instead of 11, the merged limb went from 4 to 6 px and the colour
            # planes were not measured. It is kept as the fallback, used when
            # no seed gives a circle that is dark inside.
            if k == 0:
                _rough = r
            continue
        # edge strength summed round the circle: the limb is the strongest AND
        # the longest closed edge; a small bright knot has a strong edge too
        sc = float(np.mean(g[py[ins], px[ins]])) * float(ins.mean()) * float(r[2])
        # the first seed's circle stands unless another is LARGER and has more
        # edge: the failure being repaired is a circle settled inside the limb
        if best is None or (r[2] > 1.1 * best[2] and sc > best_sc):
            best, best_sc = r, sc
    if best is None:
        best = _rough
    if best is None:
        return None
    return best[0] * dec, best[1] * dec, best[2] * dec


def _limb_radius_from_gradient(g, cy, cx, R_hint):
    """Radius of the strongest closed edge about (cy, cx): the limb."""
    h, w = g.shape
    rmax = min(cy, h - 1 - cy, cx, w - 1 - cx)
    rmax = float(min(max(rmax, 4.0), 0.48 * min(h, w), 3.0 * max(R_hint, 1.0)))
    if rmax < 6:
        return None
    yy = np.arange(h, dtype=np.float32)[:, None] - cy
    xx = np.arange(w, dtype=np.float32)[None, :] - cx
    rr = np.hypot(yy, xx)
    m = rr < rmax
    idx = rr[m].astype(np.int32)
    tot = np.bincount(idx, weights=g[m].astype(np.float64), minlength=int(rmax) + 1)
    cnt = np.bincount(idx, minlength=int(rmax) + 1).astype(np.float64)
    prof = tot / np.maximum(cnt, 1.0)
    prof[:3] = 0.0
    prof[cnt < 8] = 0.0
    if not prof.any():
        return None
    k = int(np.argmax(prof))
    # parabolic interpolation on the peak, so the answer is not quantised to
    # whole decimated pixels
    if 0 < k < len(prof) - 1:
        a, b, c = prof[k - 1], prof[k], prof[k + 1]
        den = a - 2 * b + c
        if den != 0:
            k = k + 0.5 * (a - c) / den
    return float(k)


def find_center(lum):
    """Centre of the occulting disc. Edge geometry first, brightness only as a
    fallback -- and then over a wide bright mask, never the extreme tail.

    On the reference merged frame the centroid of the brightest 0.05% lands 646
    px from the centre; widening the mask to the brightest 2% brings it to 81
    px, and every value between 1% and 20% lands inside 170 px. The tail was the
    whole problem: it is the part of the distribution a single bright feature
    can own outright.
    """
    d = find_disc(lum)
    if d is not None:
        return d[0], d[1]
    sm = _pgauss(lum, 8)
    thr = np.percentile(sm, 98.0)
    ys, xs = np.nonzero(sm >= thr)
    if ys.size == 0:
        return lum.shape[0] / 2.0, lum.shape[1] / 2.0
    return float(ys.mean()), float(xs.mean())


def crop_around(img, cy, cx, size):
    h, w = img.shape
    y0 = int(np.clip(cy - size // 2, 0, max(h - size, 0)))
    x0 = int(np.clip(cx - size // 2, 0, max(w - size, 0)))
    return img[y0:y0 + size, x0:x0 + size], y0, x0


def _clipped_mean(frames, kappa):
    """Mean of aligned frames with a per-pixel outlier rejected.

    WHY NOT THE SAMPLE SIGMA, which is what kappa-sigma normally uses. With the
    frame counts an eclipse tier actually has, it cannot work: an outlier
    inflates the very sigma it is tested against. For three frames a, a, M the
    ratio |M - median| / sd is at most sqrt(9/2) = 2.12 NO MATTER HOW LARGE M
    IS, so a kappa of 3 rejects nothing, ever, and the option silently does
    nothing. That is how this was first written and the smoke test caught it.

    So the scale is a NOISE MODEL, not a sample statistic. Per tier, fit

        sigma^2(signal) = a * signal + b

    -- photon noise proportional to signal, read noise constant -- by taking a
    robust spread of the frame-to-median deviation in signal bins. A particle
    strike is a handful of pixels in millions, so it cannot move a binned
    median; the fit describes the clean population and the strike then sits far
    outside it. This is the same construction `raw.py::_outlier_flags` already
    uses to find hot photosites, for the same reason.

    Returns (mean, n_rejected).
    """
    # MEMORY. The first version held st, dev, t and a np.where copy at once --
    # four N x H x W float32 arrays, 8 GB for twelve full Bayer frames -- and
    # sorted the whole of t for one quantile. Now: st and ONE working array
    # that is dev, then |dev|, then t in place; the bin statistics and the
    # quantile come from a strided subsample (every 3rd / 4th photosite, still
    # millions of samples); the final mean multiplies st by the keep mask in
    # place. Peak is ~2.25 N frames. The result is the same to rounding -- the
    # subsampled quantile moves the cut by well under 1%.
    st = np.stack([np.asarray(f, np.float32) for f in frames], axis=0)
    med = np.median(st, axis=0)
    dev = st - med[None, :, :]
    # robust sigma per signal bin, from the deviations themselves
    lo = float(np.percentile(med, 1.0))
    hi = float(np.percentile(med, 99.9))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        del dev
        return (st.mean(axis=0).astype(np.float32), 0)
    nb = 24
    edges = np.linspace(lo, hi, nb + 1)
    np.abs(dev, out=dev)
    _ss = (slice(None), slice(None, None, 3), slice(None, None, 3))
    idx = np.clip(np.digitize(med[_ss[1:]], edges) - 1, 0, nb - 1)
    xs, ys = [], []
    flat_i = idx.ravel()
    flat_d = dev[_ss].reshape(len(frames), -1)
    for b in range(nb):
        sel = flat_i == b
        n = int(sel.sum())
        if n < 64:
            continue
        # median |deviation| over every frame in this bin -> sigma
        v = flat_d[:, sel]
        m = float(np.median(v))
        if not np.isfinite(m) or m <= 0:
            continue
        xs.append(0.5 * (edges[b] + edges[b + 1]))
        ys.append((1.4826 * m) ** 2)
    del flat_d, flat_i, idx
    if len(xs) >= 3:
        A = np.stack([np.asarray(xs, float), np.ones(len(xs))], axis=1)
        coef, *_ = np.linalg.lstsq(A, np.asarray(ys, float), rcond=None)
        a_, b_ = float(coef[0]), float(coef[1])
    else:
        a_, b_ = 0.0, float(np.median(ys)) if ys else 1.0
    var = np.maximum(a_, 0.0) * np.maximum(med, 0.0) + max(b_, 1e-6)
    # the deviation of a frame from the median of N frames is not the deviation
    # from the truth: the median itself carries noise, and with few frames that
    # is not negligible. Inflate the threshold by the median's own share.
    var *= (1.0 + 1.0 / max(len(frames) - 1, 1))
    # SELF-CALIBRATE THE CUT, because the sigma above is biased low and the size
    # of the bias depends on the frame count. The deviations are taken from the
    # MEDIAN of the frames, and for an odd count one frame IS the median, so a
    # third of the deviations at n = 3 are exactly zero. A median of |dev| over
    # that mixture under-estimates sigma, the threshold comes out too tight, and
    # the first version of this rejected 7.8% of frame-pixels at n = 3 against
    # the 0.27% a 3 sigma cut should reject -- clipping ordinary noise, which
    # biases the mean it is supposed to protect.
    #
    # Rather than derive the correction per frame count, take it from the data:
    # form t = |dev| / sigma_model and put the cut at whichever is larger,
    # `kappa` or the quantile of t that leaves the intended fraction outside.
    # Any constant error in sigma cancels, and a particle strike -- a handful of
    # pixels in millions, far out in the tail -- is nowhere near that quantile,
    # so it still gets cut. If the frames are clean the quantile lands at kappa
    # and nothing changes.
    _sig = np.sqrt(var, out=var)
    np.maximum(_sig, 1e-6, out=_sig)
    dev /= _sig[None, :, :]              # dev is now t
    del _sig, var
    # two-sided Gaussian tail beyond kappa
    from math import erfc, sqrt as _sqrt
    _p = erfc(float(kappa) / _sqrt(2.0))
    _q = float(np.quantile(dev[:, ::4, ::4], max(0.0, 1.0 - _p)))
    _cut = max(float(kappa), _q)
    keep = dev <= _cut
    # THE REJECTION GROWS AROUND A STRONG OUTLIER (2026-11-14). Measured
    # on a test set where something crossed the field during the 90 s of
    # repeated brackets (two points, 5000-36000 ADU over a sky of about 1000,
    # moving 13 px/s against the corona): per pixel, the cut took out the
    # cores and kept the faint edge around each, which lies inside the noise
    # cut. Fourteen frames of one tier left fourteen ring-shaped copies along
    # the path, 5 sd above the sky noise at their worst, and the detail
    # layers made them a visible trail. A satellite, aircraft, bird or
    # particle track behaves the same. So around every strong outlier the
    # rejection follows the connected pixels of that frame that still deviate
    # (t > GROW_LOW) and adds a small margin. On those 14 frames the trail
    # dropped to the noise, rejecting 0.09 % of frame-pixels instead of 0.04 %.
    _grow_rejection(dev, keep, _cut)
    del dev
    _clipped_mean.last_cut = (_cut, _q, _p)
    cnt = keep.sum(axis=0)
    keep |= (cnt == 0)[None, :, :]      # never reject every frame at a pixel
    cnt = np.maximum(keep.sum(axis=0), 1)
    nrej = int(keep.size - int(keep.sum()))
    st *= keep                          # in place: st is not needed afterwards
    out = (st.sum(axis=0) / cnt).astype(np.float32)
    del st, med, keep, cnt
    return out, nrej


#: GROWING THE REJECTION around strong outliers (_grow_rejection): a frame
#: pixel this many noise sigmas off the median seeds it; the connected pixels
#: of that frame above GROW_LOW sigmas are rejected with it, plus GROW_DIL px
#: all round. A connected patch that reaches GROW_PAD px from its seed is not
#: an object crossing the field (it is a difference between the frames, such
#: as the Moon's motion or a brightness change), so there only the seed and
#: its margin go.
GROW_SEED = 5.0
GROW_LOW = 1.5
GROW_DIL = 3
GROW_PAD = 48


def _grow_rejection(t, keep, cut):
    """Grow each frame's rejection (keep False) around its strong outliers,
    in place. t: N x H x W deviations in noise sigmas; cut: the cut used."""
    st8 = ndimage.generate_binary_structure(2, 2)
    seed_t = max(float(cut), GROW_SEED)
    H, W = t.shape[1:]
    for i in range(t.shape[0]):
        seeds = t[i] > seed_t
        if not seeds.any():
            continue
        lab, n = ndimage.label(seeds, structure=st8)
        for sl in ndimage.find_objects(lab):
            if sl is None:
                continue
            y0 = max(sl[0].start - GROW_PAD, 0); y1 = min(sl[0].stop + GROW_PAD, H)
            x0 = max(sl[1].start - GROW_PAD, 0); x1 = min(sl[1].stop + GROW_PAD, W)
            tw = t[i, y0:y1, x0:x1]
            sw = seeds[y0:y1, x0:x1]
            low_lab, nl = ndimage.label(tw > GROW_LOW, structure=st8)
            ids = np.unique(low_lab[sw])
            ids = ids[ids > 0]
            grown = sw.copy()
            if ids.size:
                comp = np.isin(low_lab, ids)
                # a patch that reaches the window's edge is not a small object
                touch = np.unique(np.concatenate([low_lab[0], low_lab[-1], low_lab[:, 0], low_lab[:, -1]]))
                big = np.isin(ids, touch)
                if big.any():
                    comp &= ~np.isin(low_lab, ids[big])
                grown |= comp
            grown = ndimage.binary_dilation(grown, structure=st8, iterations=GROW_DIL)
            keep[i, y0:y1, x0:x1] &= ~grown
    return keep


#: per-tier lunar limbs spread more than this fraction of R after alignment:
#: the run stops (the warning stays at 8 %)
LIMB_SPREAD_STOP_R = 0.20

#: The Moon moves against the Sun at up to about 0.6" a second, its radius is
#: about 900-1000": per second up to MOON_RATE_PER_R of its radius. Within one
#: tier the frames may differ by that over their time span, three times over,
#: plus MOON_MOVE_SLACK_R of the radius for placement error. Loose on purpose:
#: the stop is for frames that cannot belong together (on the test set that
#: needed it, more than a lunar radius), not for a rate that is a little off
#: (a synthetic test plants motion several times the real rate).
MOON_RATE_PER_R = 6.5e-4
MOON_MOVE_SLACK_R = 0.5


def _pfm_move_limit(pfm, use, ep):
    """The largest Moon motion (half-res px) the frames of one tier can show."""
    ts = [ep[p] for p in use if ep.get(p) is not None]
    span = (max(ts) - min(ts)) if len(ts) >= 2 else 0.0
    R = float(pfm.get("R") or 0.0)
    return R * (MOON_MOVE_SLACK_R + 3.0 * MOON_RATE_PER_R * span)


class RunStopped(RuntimeError):
    """The run stopped on purpose: the data cannot give a sound result with the
    settings as they are. The message says what is wrong and what to change;
    the page shows it as such, not as a crash. `fix`, when given, is the one
    setting to change ({"id": tab-2 control id, "value", "label"}): the page
    offers it as a button that sets it and starts again."""

    def __init__(self, msg, fix=None):
        super().__init__(msg)
        self.fix = fix


def _stop_message(s, move_px, limit_px, tier_mode=None):
    tm = str(tier_mode or "exposure").strip().lower()
    t = (f"{s:g} s" if s >= 1 else f"1/{round(1 / s):g} s") if s > 0 else str(s)
    msg = (f"Stopped: the frames of the {t} group do not show the same scene. The Moon would have "
           f"moved {move_px:.0f} px against the corona between them, but it can move at most about "
           f"{limit_px:.0f} px in the time they span. Stacking them would double the Moon and the "
           f"corona. ")
    if tm == "measured":
        msg += ("Tiers is set to \"By measured brightness\", which grouped frames of different "
                "exposures together. Set Tiers to \"By shutter speed\" in 2 Processing and start again.")
    elif tm == "frame":
        msg += "Check Tiers in 2 Processing and the frames in 1 Images, then start again."
    else:
        msg += ("A frame from another shoot or framing is probably in the folder: check the frames "
                "of this exposure in 1 Images (Frames) and switch the odd one off, then start again.")
    return msg


#: Kappa for the per-tier kappa-sigma combine. Loose on purpose: with two or
#: three frames the sample sigma is a poor estimate and a tight kappa starts
#: rejecting signal. The job is a particle strike, not trimming a distribution.
STACK_KAPPA = 3.0

#: Different window shapes on the two images of a correlation pair.
#:
#: OFF, against the literature, on measurement. Druckmullerova's master's thesis
#: sec. 4.2.2 p.57 recommends it -- an identical window is a feature both frames
#: carry in the same place, so it correlates with itself and pulls the peak
#: toward zero shift. The reasoning is sound and the effect is not measurable
#: here: rms error 1.524 -> 1.523 px and the zero-shift pull 0.200 -> 0.208 px,
#: i.e. nothing, or very slightly worse. A Hann window is smooth and makes no
#: sharp structure to correlate on, and on this sensor the zero-pull is
#: dominated by the dust and PRNU in the flat, not by the window. Kept as a
#: switch for data where the window really is the sharpest shared feature.
ASYM_WINDOW = False

#: p and q for the semi-phase correlation, as a fraction of max|F|.
#:
#: Druckmullerova's own value, from the real-data precision test in her master's
#: thesis sec. 4.7.2 that agrees with an independent lunar-centroid reference to
#: 0.40 px: "p = q = 0.01 % max{A_f1, A_f2}".
#:
#: NOT the optimum on our own bench, and taken anyway. Sweeping pq on tiers
#: built from the reference test set's corona and its own master flat (rms error on a known
#: injected shift, px):
#:
#:     pq      1e6*    1e-1   1e-2   1e-3   3e-4   1e-4   1e-5    0
#:     rms     1.414   1.443  1.355  1.248  1.193  1.187  1.174  1.174
#:     zero    0.119   0.089  0.080  0.055  0.041  0.041  0.041  0.041
#:        * pq huge is plain cross-correlation
#:
#: Monotone toward full whitening, so pq = 0 wins there by 1%. It is not taken,
#: because that fixture CANNOT represent the case 0.22.27 measured on real data,
#: where whitening lost by 66%: every tier in the fixture is built from the same
#: merged corona, so even the shortest carries full structure, while the real
#: 1/500 s tier carries almost none and full whitening hands it the same weight
#: as a well-exposed one. pq = 1e-4 sits on the plateau -- 1% off the fixture
#: optimum -- and unlike pq = 0 it has a noise floor, which is the protection
#: the real failure needs. Cheap insurance at the price of one percent.
SEMI_PQ = 1e-4


def _semi_phase_shift(a, b, pq=SEMI_PQ, upsample=20):
    """Shift between two images by SEMI-phase correlation.

    Master's thesis Def. 3.25-3.26:

        Z^{p,q} = F1 conj(F2) / ( (|F1| + p) (|F2| + q) )

    p and q are ADDITIVE constants, not exponents. That distinction is the whole
    value of the method: an exponent is scale-free, so a frequency bin carrying
    only noise gets whitened exactly as hard as one carrying the corona, while
    an additive p is a THRESHOLD in the units of the amplitude spectrum -- bins
    well above it whiten almost fully, bins below it barely at all. It is a
    noise floor on the whitening, which is precisely what our 0.22.27 test found
    missing when full whitening lost by 66%: whitening gave a nearly signal-free
    short tier the same weight as a well-exposed one.

    pq = 0 is full phase correlation; pq large tends to plain cross-correlation.

    Returns (shift, err) with the same sign convention and error scale as
    skimage's phase_cross_correlation, so it drops into the same network.
    """
    F1 = np.fft.fft2(np.asarray(a, np.float64))
    F2 = np.fft.fft2(np.asarray(b, np.float64))
    A1 = np.abs(F1)
    A2 = np.abs(F2)
    p = float(pq) * float(A1.max())
    q = float(pq) * float(A2.max())
    R = (F1 * np.conj(F2)) / ((A1 + p) * (A2 + q) + 1e-30)
    c = np.fft.ifft2(R).real
    del F1, F2, A1, A2, R
    j, i = np.unravel_index(int(np.argmax(c)), c.shape)
    pk = float(c[j, i])
    # parabolic sub-pixel on the wrapped neighbourhood
    def _sub(v0, v1, v2):
        den = v0 - 2 * v1 + v2
        return 0.5 * (v0 - v2) / den if abs(den) > 1e-30 else 0.0
    H_, W_ = c.shape
    dy = _sub(c[(j - 1) % H_, i], pk, c[(j + 1) % H_, i])
    dx = _sub(c[j, (i - 1) % W_], pk, c[j, (i + 1) % W_])
    sy = (j + dy + H_ // 2) % H_ - H_ // 2
    sx = (i + dx + W_ // 2) % W_ - W_ // 2
    # err in the spirit of skimage's: 1 - normalised peak, floored away from 0
    nrm = float(np.sqrt(np.mean(c * c))) * c.size ** 0.0
    err = float(np.clip(1.0 - pk / max(abs(pk) + 8.0 * nrm, 1e-30), 1e-3, 1.0))
    del c
    return np.array([sy, sx], float), err


def sharpness(crop, satmask):
    valid = ~ndimage.binary_dilation(satmask, iterations=3)
    hf = crop - _pgauss(crop, 2.0)
    sig = _pgauss(crop, 4.0)
    lvl = np.percentile(sig, 90)
    m = valid & (sig > 0.25 * lvl)
    if m.sum() < 1000:
        m = valid
    # A fully saturated crop leaves `valid` empty, and np.mean of an empty
    # slice is NaN (0.22.78). Every frame in the tier then scored NaN, and
    # "best" and "best half" selected by an ordering over NaN -- which is
    # arbitrary, and looked like a working choice. Zero is the honest score for
    # a frame with nothing measurable in it.
    if not m.any():
        return 0.0
    _v = float(np.mean(hf[m] ** 2)) / max(float(np.mean(sig[m])), 1e-6) ** 2 * 1e4
    return _v if np.isfinite(_v) else 0.0


def prep_pc(crop):
    x = np.log1p(np.clip(crop, 0, None))
    x = x - _pgauss(x, 30)
    return x * np.hanning(x.shape[0])[:, None] * np.hanning(x.shape[1])[None, :]


def pc_shift(ref, mov, upsample=20):
    sh, err, _ = phase_cross_correlation(prep_pc(ref), prep_pc(mov),
                                         upsample_factor=upsample, normalization=None)
    return sh, err


# INTRA-TIER ALIGNMENT LOCKS ON THE CORONA, NOT ON THE MOON (0.23.7).
#
# prep_pc above is a log image high-passed at 30 px with a Hann window and
# nothing else, and in a crop centred on the disc the strongest thing left
# after that high-pass is the lunar limb. So the frames of a tier were being
# registered on the Moon. That is right only while the Moon and the corona do
# not move against each other, and they do: the Moon crosses the corona at
# about 0.5"/s, 0.12 px/s on one test bracket, and a bracket shot round-robin
# spreads each tier's frames over the whole sequence -- 72 s on the test set
# that found this, i.e. up to 9 px of coronal motion INSIDE one tier average.
# Measured there: single raw frames put the limb at 1.75-2.0 px, the merge at
# 3.0 with the corona visibly blurred, and the lunar track across tiers read
# 0.02 px/s -- a Moon that does not move is a Moon every tier was locked to.
#
# The cross-tier aligner already does it right (prep_pair: log with a noise
# floor, a signal weight, 25 px high-pass). This is the same recipe with the
# limb band eroded out of the weight, so the correlation sees corona and
# prominences and never the edge. The Moon then smears inside a tier by the
# drift instead, which the disc margin absorbs: it follows the measured limb
# ramp. A window that carries too little corona for this -- the fastest tiers
# of a shallow bracket -- falls back to the old Moon lock, and says so.
#
# ECLIPSEFORGE_INTRA_LOCK=moon restores the old estimator for an A/B.
# 0.25.1 (2026-10-10): frames within a tier are added at their measured
# sub-pixel position (shift_bayer_subpixel), not rounded to 2 px. Set
# ECLIPSEFORGE_INTRA_EVEN=1 to stack the old way for an A/B.
INTRA_SUBPIXEL = os.environ.get("ECLIPSEFORGE_INTRA_EVEN", "") in ("", "0")
INTRA_LOCK_MIN_WEIGHT = 0.02      # fraction of the window that must carry corona
#: Cross-tier link on the corona alone (Moon taken out) is kept only when it
#: sits within this many half-res px of the Moon-included link. The Moon moves
#: ~0.3 px/s here, so two tiers 10 s apart can legitimately differ by ~3 px;
#: a corona-only link 20 px off is the correlation locking on nothing.
PAIR_CORONA_TOL = 4.0
# the moon-free cross-tier link is used only when its correlation peak stands
# this far above the rest of the surface (robust sigmas); see corona_shift_moonfree
MOONFREE_MIN_Q = 30.0
# LINKS CHECKED AGAINST THE MOON (2026-12-05): a link between two
# exposures may differ from what their Moons give by this much (half-res px)
# plus half the Moon's own travel between them (relative to the corona).
MOON_LINK_TOL = 3.0
# A CHANGE TO HOW THE STACK IS BUILT, INSIDE ONE VERSION (2026-11-12).
# The cache is reused while the options and the version match, so a fix to the
# alignment or the merge inside a version that is already installed was silently not
# applied to a folder already stacked (a test run reused a 90-minute-old stack
# and "nothing changed"). Bump this with any such change; the server compares
# it and re-stacks. 1: patch links first for every cross-tier pair.
# 4: HDR per bracket, a bracket with another Moon than the target's (bracketmode._moon_w_rows).
# 5: the clipped mean grows its rejection around strong outliers (_grow_rejection).
# 6: intra-tier window sized to the disc, impossible frame shifts caught, find_disc
#    tries more than one seed, one disc per tier (0.32.0).
# 7: frame discs from the limb fit; bursts of one exposure no longer split brackets,
#    so sets shot in bursts get the Moon placed per frame (0.32.0).
# 8: the Moon's speed is measured only on tiers that span time (0.32.0).
# 9: find_disc takes no circle that is bright inside (a clipped corona's edge),
#    and the intra-tier guard acts only on trustworthy discs (0.32.0).
# 10: large-Moon links; an exposure group with no link to the rest is tied in (0.32.0).
# 11: large Moon only: colour planes not measured on exposures whose Moon moves across the stack.
# 12: find_disc keeps the first seed's circle as the fallback (build 9 threw it away when it
#     was rough, leaving middle exposures of a multi-bracket set without a disc).
# 13: steady sky (only the longest steady stretch of totality stacked, in every
#     exposure; a ring counts when 90 % of its frames are clear), one reference
#     moment for every exposure with re-alignment on the corona, and the rotation
#     rule (a turn only one exposure shows is refused and the set stacked again).
#     None of these writes a cache key of its own, so a stack made before them
#     was reused as it stood (0.34.0, 2026-12-02).
# 14: frames shot outside totality left out (totality.py), tiers by camera
#     settings, links between exposures checked against the tiers' Moons
#     (2026-12-05).
# 15: an exposure with no link at all placed by its Moon (2026-12-05).
# 16: (withdrawn: one common turn rate inside the exposures, the wrong model).
# 17: camera re-pointed by hand: each frame turned and placed by its own pointing,
#     frames far apart counted only where they have data, the sky gradient refused
#     when it would run away anywhere in the frame (2026-12-05).
# 18: re-pointed sets: the turns between exposures only from the frames' rolls
#     (2026-12-06).
# 19: frames kept as their writer registered them are not moved by the corona
#     re-alignment (2026-12-07).
STACK_BUILD = 19
# The same threshold for the "mixed" setting, which is the user asking for the
# Moon wherever the corona is thin and the corona only where it is solid. The
# criterion is the MEASURED coverage of the pair's common corona, not the
# shutter speed: a fast tier of a bright corona can carry a lock and a slow
# tier under thin cloud may not, and coverage is what actually decides. On the
# test bracket the fast tiers sit near 0.06 and the mid tiers above 0.7, so
# 0.25 splits them the way "fast tiers on the Moon" intends.
INTRA_LOCK_MIXED_MIN = 0.25


def prep_corona(crop, sat, hp=25.0, erode=8):
    """prep_pair's recipe for one frame, with the Moon taken OUT of the
    picture rather than merely down-weighted. Returns (prepped, good mask).

    Down-weighting is not enough: the limb is a step of several natural-log
    units against coronal texture of a few tenths, so a weight that leaks one
    percent of it into the correlation still hands the lock to the Moon
    (measured on a synthetic pair: the eroded-weight version returned the
    Moon's shift on a fast-tier frame). So the disc and its ramp are filled
    with the corona's own smooth continuation (normalized convolution, the
    same fill detail.py uses for prominence patches) BEFORE the log and the
    high-pass, and there is no edge left to lock on.

    The signal floor is the frame's dark level plus five noise sigmas -- not
    the window median, which in a window full of corona sits in the corona.
    """
    if sat is None or sat.shape != crop.shape:
        sat = np.zeros(crop.shape, bool)
    c = np.clip(crop, 0, None).astype(np.float32)
    dark = float(np.percentile(c, 5))
    hp3 = c - _pgauss(c, 3)
    sig = 1.4826 * float(np.median(np.abs(hp3))) + 1e-6
    floor = dark + 5.0 * sig
    good = (~ndimage.binary_dilation(sat, iterations=4)) & (
        _pgauss(c, 3) > floor)
    good = ndimage.binary_erosion(good, iterations=erode)
    frac = float(good.mean())
    if frac <= 0.0:
        return None, None
    g = good.astype(np.float32)
    num = _pgauss(c * g, 20.0)
    den = _pgauss(g, 20.0)
    fill = num / np.maximum(den, 1e-4)
    c = np.where(good, c, fill)
    x = np.log1p(c / max(floor, 1e-3))
    # THE AZIMUTHAL MEAN ABOUT THE DISC GOES TOO (Druckmullerova, thesis sec.
    # 4.2: the lunar edge and the radial gradient are what hijack a corona
    # registration, and both are constant around a Sun-centred circle). The
    # fill above removes the step; the bowl the fill leaves -- lower than the
    # corona it continues, and bounded by the Moon -- is circular about the
    # disc, so subtracting the per-radius mean removes it as well, and the
    # corona's own radial falloff with it. What is left varies AROUND the
    # circle: streamers, plumes, prominences -- the Sun's, not the Moon's.
    # The centre is the hole in `good` itself; no other input needed.
    hole = ~good
    yy_, xx_ = np.nonzero(hole)
    if yy_.size:
        cy_, cx_ = float(yy_.mean()), float(xx_.mean())
        rr_ = np.hypot(np.arange(x.shape[0], dtype=np.float32)[:, None] - cy_,
                       np.arange(x.shape[1], dtype=np.float32)[None, :] - cx_)
        ri = np.minimum(rr_.astype(np.int32), 4095).ravel()
        n_ = np.bincount(ri, minlength=4096).astype(np.float64)
        s_ = np.bincount(ri, x.ravel().astype(np.float64), minlength=4096)
        prof = s_ / np.maximum(n_, 1)
        x = x - prof[ri].reshape(x.shape).astype(np.float32)
    x -= _pgauss(x, hp)
    # NOT weighted here. The weight must be the SAME function on both frames
    # of a pair -- see corona_shift -- or its envelope, which is centred on
    # each frame's own Moon, is itself a feature that moves with the Moon and
    # pulls the peak toward it (measured: a per-frame weight left the lock a
    # third of the way to the Moon on a fast-tier pair; a common one does not).
    return x.astype(np.float32), good


def _disc_consensus(lums, radii, centers, files, set_discs):
    """Refit frames whose find_disc radius is off the tier's (or the set's)
    median by more than 8 %, seeded with the agreeing frames' disc. Updates
    `radii` and `centers` in place, adds the tier's agreeing discs to
    `set_discs`, and returns the refitted frames."""
    good = [p for p in files if p in radii]
    rs = [radii[p] for p in good]
    ref = None
    if len(rs) >= 2:
        # the largest group of frames that agree on the radius (ties: the
        # larger disc -- a wrong fit settles INSIDE the limb, never outside)
        def _grp(r):
            return [q for q in good if abs(radii[q] - r) <= 0.08 * r]
        Rm = max(rs, key=lambda r: (len(_grp(r)), r))
        ok = _grp(Rm)
        Rm = float(np.median([radii[q] for q in ok]))
        if len(ok) >= 2:
            ref = (float(np.median([centers[p][0] for p in ok])),
                   float(np.median([centers[p][1] for p in ok])), Rm, ok)
    if ref is None and set_discs:
        a = np.array(set_discs, float)
        Rm = float(np.median(a[:, 2]))
        ok = [p for p in good if abs(radii[p] - Rm) <= 0.08 * Rm]
        ref = (float(np.median(a[:, 0])), float(np.median(a[:, 1])), Rm, ok)
    if ref is None:
        return []
    cy0, cx0, Rm, ok = ref
    fixed = []
    for p in files:
        if p in ok:
            continue
        try:
            f = fit_limb_rays(np.clip(lums[p], 0, None), cy0, cx0, Rm)
        except Exception:
            f = None
        if f is None or abs(float(f[2]) - Rm) > 0.05 * Rm:
            continue
        centers[p] = (float(f[0]), float(f[1]))
        radii[p] = float(f[2])
        fixed.append(p)
    for p in list(ok) + fixed:
        set_discs.append((centers[p][0], centers[p][1], radii[p]))
    return fixed


def _intra_window(shape, R=None):
    """Side of the intra-tier correlation window (half-res px).

    1200 px used to be fixed. With the Moon filling most of the frame (a disc
    of R 630 half-res on a test set) a 1200 px square round the disc is nearly
    all Moon: the corona is left in its four corners, where the Hann taper is
    zero, and the correlation has nothing to lock on. The window now reaches
    1.6 R from the centre when the disc is that large, up to the frame."""
    m = int(min(shape))
    sz = 1200
    if R is not None and R > 0:
        sz = max(sz, int(3.2 * float(R)))
    sz = min(sz, m)
    return sz - (sz % 2)


def _intra_guard_limit(R, span_s, sz):
    """Largest believable distance (half-res px) between a frame's corona
    shift and its disc shift inside one tier: the Moon's motion against the
    Sun over the span (three times the fastest rate, as the run stop uses),
    plus 3% R for the disc measurement, at least 8 px. None without a
    radius: then there is nothing to judge by."""
    if R is None or R <= 0:
        return None
    return max(8.0, float(R) * (0.03 + 3.0 * MOON_RATE_PER_R * float(span_s or 0.0)))


def corona_shift(ref, mov, sat_ref, sat_mov, upsample=20, lock=None):
    """Shift registering `mov` to `ref` on the corona. Returns (shift, err,
    mode) where mode is 'corona' or 'moon' (fallback).

    `lock` is the Intra-tier lock setting ("corona" or "moon"); the
    ECLIPSEFORGE_INTRA_LOCK environment variable still overrides it, so a
    run can be A/B'd without touching the toolbar.
    """
    _lk = (os.environ.get("ECLIPSEFORGE_INTRA_LOCK", "").strip().lower()
           or str(lock or "corona").strip().lower())
    if _lk == "moon":
        sh, err = pc_shift(ref, mov, upsample)
        return sh, err, "moon"
    _floor = INTRA_LOCK_MIXED_MIN if _lk == "mixed" else INTRA_LOCK_MIN_WEIGHT
    a, ga = prep_corona(ref, sat_ref)
    b, gb = prep_corona(mov, sat_mov)
    if a is None or b is None:
        sh, err = pc_shift(ref, mov, upsample)
        return sh, err, "moon"
    common = ga & gb
    if float(common.mean()) < _floor:
        sh, err = pc_shift(ref, mov, upsample)
        return sh, err, "moon"
    wgt = _pgauss(common.astype(np.float32), 5)
    wgt *= np.hanning(a.shape[0])[:, None] * np.hanning(a.shape[1])[None, :]
    sh, err, _ = phase_cross_correlation(a * wgt, b * wgt, upsample_factor=upsample,
                                         normalization=None)
    return sh, err, "corona"


# NOTE ON THE SIGN OF abs_shift (fixed in 0.8.8)
#
# phase_cross_correlation(ref, mov) returns the shift that must be APPLIED to
# `mov` to register it with `ref`. The network below solves for exactly that
# quantity per tier, so the shift is applied as-is: ndimage.shift(img, +shift).
#
# Every consumer used to negate it. That does not merely fail to align -- it
# leaves a residual of TWICE the true offset, which is worse than doing nothing.
# It went unnoticed because all six consumers negated it consistently, so the
# moon track, the moon-mask trial and the alignment-quality numbers were all
# computed in the same wrong frame and agreed with each other.
#
# Measured on the reference set, flipping to +shift:
#   moon-track scatter about the straight line   23.5 px -> 2.0 px
#   tier-to-tier variance at the limb            0.377  -> 0.073
#   tier-to-tier variance in the corona          0.165  -> 0.136
#   merged limb 20-80% transition                23.0px -> 15.5px
# The Moon's position in a corona-aligned frame is orbital motion and must lie
# on a straight line; 2 px of scatter is that line, 23 px was the bug.
#
# If you touch one of these, touch all of them.

def _moon_track(tier_moon, tier_time, progress, same_instant=False, rate_r=None):
    """Robust straight-line fit of the Moon's position and radius against time.

    In the corona-aligned frame the Moon's motion is smooth, monotonic and
    linear over one bracket -- it is orbital mechanics, not something that can
    jitter. So the per-tier limb measurements should lie on a line, and the
    scatter about that line is measurement error, not motion.

    Using the raw per-tier values as mask centres is what produced two lunar
    discs in 0.8.2: the scatter is 14-20 px and it clusters, so the exclusion
    discs land in two groups. Replacing each tier's value with the LINE's
    prediction removes that scatter by construction -- one bad measurement can
    no longer place a mask, it can only tug the fit, and the robust weighting
    stops it doing even that.

    `rate_r`: the Moon's speed against the Sun for this eclipse and place, in
    Moon radii per second (eclipses.moon_rate), when the site is known; the
    measured rate is checked against it.

    Returns {sec: (cy, cx, R)} predicted from the track, plus a stats dict.
    """
    ss = sorted(tier_moon)
    t = np.array([tier_time[x] for x in ss], float)
    # PER-FRAME MOON: every tier was stacked with its Moon at the same instant,
    # so there is no motion left between tiers and nothing to fit a rate on --
    # the "track" is one position, the robust centre of the tiers' fits.
    same_instant = bool(same_instant) and np.ptp(t) <= 0
    if np.ptp(t) <= 0 and not same_instant:
        t = np.arange(len(ss), dtype=float)

    def fit(v):
        w = np.ones_like(v)
        for _ in range(6):
            c = np.polyfit(t, v, 0 if same_instant else 1, w=w)
            r = v - np.polyval(c, t)
            sg = 1.4826 * np.median(np.abs(r - np.median(r))) + 1e-6
            w = 1.0 / np.maximum(np.abs(r) / (2.0 * sg), 1.0)
        return c, v - np.polyval(c, t)

    cy, ry = fit(np.array([tier_moon[x][0] for x in ss]))
    cx, rx = fit(np.array([tier_moon[x][1] for x in ss]))
    cr, _ = fit(np.array([tier_moon[x][2] for x in ss]))
    rate = 0.0 if same_instant else float(np.hypot(cy[0], cx[0]))
    span = rate * float(np.ptp(t))
    info = {"drift_px_per_s": rate, "drift_px_total": span,
            "scatter_y_px": float(np.std(ry)), "scatter_x_px": float(np.std(rx)),
            "time_base_s": float(np.ptp(t))}
    if same_instant:
        info["same_instant"] = True
        progress.log(f"lunar track: every tier holds the Moon of the same instant "
                     f"(placed per frame), scatter {np.std(ry):.1f}/{np.std(rx):.1f} px", None)
    else:
        progress.log(f"lunar track: {rate:.2f} px/s, {span:.0f} px over the bracket, "
                     f"scatter {np.std(ry):.0f}/{np.std(rx):.0f} px, time base {np.ptp(t):.0f} s", None)
    # THE RATE IS CHECKED AGAINST ORBITAL MECHANICS (0.23.8). The Moon crosses
    # the corona at 0.4-0.6 arcsec/s during totality (its own motion less the
    # Sun's, with the observer's parallax), and the plate scale follows from
    # the fitted lunar radius. A fit far off that is not measuring the Moon:
    # 0.02 px/s on one test bracket was every tier locked to the lunar edge,
    # and 1.49 px/s on the same bracket, once the tiers were on the corona,
    # was the 9.7 px cross-tier residual spread over a 7 s time base -- on a
    # round-robin bracket all tiers share nearly the same mean time, so the
    # line has almost no base to fit a slope on and any per-tier error is a
    # rate. Positions from the line are still fine; the RATE is not.
    #
    # THE EXPECTED RATE IS COMPUTED, NOT ASSUMED (2026-10-16, review question: "should it
    # not always measure?"). The rate is always the one measured above; the
    # expectation only judges it. With the site and the eclipse known it is
    # this eclipse at this place, from NASA's elements (eclipses.moon_rate),
    # times the measured lunar radius in px: 0.38 px/s for the reference test set,
    # which measured 0.42-0.44. Without a site it falls back to
    # 0.5 arcsec/s against a 1920 arcsec Moon, and only the gross checks run.
    _Rr = float(np.polyval(cr, float(np.median(t)))) if len(cr) else 0.0
    if _Rr > 0 and not same_instant:
        if rate_r:
            _exp = float(rate_r) * _Rr                # px/s, this eclipse at this place
            info["drift_expected_from"] = "eclipse elements at the site"
        else:
            _exp = 0.5 / (1920.0 / (2.0 * _Rr))      # px/s, a typical eclipse
            info["drift_expected_from"] = "typical (no site given)"
        progress.log(f"lunar track: {rate:.2f} px/s measured, {_exp:.2f} px/s expected "
                     + ("for this eclipse at this place" if rate_r else
                        "for a typical eclipse (no site given)"), None)
        info["drift_expected_px_per_s"] = _exp
        info["drift_fraction_of_expected"] = float(rate / _exp)
        # the rate is only worth a word when the line is longer than its own
        # scatter: with 1 px scatter on a 9 s base (one test set) the slope
        # is +-0.1 px/s and 0.08, 0.18 and 0.27 px/s are the same number
        _sig_rate = (max(float(np.std(ry)), float(np.std(rx)), 0.3)
                     / max(float(np.ptp(t)), 1e-6) * 2.0 / np.sqrt(max(len(ss), 2)))
        if rate_r and 0.3 * _exp <= rate < 0.7 * _exp and (_exp - rate) > 2.0 * _sig_rate:
            # a partial lock passed in silence before (audit 2026-10-10: 36 %
            # of the expected rate on the reference test set)
            progress.log(f"[odd] lunar track {rate:.2f} px/s is {100 * rate / _exp:.0f}% of the "
                         f"~{_exp:.2f} px/s expected: the cross-tier alignment may be partly "
                         f"locked to the lunar edge", None)
            info["rate_partial_lock"] = True
        if rate > 2.0 * _exp or rate < 0.3 * _exp:
            _why = ("tiers locked to the lunar edge"
                    if rate < 0.3 * _exp else
                    "fit follows the cross-tier alignment error"
                    + (f" ({np.ptp(t):.0f} s time base)"
                       if np.ptp(t) < 20.0 else ""))
            progress.log(f"[odd] lunar track {rate:.2f} px/s vs ~{_exp:.2f} px/s expected: "
                         f"{_why}; rate unreliable", None)
            info["rate_implausible"] = True
    # SCATTER THAT DWARFS THE TRACK MEANS THERE IS NO TRACK.
    #
    # A long-focal-length test run: "0.63 px/s, 6 px across the bracket; scatter
    # about the line 26/39 px". The Moon moved six pixels and the per-tier
    # measurements are forty pixels off a straight line -- the fit is describing
    # the alignment error, not the Moon. Printed, and nothing said so.
    #
    # Scaled against the Moon's own radius, which _moon_track has in `cr`: the
    # scatter of that run is 7.4% of R, where the other three real datasets sit at
    # 0.3%, 0.0% and 0.7%.
    _Rt = float(np.polyval(cr, float(np.median(t)))) if len(cr) else 0.0
    _sc = float(max(np.std(ry), np.std(rx)))
    if _Rt > 0 and _sc > max(0.02 * _Rt, 3.0):
        progress.log(
            f"[warn] lunar track scatter {_sc:.0f} px ({100 * _sc / _Rt:.0f}% of R) "
            f"vs {span:.0f} px lunar motion: track follows alignment error", None)
        info["track_scatter_bad"] = round(_sc, 1)
    info["_line"] = (cy, cx, cr)
    return {x: (float(np.polyval(cy, t[i])), float(np.polyval(cx, t[i])),
                float(np.polyval(cr, t[i]))) for i, x in enumerate(ss)}, info


# PER-FRAME MOON (2026-10-14). With repeated brackets the frames of ONE
# tier are spread over the whole of totality -- up to six minutes on a long eclipse -- and in
# the corona-aligned stack the Moon is in a different place in every one of
# them: 0.18 px/s half-res on one test set, 14 px over 79 s, about a
# fifth of the lunar radius over six minutes. Two things went wrong with that:
#
#  * the plain tier mean averaged lunar pixels into the corona near the limb,
#    on the side the Moon moved across -- a dark smear one Moon-motion wide;
#  * the per-frame brightness (transparency) gain was measured on the bright
#    corona, which on a short tier IS the limb zone, so a frame whose Moon had
#    moved off the bright side read up to 12 % brighter. Measured on that
#    set: 1.144 .. 1.044 on 1/1000 s with the zone in, 1.024 .. 0.974 with it
#    out -- the same as the 1/8 s tier, which is the real -5 % of a sinking Sun.
#
# So the Moon is fitted in every frame, carried into the reference frame's
# (corona) coordinates and put on a straight line against time. The gain is
# measured outside every frame's disc, and the tier is stacked as a weighted
# mean: outside the Moon of a common instant (the middle of the whole shoot)
# each pixel is averaged only from the frames in which it was uncovered, inside
# it only from the frames in which it was covered. Every tier then shows one
# sharp Moon at the same instant instead of a smear of seven.
_PFM_EPS = 1e-4


def _robust_line(t, v):
    w = np.ones_like(v)
    for _ in range(6):
        c = np.polyfit(t, v, 1, w=w)
        r = v - np.polyval(c, t)
        sg = 1.4826 * np.median(np.abs(r - np.median(r))) + 1e-6
        w = 1.0 / np.maximum(np.abs(r) / (2.0 * sg), 1.0)
    return c, r


def _frame_moon_fit(lum):
    """(cy, cx, R) of the Moon in one half-res frame, or None."""
    d = find_disc(lum)
    if d is None:
        return None
    f = fit_limb_rays(np.clip(lum, 0, None), d[0], d[1], d[2])
    if f is None:
        return None
    return float(f[0]), float(f[1]), float(f[2])


def _moonfree_log(c):
    c = np.clip(c, 0, None).astype(np.float32)
    dark = float(np.percentile(c, 5))
    sig = 1.4826 * float(np.median(np.abs(c - _pgauss(c, 3)))) + 1e-6
    x = np.log1p(np.maximum(c - dark, 0.0) / (5.0 * sig))
    return x, _pgauss(c, 3) > dark + 5.0 * sig


#: Nothing finer than this (half-res px, Gaussian sigma) enters the moon-free
#: correlation. See corona_shift_moonfree: THE SENSOR'S OWN PATTERN.
MOONFREE_LOWCUT = 1.5


def corona_shift_moonfree(ref, mov, sat_ref, sat_mov, mref, mmov, R,
                          hp=6.0, rin=1.15, upsample=20, with_q=False, lo=None):
    """Shift registering `mov` to `ref` on the corona, for frames whose Moons
    are in DIFFERENT places on the corona (repeated brackets). Returns the
    shift, or None when too little corona is left.

    corona_shift fills the disc and subtracts the per-radius mean about each
    frame's own Moon; with the Moon displaced against the corona that leaves a
    pattern that moves WITH the Moon, and the lock goes to it. Measured on
    one test set: the Moon's motion against the corona came out at
    75-85 % of what the star field gives (0.31 / 0.27 vs 0.35 px/s full-res),
    i.e. the corona smeared by the rest; on a real 1/8 s frame with a Moon
    displaced by up to 7 px half-res it returned the Moon's shift (97 % of
    the way) while this function was within 0.12 px.

    Here the lunar disc never enters any number. Each frame's log corona is
    high-passed by NORMALIZED convolution over its own valid pixels only
    (Moon out to 1.1 R and saturation removed first), and the correlation
    weight is common to both frames and leaves out 1.15 R about EITHER Moon.
    There is no lunar edge left to lock onto, filled or otherwise. The
    high-pass is 6 px: at 12 px the normalized filter still carried the shape
    of the masked disc 2 sigma out, past the 1.15 R margin, and the rate
    depended on which frame was the reference (0.24 vs 0.35 px/s on the
    same seven 1/1000 s frames); at 6 px all three choices of reference give
    0.35 on the 1/8 s tier, 0.31-0.36 on 1/1000 s.

    THE SENSOR'S OWN PATTERN (2026-11-10). A high-pass alone keeps the
    scale of one pixel, and at that scale two frames of one camera share what
    is not sky: the photosites' own response and offsets, the same in every
    frame and at the same place. With no flat it is the sharpest thing in the
    correlation, and it sits at zero shift. On a tracked repeated-bracket set
    the sky drifted 0.1 px/s across the sensor (a star: 6.9 px in 66 s, read
    on the bare frames) and this function returned 0.00 px for every pair,
    within a tier and across tiers, with a clear peak (q 160-230): the frames
    were stacked on the sensor, the corona and the stars smeared along 8 px,
    and the Moon's rate against the corona came out at 0.369 px/s where the
    eclipse elements give 0.274. (The rates quoted above, 0.35 "from the
    star field" included, were read on that set in that state.) With the
    band closed below at 1.5 px the same frames give the star's drift to
    0.005 px/s and the rate 0.287-0.299 px/s whichever frame is the
    reference; 1.5, 2 and 2.5 px agree, so nothing of the pattern is left
    to pull. The band's upper end stays at 6 px: at 8 and 10 px the pairs
    of a mid and a long tier lost their peak (q 15-19 and 5-9 against
    36-41), and that peak had been the pattern's (q 84-100 before)."""
    lo = MOONFREE_LOWCUT if lo is None else float(lo)
    a, oa = _moonfree_log(ref)
    b, ob = _moonfree_log(mov)
    H, W = a.shape
    yy, xx = np.ogrid[0:H, 0:W]
    ra = np.hypot(yy - mref[0], xx - mref[1])
    rb = np.hypot(yy - mmov[0], xx - mmov[1])
    sr = sat_ref if (sat_ref is not None and sat_ref.shape == a.shape) else np.zeros(a.shape, bool)
    sm = sat_mov if (sat_mov is not None and sat_mov.shape == a.shape) else np.zeros(a.shape, bool)
    ga = (oa & (ra > 1.1 * R) & ~ndimage.binary_dilation(sr, iterations=4)).astype(np.float32)
    gb = (ob & (rb > 1.1 * R) & ~ndimage.binary_dilation(sm, iterations=4)).astype(np.float32)
    def _nb(x, g, s_):
        return _pgauss(x * g, s_) / np.maximum(_pgauss(g, s_), 1e-3)
    # the band: below `hp`, and (the lower end, by the same normalized
    # convolution) nothing finer than `lo`
    a = ((_nb(a, ga, lo) if lo > 0 else a) - _nb(a, ga, hp)) * ga
    b = ((_nb(b, gb, lo) if lo > 0 else b) - _nb(b, gb, hp)) * gb
    common = (ga * gb) * ((ra > rin * R) & (rb > rin * R))
    if float(common.mean()) < 0.02:
        return None
    w = _pgauss(common.astype(np.float32), 3)
    w *= np.hanning(H)[:, None] * np.hanning(W)[None, :]
    sh, err, _ = phase_cross_correlation(a * w, b * w, upsample_factor=upsample,
                                         normalization=None)
    if not with_q:
        return float(sh[0]), float(sh[1])
    # HOW CLEAR THE PEAK IS: its height over the robust spread of the rest of
    # the correlation surface. A pair with little corona texture clear of the
    # Moons and of saturation (a long tier clipped far out, a short tier with
    # the corona in the noise) still returns a shift -- usually near zero, the
    # window's own -- and this is what tells it apart: 12-27 on such pairs of
    # the synthetic bracket against 170 on a good one; 22-90 on the reference set's frames.
    c = np.fft.fftshift(np.fft.ifft2(np.fft.fft2(a * w) * np.conj(np.fft.fft2(b * w))).real)
    iy, ix = np.unravel_index(int(np.argmax(c)), c.shape)
    m = np.ones(c.shape, bool)
    m[max(0, iy - 5):iy + 6, max(0, ix - 5):ix + 6] = False
    v = c[m]
    q = float((c[iy, ix] - np.median(v)) / (1.4826 * np.median(np.abs(v - np.median(v))) + 1e-12))
    return float(sh[0]), float(sh[1]), q


def patch_link(a, b, sat_a, sat_b, cy, cx, R, P=256, step=192,
               min_patches=12, max_iqr=1.0):
    """Shift registering tier `b` to tier `a` (half-res stacks, same frame), as
    the median of many small patch correlations over the whole frame; with the
    spread between patches, or None.

    FOR A PAIR THE WINDOW CANNOT LINK (0.30.2, 2026-11-12). prep_pair keeps
    pixels above the window's median plus five times its MAD -- on a frame the
    corona fills, that MAD is the corona's own fall-off, not noise, so only
    the inner corona passes, and a long tier has clipped exactly that: on one
    test stack (1.1 arcsec/px) the 1/4 s -> 0.6 s pair kept nothing inside
    1.38 R, 0.6 s being clipped to 1.52 R. Here a pixel counts when both tiers
    are unclipped (dilated 4 px) and the shorter one is five NOISE sigmas
    (from a 2 px high-pass) above its 5th percentile, 1.15 R or more from the
    Moon; each 256 px patch with 60 % such pixels gives a shift (log,
    high-passed at 4 px, phase correlation) and the median is the link.
    Measured on that stack's exported tiers: 167-209 patches per pair agreeing
    to 0.05 px, and a shift injected into the real 0.6 s tier recovered to
    0.05 px. (A whole-frame moon-free correlation tried first put the 0.6 s
    tier 10 px off -- consistent across 192 patches of the exported tiers.)"""
    a = np.asarray(a, np.float32); b = np.asarray(b, np.float32)
    H, W = a.shape
    sa = ndimage.binary_dilation(np.asarray(sat_a, bool), iterations=4)
    sb = ndimage.binary_dilation(np.asarray(sat_b, bool), iterations=4)
    u = ~(sa | sb)
    if int(u.sum()) < 10000:
        return None
    hpn = a - _pgauss(a, 2.0)
    nsig = 1.4826 * float(np.median(np.abs(hpn[u] - np.median(hpn[u]))))
    bg = float(np.percentile(a[u], 5))
    yy, xx = np.ogrid[0:H, 0:W]
    good = u & (_pgauss(a, 1.0) > bg + 5.0 * nsig) & (np.hypot(yy - cy, xx - cx) > 1.15 * R)
    del hpn, u

    def _hp(x):
        lx = np.log(np.maximum(x, 1e-6))
        return lx - _pgauss(lx, 4.0)
    ha, hb = _hp(a), _hp(b)
    sh = []
    for y0 in range(0, H - P + 1, step):
        for x0 in range(0, W - P + 1, step):
            g = good[y0:y0 + P, x0:x0 + P]
            if g.mean() < 0.6:
                continue
            w = _pgauss(g.astype(np.float32), 3)
            s_, _, _ = phase_cross_correlation(ha[y0:y0 + P, x0:x0 + P] * w,
                                               hb[y0:y0 + P, x0:x0 + P] * w,
                                               upsample_factor=20, normalization=None)
            sh.append(s_)
    if len(sh) < min_patches:
        return None
    sh = np.asarray(sh, float)
    med = np.median(sh, 0)
    iqr = np.subtract(*np.percentile(sh, [75, 25], axis=0))
    if (iqr > max_iqr).any() or not np.isfinite(med).all():
        return None
    return med, iqr, len(sh)


CROSS_BRACKET_GAP_S = 10.0    # tiers shot further apart than this are linked by bracket_link
CROSS_BRACKET_BANDS = ((6.0, 30.0), (4.0, 20.0))   # band-passes (px half-res); both must agree
CROSS_BRACKET_AGREE = 2.0     # px half-res between the two bands
CROSS_BRACKET_MAX_PAIRS = 5   # cross-bracket pairs measured (closest exposures first)
#: LARGE MOON (0.32.0): the Moon's diameter as a fraction of the frame's short
#: side from which the exposures are linked the large-Moon way (see run()).
#: The sets this was measured against sit at 15-37 %, the one that needs it at 63 %.
LARGE_MOON_FRAC = 0.5


def _bracket_link_band(fa, fb, ma, mb, hi):
    """One band of bracket_link: integer shift from a masked normalised
    cross-correlation at half the resolution (no wrap-around peak, no mask
    edge), refined by an upsampled phase correlation on the common pixels."""
    H, W = fa.shape
    q = 2

    def dn(x):
        return x[:H // q * q, :W // q * q].reshape(H // q, q, W // q, q).mean((1, 3))
    r = phase_cross_correlation(dn(fa), dn(fb),
                                reference_mask=dn(ma.astype(np.float32)) > 0.99,
                                moving_mask=dn(mb.astype(np.float32)) > 0.99)
    s0 = np.asarray(r[0] if isinstance(r, tuple) else r, float) * q
    fb2 = ndimage.shift(fb, s0, order=1, mode="constant")
    mb2 = ndimage.shift(mb.astype(np.float32), s0, order=0, mode="constant") > 0.5
    w = _pgauss((ma & mb2).astype(np.float32), hi / 2.0)
    s1, _, _ = phase_cross_correlation(fa * w, fb2 * w, upsample_factor=10, normalization=None)
    s1 = np.asarray(s1, float)
    return (s0 + s1) if np.hypot(*s1) <= 2 * q else s0


def bracket_link(a, b, sat_a, sat_b, moon_a, moon_b, k_moon=1.3):
    """Shift registering tier `b` to tier `a` when the two were shot far apart
    in time (another bracket), as (shift, disagreement px) or None.

    ACROSS BRACKETS THE FINE BANDS SEE THE SENSOR (2026-11-13). Two brackets of
    one test set, shot 62 s apart, had their framing moved by about (3, 33) px
    half-res. patch_link (log high-passed at 4 px, 256 px patches) linked
    every such pair at (0, 0) with a spread of 0 -- with one frame per tier the
    finest band of the faint corona is the sensor's own pattern (hot
    photosites, row noise), which does not move -- and the prominence anchors,
    whose windows hold the lunar limb, followed the Moon. The composite showed
    a prominence twice, about 65 px full-res apart. Here: hot photosites out
    (3x3 median), the pixels of both tiers unclipped (8 px margin) and five
    noise sigmas above the sky, both tiers' own Moons masked to 1.3 R, the log
    band-passed at 6-30 and at 4-20 px, a masked normalised cross-correlation
    over the whole frame per band; the link holds where the two bands agree
    to 2 px. Measured on that set's exported tiers: five cross-bracket pairs
    at (0.2-4.1, 32.8-35.2) px, which puts the Moon's travel between the
    brackets at 21.6 px full-res against 23 px from the eclipse elements;
    same-bracket pairs within 1.5 px of zero."""
    a = ndimage.median_filter(np.asarray(a, np.float32), 3)
    b = ndimage.median_filter(np.asarray(b, np.float32), 3)
    H, W = a.shape
    yy, xx = np.ogrid[0:H, 0:W]

    def good(x, sat):
        u = ~ndimage.binary_dilation(np.asarray(sat, bool), iterations=8)
        if int(u.sum()) < 50000:
            return None
        hp = x - _pgauss(x, 2.0)
        ns = 1.4826 * float(np.median(np.abs(hp[u] - np.median(hp[u]))))
        bg = float(np.percentile(x[u], 5))
        return u & (_pgauss(x, 1.0) > bg + 5.0 * ns)
    ga, gb = good(a, sat_a), good(b, sat_b)
    if ga is None or gb is None:
        return None
    for (my, mx, mr) in (moon_a, moon_b):
        mo = np.hypot(yy - my, xx - mx) > k_moon * mr
        ga &= mo
        gb &= mo
    la = np.log(np.maximum(a, 1e-6)); lb = np.log(np.maximum(b, 1e-6))
    del a, b
    out = []
    for lo, hi in CROSS_BRACKET_BANDS:
        ma = ndimage.binary_erosion(ga, iterations=int(hi / 2))
        mb = ndimage.binary_erosion(gb, iterations=int(hi / 2))
        if int(ma.sum()) < 20000 or int(mb.sum()) < 20000:
            return None
        fa = _pgauss(la, lo) - _pgauss(la, hi)
        fb = _pgauss(lb, lo) - _pgauss(lb, hi)
        out.append(_bracket_link_band(fa, fb, ma, mb, hi))
        del fa, fb, ma, mb
    d = float(np.hypot(*(out[0] - out[1])))
    if d > CROSS_BRACKET_AGREE or not np.isfinite(out[0]).all():
        return None
    return 0.5 * (out[0] + out[1]), d


def _frames_brightness(fr, info=None):
    """How bright each frame of one exposure is against the others:
    {path: (time, brightness / the exposure's median)}. When `info` is a
    dict, info["inner_R"] is the innermost ring that counted (Moon radii).

    `fr` is the pre-pass's own table {path: (time, lum, sat, (cy, cx, R))}.
    The corona is sampled on rings of 1.15-3.0 Moon radii round each frame's
    own Moon; only rings unclipped in every frame count, and a frame's figure
    is its rings' light added up against the same sum of the rings' medians
    over the frames. So no pixel selection depends on a frame's own
    brightness."""
    th = np.linspace(0.0, 2.0 * np.pi, 360, endpoint=False)
    sn, cs = np.sin(th), np.cos(th)
    rs = np.arange(1.15, 3.01, 0.1)
    ps = list(fr)
    V, C = [], []
    for p_ in ps:
        _e, lum, sat, m = fr[p_]
        H, W = lum.shape
        ys = m[0] + rs[:, None] * m[2] * sn[None, :]
        xs = m[1] + rs[:, None] * m[2] * cs[None, :]
        out = (ys < 0) | (ys > H - 1) | (xs < 0) | (xs > W - 1)
        yi = np.clip(np.rint(ys), 0, H - 1).astype(np.int64)
        xi = np.clip(np.rint(xs), 0, W - 1).astype(np.int64)
        v = lum[yi, xi]
        c = sat[yi, xi] | out
        V.append([float(np.median(v[k][~c[k]])) if int((~c[k]).sum()) > 180 else np.nan
                  for k in range(len(rs))])
        C.append(c.mean(axis=1))
    V, C = np.asarray(V, float), np.asarray(C, float)
    # a ring counts when it is clear in nearly every frame; a frame that clips
    # it (a contact frame, a bright prominence) is measured on the rest of the
    # rings. Requiring it clear in EVERY frame let one frame decide for all:
    # a contact frame clipping 3 % of the 1.15 R ring dropped that ring from
    # 83 frames of a test set, and the exposure's frames off their median fell
    # from 51 % to 12 %.
    use = (C < 0.02) & np.isfinite(V)
    ok = use.mean(axis=0) >= STEADY_RING_SHARE
    if int(ok.sum()) < 3:
        return {}
    med = np.array([np.median(V[use[:, k], k]) for k in np.flatnonzero(ok)])
    pos = med > 0
    if int(pos.sum()) < 3:
        return {}
    cols = np.flatnonzero(ok)[pos]
    med = med[pos]
    if info is not None:
        info["inner_R"] = round(float(rs[cols[0]]), 2)
    # the rings' light added up, so the bright inner corona decides, as in
    # the per-exposure rule this choice stands in for. (The median of the
    # rings' ratios follows the faint outer rings, where thin cloud ADDS
    # scattered light: seven 1/60 s frames of a test set read +15 to +22 %
    # in cloud that way, and -32 to -40 % by the light added up.) A frame
    # missing rings is set against the medians of the rings it has, and
    # needs rings holding at least half the light.
    U = use[:, cols]
    num = np.where(U, V[:, cols], 0.0).sum(axis=1)
    den = (U * med[None, :]).sum(axis=1)
    g = np.where(den >= 0.5 * float(med.sum()), num / np.maximum(den, 1e-12), np.nan)
    return {p_: (float(fr[p_][0]), float(g[i])) for i, p_ in enumerate(ps) if np.isfinite(g[i]) and g[i] > 0}


#: STEADY SKY (2026-11-27). A frame further than this from its exposure's
#: median brightness is what the per-exposure rule leaves out ...
STEADY_DROP = 0.15
#: ... and when at least this share of an exposure's frames is, the brightness
#: changed over the shoot (passing cloud) and the steady part is looked for
STEADY_TRIGGER = 0.20
#: steady: the 5th to 95th percentile of an exposure's frames within x1.22
STEADY_RANGE = 1.22
#: the steady part must hold at least this share of the measured frames
STEADY_MIN_SHARE = 0.25
#: a ring of the brightness measure counts when it is clear in this share of
#: an exposure's frames
STEADY_RING_SHARE = 0.9
#: an exposure whose measure starts further out than this (Moon radii; its
#: inner corona clipped) cannot see thin cloud: there cloud's dimming and the
#: light it scatters outward cancel. On a 120 mm test set the 1/8 s frames,
#: clear from 1.45 R, read 0.93-1.01 through cloud that dimmed the 1/60 s
#: frames to 0.67-0.80; the 1 s frames, clear from about 1.95 R, read cloudy
#: frames 1.11 against 0.84 clear. Such an exposure is named in the log; its
#: series still takes part (a flat one never narrows the window)
STEADY_INNER_MAX = 1.3


def _steady_window(series):
    """The longest stretch of the shoot in which every measured exposure's
    brightness is steady, when it is not steady over the whole shoot.

    series: {exposure: [(time, relative brightness), ...]} from
    _frames_brightness. Returns (t0, t1, info) or (None, None, info)."""
    S = {k: np.asarray(sorted(v), float) for k, v in series.items() if len(v) >= 5}
    info = {"measured": {("%g" % k): len(v) for k, v in S.items()}}
    if not S:
        return None, None, info
    off = {}
    for k, v in S.items():
        g = v[:, 1] / np.median(v[:, 1])
        off[k] = float(np.mean(np.abs(np.log(g)) > np.log(1.0 + STEADY_DROP)))
    info["off_share"] = {("%g" % k): round(x, 2) for k, x in off.items()}
    if max(off.values()) < STEADY_TRIGGER:
        return None, None, info
    T = np.unique(np.round(np.concatenate([v[:, 0] for v in S.values()]), 1))
    N = int(sum(len(v) for v in S.values()))
    best = None
    for i in range(len(T)):
        for j in range(len(T) - 1, i, -1):
            cnt, ok, lvl = 0, True, []
            for k, v in S.items():
                w = v[(v[:, 0] >= T[i] - 0.05) & (v[:, 0] <= T[j] + 0.05), 1]
                if len(w) < 3:
                    ok = False
                    break
                lo, hi = np.percentile(w, [5, 95])
                if lo <= 0 or hi / lo > STEADY_RANGE:
                    ok = False
                    break
                cnt += len(w)
                lvl.append(float(np.median(w) / np.median(v[:, 1])))
            if not ok:
                continue
            key = (cnt, float(np.mean(lvl)))
            if best is None or key > best[0]:
                best = (key, float(T[i]), float(T[j]), lvl)
            break            # windows from this start only get shorter
    if best is None:
        info["why"] = "no steady stretch"
        return None, None, info
    cnt = best[0][0]
    info.update(frames=cnt, of=N, level=[round(x, 3) for x in best[3]])
    if cnt < max(STEADY_MIN_SHARE * N, 3 * len(S)):
        info["why"] = "the steady stretch is too short"
        return None, None, info
    if cnt > 0.9 * N:
        info["why"] = "nearly the whole shoot is steady"
        return None, None, info
    return best[1], best[2], info


def _corona_polish(a, sa, b, sb, cy, cx, R, d0, search=8):
    """How far exposure stack `b`, placed on `a` by d0 (ndimage.shift
    convention), still lies off it on the corona: dict(dy, dx (px of these
    stacks, to ADD to d0), c0 (match as placed), c1 (best match), border) or
    None when there is too little corona to tell.

    The log corona, high-passed, is compared directly where both stacks are
    unclipped at 1.12-3.5 Moon radii: plain correlation over whole-pixel
    shifts of +-search (at about 80 px per Moon radius), then a parabola
    through the peak. No window taper and no phase whitening, so it holds
    where the link network's correlation did not."""
    f = max(1, int(round(float(R) / 80.0)))
    H, W = a.shape
    half = int(3.6 * R)
    y0, y1 = max(int(cy) - half, 0), min(int(cy) + half, H)
    x0, x1 = max(int(cx) - half, 0), min(int(cx) + half, W)
    y1 -= (y1 - y0) % f
    x1 -= (x1 - x0) % f
    if (y1 - y0) // f < 6 * search or (x1 - x0) // f < 6 * search:
        return None
    A = np.asarray(a[y0:y1, x0:x1], np.float32)
    SA = np.asarray(sa[y0:y1, x0:x1], bool)
    Y, X = np.meshgrid(np.arange(y0, y1, dtype=np.float32) - np.float32(d0[0]),
                       np.arange(x0, x1, dtype=np.float32) - np.float32(d0[1]), indexing="ij")
    B = ndimage.map_coordinates(np.asarray(b, np.float32), [Y, X], order=1, mode="nearest")
    SB = ndimage.map_coordinates(np.asarray(sb, np.float32), [Y, X], order=0, mode="constant", cval=1.0) > 0.5
    del Y, X
    if f > 1:
        h_, w_ = A.shape[0] // f, A.shape[1] // f
        A = A.reshape(h_, f, w_, f).mean(axis=(1, 3))
        B = B.reshape(h_, f, w_, f).mean(axis=(1, 3))
        SA = SA.reshape(h_, f, w_, f).any(axis=(1, 3))
        SB = SB.reshape(h_, f, w_, f).any(axis=(1, 3))
    yy, xx = np.mgrid[0:A.shape[0], 0:A.shape[1]]
    rr = np.hypot((yy * f + y0 + 0.5 * (f - 1)) - cy, (xx * f + x0 + 0.5 * (f - 1)) - cx) / float(R)
    ring = (rr > 1.12) & (rr < 3.5)
    del yy, xx, rr
    VA = ring & ~ndimage.binary_dilation(SA, iterations=4)
    VB = ~ndimage.binary_dilation(SB, iterations=4)
    if int((VA & VB).sum()) < 3000:
        return None

    def hp(im, v):
        fl = max(1e-3 * float(np.median(im[v])), 1e-9) if v.any() else 1e-9
        lg = np.log(np.maximum(im, fl))
        return lg - ndimage.gaussian_filter(lg, 6.0)
    HA, HB = hp(A, VA & VB), hp(B, VA & VB)
    n0, n1 = A.shape
    pd = int(search)
    core = (slice(pd, n0 - pd), slice(pd, n1 - pd))
    cc = np.full((2 * pd + 1, 2 * pd + 1), -1.0)
    for dy in range(-pd, pd + 1):
        for dx in range(-pd, pd + 1):
            sl = (slice(pd - dy, n0 - pd - dy), slice(pd - dx, n1 - pd - dx))
            m = VA[core] & VB[sl]
            if int(m.sum()) < 2000:
                continue
            u = HA[core][m]
            w = HB[sl][m]
            u = u - u.mean()
            w = w - w.mean()
            den = float(np.sqrt((u * u).sum() * (w * w).sum()))
            if den > 0:
                cc[dy + pd, dx + pd] = float((u * w).sum()) / den
    ky, kx = np.unravel_index(int(np.argmax(cc)), cc.shape)
    border = ky in (0, 2 * pd) or kx in (0, 2 * pd)
    sy = sx = 0.0
    if not border:
        c_ = cc[ky, kx]
        for ax in (0, 1):
            lo = cc[ky - 1, kx] if ax == 0 else cc[ky, kx - 1]
            hi = cc[ky + 1, kx] if ax == 0 else cc[ky, kx + 1]
            dn = lo - 2.0 * c_ + hi
            if lo > -1.0 and hi > -1.0 and dn < 0:
                o = float(np.clip(0.5 * (lo - hi) / dn, -0.5, 0.5))
                if ax == 0:
                    sy = o
                else:
                    sx = o
    return {"dy": float(f * (ky - pd + sy)), "dx": float(f * (kx - pd + sx)),
            "c0": float(cc[pd, pd]), "c1": float(cc[ky, kx]), "border": bool(border)}


_AP_PAIR_DT = 8.0          # s: an aperture pair is two frames shot this close in time
_AP_MIN_SPAN = 0.03        # the curve must vary this much across the frame to be worth a correction
_AP_MAX_SPREAD = 0.04      # the pairs must agree this well
_AP_GATE_FRAMES = 10       # reference-aperture frames whose Moons tell whether the camera was re-pointed


def _aperture_curve(fa, fb, epoch, expo, max_pairs=6):
    """THE LIGHT OF ONE APERTURE AGAINST ANOTHER, ACROSS THE FRAME (2026-12-06).

    A lens does not pass (f_ref / f)^2 times the light when its aperture
    changes, and not the same factor everywhere in the frame: opened up it
    vignettes more. On a test set (f/4 against f/5.6, 2.0x by the
    f-numbers) pairs of frames shot 1-6 s apart gave 1.61x at the frame's
    centre falling to 1.33x in its corners, the same curve in three
    pointings (1.1-1.9 % about a curve in the distance from the FRAME centre;
    2-7 % about one in the distance from the Sun), while shutter and ISO
    steps held to 1 % everywhere. One factor per exposure cannot express
    that: where the f/4 exposures took over, the merge stepped by up to 25 %
    (arcs and blocks round the Sun), and the per-channel fit, given a slope
    and an offset to explain a curve, set those exposures 50 % low in the
    outer field.

    fa, fb: frames at the aperture in question and at the reference
    aperture; epoch: {frame: s}; expo: {frame: seconds x ISO}. Pairs (a, b)
    shot within _AP_PAIR_DT are compared where both are unclipped and clear
    of the Moon, b moved onto a by their Moons, in 16 x 16 px blocks, binned
    by the distance from the frame centre (0 centre, 1 corner). Returns
    ((c0, c1, c2), info) with V(r) = c0 + c1 r^2 + c2 r^4 the light of
    aperture a over aperture b, or (None, reason)."""
    cand = []
    for a in fa:
        ta = epoch.get(a)
        if ta is None or not expo.get(a):
            continue
        near = [(abs(epoch[b] - ta), b) for b in fb if epoch.get(b) is not None and expo.get(b)]
        if near:
            dt, b = min(near)
            if dt <= _AP_PAIR_DT:
                cand.append((dt, a, b))
    cand.sort()
    if len(cand) < 2:
        return None, f"{len(cand)} pair(s) of frames shot within {_AP_PAIR_DT:.0f} s"
    nb = 12
    curves, pts, radii, long_half = [], [], [], 1.0

    def _blocks(path):
        rf = open_frame(path)
        b = rf.bayer
        h, w = b.shape
        k = 16
        hh, ww = h // k * k, w // k * k
        blk = b[:hh, :ww].reshape(hh // k, k, ww // k, k)
        lum2 = b[: h // 2 * 2, : w // 2 * 2].reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3)).astype(np.float32)
        return blk.mean(axis=(1, 3)).astype(np.float32), blk.max(axis=(1, 3)), float(rf.sat_level), _frame_moon_fit(lum2), (h, w)

    for dt, a, b in cand[:max_pairs]:
        try:
            A, Amax, sla, ma, shp = _blocks(a)
            B, Bmax, slb, mb, _ = _blocks(b)
        except Exception:
            continue
        if ma is None or mb is None or A.shape != B.shape:
            continue
        # half-res Moon positions -> blocks of 16 full-res px
        d = ((ma[0] - mb[0]) / 8.0, (ma[1] - mb[1]) / 8.0)
        Bs = ndimage.shift(B, d, order=1, mode="constant", cval=np.nan)
        Bm = ndimage.shift(Bmax.astype(np.float32), d, order=0, mode="constant", cval=np.inf)
        yy, xx = np.mgrid[0:A.shape[0], 0:A.shape[1]].astype(np.float32)
        rs = np.hypot(yy - ma[0] / 8.0, xx - ma[1] / 8.0) / max(ma[2] / 8.0, 1e-6)
        rf_ = np.hypot(yy - (A.shape[0] - 1) / 2.0, xx - (A.shape[1] - 1) / 2.0) / (0.5 * np.hypot(*A.shape))
        ok = (np.isfinite(Bs) & (Amax < 0.8 * sla) & (Bm < 0.8 * slb) & (A > 24.0) & (Bs > 24.0) & (rs > 1.35))
        if ok.sum() < 2000:
            continue
        ratio = A / np.maximum(Bs, 1e-6) / (expo[a] / expo[b])
        bi = np.clip((rf_ * nb).astype(int), 0, nb - 1)
        curves.append([float(np.median(ratio[ok & (bi == q)])) if (ok & (bi == q)).sum() >= 50 else np.nan
                       for q in range(nb)])
        pts.append((float(epoch[a]), float(ma[0]), float(ma[1])))
        radii.append(float(ma[2]))
        long_half = 0.5 * max(shp)
    if len(curves) < 2:
        return None, f"{len(curves)} usable pair(s)"
    # WAS THE CAMERA RE-POINTED BY HAND? Only there does the curve land at
    # another place of the picture in every pointing, where no correction per
    # exposure can follow it; the caller acts on that (info["repointed"]).
    # The pairs alone cannot tell: they come in a few bursts, and a line runs
    # through two bursts whatever happened between them (test set: 5 pairs in
    # 2 bursts, 12 px off a line with the camera moved twice). So the Moons
    # of up to _AP_GATE_FRAMES frames at the reference aperture, spread evenly
    # over the shoot, are added (discs within 10 % of the pairs' radius).
    from . import rotation as _rotm_
    _rm = float(np.median(radii)) if radii else None
    _seen = {round(t_, 3) for t_, _, _ in pts}
    _tb = sorted((float(epoch[b]), b) for b in fb if epoch.get(b) is not None)
    if _rm and len(_tb) > 0:
        _pick = sorted({int(round(i_)) for i_ in np.linspace(0, len(_tb) - 1, min(_AP_GATE_FRAMES, len(_tb)))})
        for i_ in _pick:
            t_, b = _tb[i_]
            if round(t_, 3) in _seen:
                continue
            try:
                mb = _blocks(b)[3]
            except Exception:
                continue
            if mb is not None and abs(mb[2] / _rm - 1.0) <= 0.10:
                pts.append((t_, float(mb[0]), float(mb[1])))
                _seen.add(round(t_, 3))
    _lin = _rotm_.repoint_px(pts)
    _repointed = bool(_lin is not None and _lin > _rotm_.REPOINT_FRAC * long_half)
    C = np.array(curves)
    npair = np.isfinite(C).sum(0)
    med = np.array([np.nanmedian(C[:, q]) if npair[q] >= 2 else np.nan for q in range(nb)])
    use = np.isfinite(med)
    if use.sum() < 6:
        return None, "the pairs cover too little of the frame"
    spread = float(np.nanmedian(np.nanmax(np.abs(C[:, use] / med[use] - 1.0), axis=0)))
    if spread > _AP_MAX_SPREAD:
        return None, f"the pairs disagree by {100 * spread:.0f} %"
    r = (np.arange(nb) + 0.5) / nb
    M = np.stack([np.ones(nb), r ** 2, r ** 4], 1)
    c = np.linalg.lstsq(M[use], med[use], rcond=None)[0]
    fit = M @ c
    rms = float(np.sqrt(np.mean((fit[use] / med[use] - 1.0) ** 2)))
    v0, v1 = float(c[0]), float(c.sum())
    info = {"pairs": int(len(curves)), "centre": round(v0, 3), "corner": round(v1, 3), "spread": round(spread, 4),
            "fit_rms": round(rms, 4), "repointed": _repointed, "bins": [None if not np.isfinite(x) else round(float(x), 3) for x in med]}
    if not (v0 > 0 and v1 > 0 and rms < 0.03):
        return None, "no smooth curve through the pairs"
    if abs(v1 / v0 - 1.0) < _AP_MIN_SPAN:
        return None, f"the same everywhere in the frame ({v0:.2f}x): nothing to level"
    return (float(c[0]), float(c[1]), float(c[2])), info


def _pfm_rate_prepass(paths, epoch, sz=1200, bright=None, bright_info=None, repointed_only=False):
    """The Moon's velocity against the corona (half-res px/s, (vy, vx)),
    measured ONCE on one tier before stacking, or (None, reason).

    It is one number for the whole shoot -- orbital motion -- and the tiers
    differ only in how well they can measure it. The shortest have a thin
    corona that the correlation cannot hold (synthetic: the rate collapsed to
    0.02 of 0.17 px/s), so it is measured on a middle tier, where the corona
    around the limb is bright and not yet clipped, and every tier is then
    placed with it. Frames are decoded bare for this (no flat, no hot-pixel
    map: isolated hot pixels are replaced by their 3x3 median, as they would
    otherwise pin the correlation to the sensor)."""
    fr = {}
    for p in paths:
        e = epoch.get(p)
        if e is None:
            return None, "no time stamp"
        rf = open_frame(p)
        b = rf.bayer
        sl = float(rf.sat_level)
        h, w = b.shape
        bb = b[: h // 2 * 2, : w // 2 * 2].reshape(h // 2, 2, w // 2, 2)
        lum = bb.mean(axis=(1, 3)).astype(np.float32)
        # hot pixels only (isolated, far above their 3x3 median); a plain
        # median filter also took the fine corona texture and moved the
        # rate 9 % (0.324 vs 0.357 px/s on a test set's 1/8 s tier)
        _md = ndimage.median_filter(lum, 3)
        _dv = lum - _md
        _mad = 1.4826 * float(np.median(np.abs(_dv))) + 1e-6
        lum = np.where((_dv > 8.0 * _mad) & (_dv > 0.3 * np.abs(_md)), _md, lum)
        del _md, _dv
        sat = (bb >= sl).any(axis=(1, 3))
        del rf, b, bb
        m = _frame_moon_fit(lum)
        if m is not None:
            fr[p] = (float(e), lum, sat, m)
    if bright is not None and len(fr) >= 3:
        # the frames' brightness against each other, for the steady-sky
        # choice (they are decoded here anyway)
        try:
            bright.update(_frames_brightness(fr, bright_info))
        except Exception:
            pass
    if len(fr) < 3:
        return None, f"Moon found in {len(fr)} of {len(paths)} frames"
    ps = sorted(fr, key=lambda q: fr[q][0])
    if repointed_only:
        # the second try (whole frame as the window) is for a camera re-pointed
        # by hand only: its Moons lie off one drift line
        from . import rotation as _rotm_
        _lin = _rotm_.repoint_px([(fr[q][0], fr[q][3][0], fr[q][3][1]) for q in ps])
        if _lin is None or _lin <= _rotm_.REPOINT_FRAC * max(fr[ps[0]][1].shape):
            return None, "the frames lie on one drift line (camera not re-pointed)"
    ref = ps[len(ps) // 2]                      # middle in time: shortest lags
    tr, lr, sr, mr = fr[ref]
    rc, y0, x0 = crop_around(lr, mr[0], mr[1], min(sz, min(lr.shape)))
    H, W = rc.shape
    t_, y_, x_ = [], [], []
    for p in ps:
        te, lu, sa, m = fr[p]
        if p == ref:
            d = (0.0, 0.0)
        else:
            mc = lu[y0:y0 + H, x0:x0 + W]
            if mc.shape != rc.shape:
                continue
            d = corona_shift_moonfree(rc, mc, sr[y0:y0 + H, x0:x0 + W], sa[y0:y0 + H, x0:x0 + W],
                                      (mr[0] - y0, mr[1] - x0), (m[0] - y0, m[1] - x0), mr[2])
            if d is None:
                continue
        t_.append(te); y_.append(m[0] + d[0]); x_.append(m[1] + d[1])
    if len(t_) < 3 or np.ptp(t_) <= 0:
        return None, "too few frames with corona clear of the Moon"
    t_ = np.asarray(t_)
    ly, ry = _robust_line(t_, np.asarray(y_))
    lx, rx = _robust_line(t_, np.asarray(x_))
    rms = float(np.sqrt(np.median(ry ** 2 + rx ** 2)))
    R = float(np.median([fr[q][3][2] for q in ps]))
    if rms > max(1.0, 0.005 * R):
        return None, f"Moon positions scatter {rms:.1f} px about the line"
    return (float(ly[0]), float(lx[0])), {"rms": rms, "n": len(t_), "span_s": float(np.ptp(t_)), "R": R}


def _frame_moon_track(fits, use, best, shifts, epoch, strict=True):
    """Moon centre of every frame of a tier in the reference frame's (corona)
    coordinates, half-res, fitted as a straight line against time. `fits` are
    the per-frame Moons in each frame's own coordinates.

    Returns (track, reason): track = {"ly", "lx" (polyfit lines), "R", "pts",
    "rms", "rate"} or None with the reason it was not used."""
    pts = []
    for p in use:
        e = epoch.get(p)
        if e is None:
            return None, "no time stamp"
        f = fits.get(p)
        if f is None:
            continue
        if p == best:
            dy, dx = 0.0, 0.0
        else:
            dy, dx = float(shifts[p][0]), float(shifts[p][1])
        pts.append((p, float(e), float(f[0]) + dy, float(f[1]) + dx, float(f[2])))
    if len(pts) < 2 or len(pts) < 0.6 * len(use):
        return None, f"Moon found in {len(pts)} of {len(use)} frames"
    t = np.array([q[1] for q in pts])
    if np.ptp(t) <= 0:
        return None, "all frames at the same second"
    ly, ry = _robust_line(t, np.array([q[2] for q in pts]))
    lx, rx = _robust_line(t, np.array([q[3] for q in pts]))
    R = float(np.median([q[4] for q in pts]))
    rr = np.hypot(ry, rx)
    rms = float(np.sqrt(np.median(rr ** 2)))
    rate = float(np.hypot(ly[0], lx[0]))
    # A frame aligned on the lunar edge instead of the corona puts its Moon on
    # the reference's, which is off the line. One such frame is tolerated (the
    # robust line ignores it); a tier that does not sit on a line is not used.
    if strict and rms > max(1.5, 0.01 * R):
        # (not strict: the rate comes from the pre-pass, and only the
        # per-frame Moons are needed from this tier)
        return None, f"Moon positions scatter {rms:.1f} px about the line"
    return {"ly": ly, "lx": lx, "R": R, "pts": pts, "rms": rms, "rate": rate}, ""


def _pfm_weight(shape, cy, cx, ty, tx, R, margin, soft=1.0):
    """Weight of one frame (Moon at cy, cx) in a stack whose Moon is to sit at
    ty, tx. Half-res.

    Each pixel is averaged from the frames that saw it in the SAME SITUATION
    as the target instant: d = distance outside this frame's limb, dt = the
    same for the target Moon, both clipped to +-margin, and the weight is a
    Gaussian in their difference (`soft` px). So: far outside the target limb
    every frame that is clear of its own limb counts; deep inside, every frame
    that is lunar there; and in the band of the limb itself only frames whose
    limb lay at the same distance -- which keeps the limb's own profile (seeing
    blur, chromosphere) the same all round. A first version took corona right
    up to the target limb wherever some frame was clear there: a step sharper
    than the real limb along the direction of motion and the natural profile
    across it, read by the limb fit as an oval (2 % of R on a small synthetic
    disc). Never exactly 0: a pixel no frame matches falls back to the plain
    mean."""
    H, W = shape
    w = np.ones(shape, np.float32)
    pad = R + margin + 4
    y0 = int(max(0, np.floor(min(cy, ty) - pad)))
    y1 = int(min(H, np.ceil(max(cy, ty) + pad) + 1))
    x0 = int(max(0, np.floor(min(cx, tx) - pad)))
    x1 = int(min(W, np.ceil(max(cx, tx) + pad) + 1))
    if y1 <= y0 or x1 <= x0:
        return w
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    m = float(max(margin, 1.0))
    dp = np.clip(np.hypot(yy - cy, xx - cx) - R, -m, m)
    dt = np.clip(np.hypot(yy - ty, xx - tx) - R, -m, m)
    ww = np.exp(-0.5 * ((dp - dt) / float(soft)) ** 2)
    w[y0:y1, x0:x1] = np.maximum(ww, _PFM_EPS)
    return w


# ONE MOON FOR A SINGLE PASS (2026-10-15). With the tiers placed on the
# corona (moon-free links), a bracket shot once through takes every tier's
# Moon from the moment that tier was shot: on the reference test set 27 px apart
# from 1/500 s to 1.6 s over 60 s. Each tier masked to its OWN disc then
# leaves the merged disc as the overlap of all of them, and next to the limb,
# where only the early short tiers are unclipped, its edge is ragged: run 22
# had slivers and holes over up to 17 px on half the limb, and the limb fit
# went from 0.55 to 2.04 px rms.
#
# So every tier is merged with the Moon of ONE instant: the time of the tiers
# that are unclipped at the limb, which are the ones that build it. A tier
# counts at a pixel only where it is clear of its own Moon AND the pixel is
# outside the target Moon; in the band of the limb itself (+-margin) only
# where its own limb lies at the same distance (the per-frame Moon's weight,
# _pfm_weight), so the limb keeps its natural profile all round instead of a
# cut along the direction of motion. ECLIPSEFORGE_ONE_MOON=0 switches it off.
ONE_MOON_MIN_PX = 3.0       # below this much lunar motion over the bracket it does nothing
ONE_MOON_LIMB_CLIP = 0.02   # a tier is "unclipped at the limb" below this clipped fraction


def _one_moon_target(track, tinfo, line, tier_time, sat_half, abs_shift, secs, progress):
    """The one instant every tier's Moon is placed at, or None.

    track: {sec: (cy, cx, R)} full-res, merge frame; line: (cy, cx, cr)
    polynomials in tier time. Returns {t, ty, tx, R, margin, soft, tiers}."""
    if os.environ.get("ECLIPSEFORGE_ONE_MOON", "").strip() == "0":
        progress.log("one Moon for all tiers: off (ECLIPSEFORGE_ONE_MOON=0)", None)
        return None
    if line is None or len(track) < 3:
        return None
    span = float(tinfo.get("drift_px_total") or 0.0)
    if span < ONE_MOON_MIN_PX:
        return None
    clip = {}
    for s in secs:
        if s not in track or tier_time.get(s) is None:
            continue
        cyt, cxt, Rt = (v / 2.0 for v in track[s])
        ady, adx = abs_shift[s]
        cy, cx = cyt - ady, cxt - adx          # this tier's own frame
        sh = sat_half[s]
        H, W = sh.shape
        r1 = 1.06 * Rt
        y0, y1 = int(max(0, cy - r1 - 2)), int(min(H, cy + r1 + 3))
        x0, x1 = int(max(0, cx - r1 - 2)), int(min(W, cx + r1 + 3))
        if y1 <= y0 or x1 <= x0:
            continue
        yy, xx = np.ogrid[y0:y1, x0:x1]
        rr = np.hypot(yy - cy, xx - cx)
        ann = (rr >= Rt + 1.0) & (rr < r1)
        if ann.sum() < 100:
            continue
        clip[s] = float(sh[y0:y1, x0:x1][ann].mean())
    if not clip:
        return None
    good = [s for s in clip if clip[s] < ONE_MOON_LIMB_CLIP]
    if not good:
        good = [min(clip, key=clip.get)]
    t = float(np.median([tier_time[s] for s in good]))
    ty = float(np.polyval(line[0], t))
    tx = float(np.polyval(line[1], t))
    R = float(np.polyval(line[2], t))
    out = {"t": round(t, 2), "ty": ty, "tx": tx, "R": R,
           "margin": max(8.0, 0.02 * R), "soft": 2.0,
           "tiers": [float(s) for s in sorted(good)],
           "span_px": round(span, 1), "used": True}
    progress.log(f"one Moon for all tiers: the Moon of {t:.0f} s into the bracket, "
                 f"from the {len(good)} tier(s) unclipped at the limb "
                 f"({', '.join(_exp_name(s) for s in sorted(good))}); "
                 f"the tiers' own Moons span {span:.0f} px", None)
    return out


def _one_moon_apply(own, dt, cy, cx, ty, tx, R, margin, soft, feather=4.0, inset=1.0):
    """Multiply a tier's own-disc weight `own` (in place) by the target-Moon
    terms. dt: distance to this tier's Moon centre (same grid as `own`)."""
    H, W = own.shape
    pad = R + margin + 2 * feather + 4
    y0 = int(max(0, np.floor(min(cy, ty) - pad)))
    y1 = int(min(H, np.ceil(max(cy, ty) + pad) + 1))
    x0 = int(max(0, np.floor(min(cx, tx) - pad)))
    x1 = int(min(W, np.ceil(max(cx, tx) + pad) + 1))
    if y1 <= y0 or x1 <= x0:
        return own
    yy = np.arange(y0, y1, dtype=np.float32)[:, None]
    xx = np.arange(x0, x1, dtype=np.float32)[None, :]
    dg = np.sqrt((yy - ty) ** 2 + (xx - tx) ** 2)
    m = float(max(margin, 1.0))
    dq_raw = dg - R
    dp = np.clip(dt[y0:y1, x0:x1] - R, -m, m)
    dq = np.clip(dq_raw, -m, m)
    match = np.maximum(np.exp(-0.5 * ((dp - dq) / float(soft)) ** 2), _PFM_EPS)
    # THE LIMB BAND IS NOT CUT (2026-10-15, export 25). A hard target disc is
    # the same factor in every tier's weight, so the merge's normalisation
    # cancels its feather: the corona ran at full value to R-1 and stopped, a
    # one-pixel step of 0.15-0.19 in the export with the limb's own soft
    # profile cut off. So within +-margin of the target limb nothing is cut:
    # the tiers whose own limb lies at the same distance (`match`) bring the
    # limb's whole profile, its dark side included. The merge is empty only
    # deeper than margin inside the target disc (under the Moon layer), and a
    # tier's own Moon excludes it only beyond margin outside the target limb.
    inner = np.clip((dq_raw + m) / feather, 0.0, 1.0)
    win = own[y0:y1, x0:x1]
    own_eff = np.where(dq_raw >= m, win, 1.0)
    own[y0:y1, x0:x1] = (own_eff * inner * match).astype(own.dtype)
    return own


def _up2(w, shape):
    u = np.repeat(np.repeat(w, 2, axis=0), 2, axis=1)
    if u.shape != tuple(shape):
        u = np.pad(u, ((0, max(0, shape[0] - u.shape[0])),
                       (0, max(0, shape[1] - u.shape[1]))), mode="edge")[:shape[0], :shape[1]]
    return u


def _moon_mask_helps(stacks_half, sat_half, secs, cal, abs_shift,
                     track, progress, min_gain=0.15, one_moon=None):
    """Decide by measurement whether per-tier lunar masking improves the merge.

    Merges the half-res luminance twice and compares. Masking is accepted only
    if ALL of these hold:

      * the merged limb's 20-80% width improves by `min_gain`;
      * the limb FIT stays healthy -- circle-fit rms no worse than 1.5x. This
        is the criterion that discriminates: on the reference set good masking
        costs 1.3x rms while the broken two-disc case costs 3.5x;
      * no pixel just outside the disc loses every contributing tier.

    The fit-health test is the one that matters and the one 0.8.2 lacked. Bad
    masking does not blur the limb, it breaks the disc into pieces -- which
    reads as a SHARPER edge on any width metric while the circle fit falls
    apart. Sharpness alone rewards exactly the failure it should reject.
    """
    if len(track) < 4:
        return False, {"verdict": "too few usable per-tier limb fits"}
    H, W = stacks_half[secs[0]].shape
    yv = np.arange(H, dtype=np.float32)
    xv = np.arange(W, dtype=np.float32)

    def build(mask):
        acc = np.zeros((H, W), np.float32)
        wsum = np.zeros((H, W), np.float32)
        for s in secs:
            a = stacks_half[s].astype(np.float32) / np.float32(s * cal[s])
            ady, adx = abs_shift[s]
            g = (~sat_half[s]).astype(np.float32)
            a = ndimage.shift(a, (ady, adx), order=1, mode="nearest")
            g = ndimage.shift(g, (ady, adx), order=1, mode="nearest", cval=0)
            w = np.float32(s) * _pgauss(g, 10)
            if mask and s in track:
                cyt, cxt, Rt = (v / 2.0 for v in track[s])
                dt = np.hypot(yv[:, None] - cyt, xv[None, :] - cxt)
                own = np.clip((dt - (Rt - 0.5)) / 2.0, 0.0, 1.0)
                if one_moon is not None:
                    _one_moon_apply(own, dt, cyt, cxt, one_moon["ty"] / 2.0,
                                    one_moon["tx"] / 2.0, Rt,
                                    one_moon["margin"] / 2.0, one_moon["soft"] / 2.0,
                                    feather=2.0, inset=0.5)
                w = w * own
            acc += w * a
            wsum += w
        return acc / np.maximum(wsum, 1e-9), wsum

    m0, _ = build(False)
    m1, w1 = build(True)
    cy0 = float(np.median([track[s][0] for s in track])) / 2.0
    cx0 = float(np.median([track[s][1] for s in track])) / 2.0
    if one_moon is not None:
        cy0, cx0 = one_moon["ty"] / 2.0, one_moon["tx"] / 2.0
    # the track measured the radius on every tier; use it rather than a frame
    # fraction, which is a statement about focal length
    _r0 = float(np.median([track[s][2] for s in track])) / 2.0
    if not np.isfinite(_r0) or _r0 <= 0:
        _r0 = 0.10 * min(m0.shape)
    f0 = fit_limb_rays(np.clip(m0, 0, None), cy0, cx0, _r0, decim=1)
    f1 = fit_limb_rays(np.clip(m1, 0, None), cy0, cx0, _r0, decim=1)
    if f0 is None or f1 is None:
        return False, {"verdict": "limb fit failed on one of the trial merges"}
    a = align.limb_transition_width(np.clip(m0, 0, None), f0[0], f0[1], f0[2])
    b = align.limb_transition_width(np.clip(m1, 0, None), f1[0], f1[1], f1[2])
    if not a or not b:
        return False, {"verdict": "limb width not measurable"}
    w_off, w_on = a["limb_width_med"] * 2.0, b["limb_width_med"] * 2.0
    gain = (w_off - w_on) / max(w_off, 1e-6)
    rms_ratio = f1[3] / max(f0[3], 1e-6)
    dR = abs(f1[2] - f0[2]) / max(f0[2], 1e-6)
    r = np.hypot(yv[:, None] - f0[0], xv[None, :] - f0[1])
    ring = (r > f0[2] * 1.02) & (r < f0[2] * 1.6)
    if one_moon is not None:
        # the disc is the target Moon's, not the unmasked merge's: around the
        # unmasked fit the ring would start inside the target disc, which is
        # meant to be empty, and count it as holes. And a weight floored at
        # _PFM_EPS on a short tier is ~1e-7, not a hole: compare against the
        # tier weights themselves.
        _ty, _tx, _tR = one_moon["ty"] / 2.0, one_moon["tx"] / 2.0, one_moon["R"] / 2.0
        r = np.hypot(yv[:, None] - _ty, xv[None, :] - _tx)
        ring = (r > _tR * 1.02) & (r < _tR * 1.6)
        hole = float((w1[ring] <= 0.0).mean())
    else:
        hole = float((w1[ring] <= 1e-6).mean())
    reasons = []
    if gain < min_gain:
        reasons.append("no real gain")
    # one Moon: the unmasked merge can be the limb of one tier, round to a
    # fifth of a pixel, and any real merge is a little less -- 0.21 -> 0.35 px
    # on the synthetic set. The two-disc failure this guards against is px.
    if rms_ratio > 1.5 and (one_moon is None or f1[3] > 0.5):
        reasons.append(f"limb fit degraded ({rms_ratio:.1f}x rms)")
    # The fitted radius also moves when masking works -- a sharp edge crosses
    # 50% further in than a 23 px ramp does -- and I have no calibrated bound
    # for how much is too much. It is reported, not gated on, rather than
    # invent a threshold that happens to admit the answer I expect.
    if hole >= 0.001:
        reasons.append(f"{100 * hole:.2f}% of the near-limb corona uncovered")
    ok = not reasons
    info = {"limb_width_off_px": w_off, "limb_width_on_px": w_on, "gain": gain,
            "rms_off": f0[3], "rms_on": f1[3], "radius_change": dR,
            "uncovered_frac": hole, "applied": bool(ok),
            "verdict": "applied" if ok else "rejected — " + "; ".join(reasons)}
    if one_moon is not None:
        info["one_moon"] = True
    progress.log(
        ("moon-mask trial (one Moon for all tiers)" if one_moon is not None
         else "moon-mask trial")
        + f": limb 20-80% {w_off:.1f} -> {w_on:.1f} px "
        f"({100 * gain:+.0f}%), rms {f0[3]:.2f} -> {f1[3]:.2f}, "
        f"R {100 * dR:+.1f}%: {info['verdict']}", None)
    return ok, info


def _fine_structure(img, cy, cx, R, r0, r1):
    """Radially-coherent azimuthal fine structure in a shell, as (amp, coh).

    The point of splitting the two is that grain and corona both raise the
    amplitude of a high-pass, and only one of them is worth having. Real
    coronal structure is radially CONTINUOUS -- a streamer at 1.4 R is still
    there at 1.41 R -- while photon noise is independent from one radial
    sample to the next. So the correlation between adjacent radii separates
    them, and amp * coh is the part that is signal.

    Measured on the reference bracket, this is what says the four shortest
    tiers hold real detail at the limb and nothing but noise further out:

        shell          source        amp     coh     amp*coh
        1.01-1.10 R    merged     0.0326   0.995      0.0325
        1.01-1.10 R    short      0.2101   0.993      0.2086
        1.30-1.80 R    merged     0.0212   0.976      0.0207
        1.30-1.80 R    short      0.0576   0.186      0.0107
        1.80-2.60 R    merged     0.0135   0.874      0.0118
        1.80-2.60 R    short      0.1560   0.013      0.0020
    """
    # SAMPLE AT ONE PIXEL, NOT AT A FIXED COUNT.
    #
    # The coherence term only means anything if adjacent radial samples are
    # independent in the data. A fixed nr over a narrow shell samples far finer
    # than a pixel on a small disc -- 0.125 px at R=60 -- and then bilinear
    # interpolation makes even white noise look perfectly correlated, so a
    # noise-dominated merge scores as if it were full of structure. Caught by
    # the trial's own test case: with the short tiers replaced by pure noise it
    # reported "+174% at the limb" and would have tilted the merge toward them.
    nr = int(np.clip(round((r1 - r0) * R), 8, 256))
    na = int(np.clip(round(2 * np.pi * r1 * R), 256, 4096))
    rr = np.linspace(r0 * R, r1 * R, nr)
    th = np.linspace(0, 2 * np.pi, na, endpoint=False)
    ys = cy + rr[None, :] * np.sin(th)[:, None]
    xs = cx + rr[None, :] * np.cos(th)[:, None]
    P = ndimage.map_coordinates(np.asarray(img, np.float32),
                                [ys.ravel(), xs.ravel()], order=1).reshape(na, nr)
    # NORMALISE BY THE RIGHT KIND OF SCALE FOR THE LAYER IN HAND.
    #
    # This divided every radial column by its azimuthal median, full stop. That
    # is correct for a MULTIPLICATIVE quantity -- luminance, or a 0..1 detail
    # layer whose median sits near 0.5 -- where dividing removes the radial
    # falloff and leaves relative contrast.
    #
    # It is catastrophic for a ZERO-CENTRED one. FNRGF returns (L-mu)/sd, whose
    # azimuthal median is ~0 by construction, so `max(median, 1e-9)` divided by
    # roughly 1e-9 and the metric reported an "amplitude" of 2.6e8. Nothing
    # warned; the number was simply wrong, and it was wrong in the direction of
    # looking like an enormous result.
    #
    # So pick by what the data is. A column whose median dominates its own
    # spread is multiplicative and gets divided; anything else is additive and
    # gets the median SUBTRACTED and is scaled by the shell's robust spread.
    # Within either branch the numbers are comparable, which is all a
    # before/after comparison needs.
    _med = np.median(P, axis=0, keepdims=True)
    _mad = 1.4826 * np.median(np.abs(P - _med), axis=0, keepdims=True)
    _scale = max(float(np.median(_mad)), 1e-12)
    if float(np.median(_med)) > 4.0 * _scale:
        P = P / np.maximum(_med, 1e-9)
    else:
        P = (P - _med) / _scale
    # 2 degrees, expressed in samples, so the scale measured does not change
    # with the disc size either
    _sig = max(2.0, na * 2.0 / 360.0)
    hp = P - ndimage.gaussian_filter1d(P, _sig, axis=0, mode="wrap")
    amp = float(np.std(hp))
    if not np.isfinite(amp) or amp <= 0:
        return 0.0, 0.0
    a, b = hp[:, :-1].ravel(), hp[:, 1:].ravel()
    if a.size < 100 or np.std(a) <= 0 or np.std(b) <= 0:
        return amp, 0.0
    coh = float(np.corrcoef(a, b)[0, 1])
    return amp, (coh if np.isfinite(coh) else 0.0)


def _pick_weight_alpha(stacks_half, sat_half, secs, cal, abs_shift, track,
                       progress, alphas=(1.0, 0.85, 0.7, 0.55)):
    """Choose the exposure exponent in the merge weight, by measurement.

    THE PROBLEM. The merge weights each tier by `s * saturation_rolloff`.
    Weighting by exposure time is statistically optimal for PHOTON NOISE --
    a tier that collected twice the photons deserves twice the say. It is not
    optimal for RESOLUTION, because a long exposure beside a blindingly bright
    edge is degraded by glare and bloom well before it hard-clips, and the
    rolloff does not start until 0.87 of saturation. So at the limb the
    picture goes to the longest not-quite-saturated tier, which is also the
    most smeared one: on the reference bracket that is 67x more weight than
    the sharpest tier carries.

    Measured there, the four shortest tiers hold 1.9x more radially-coherent
    fine structure at 1.01-1.10 R than the merge does -- all the way round the
    disc, 1.38x in the quietest sector and 3.22x in the busiest. That is
    detail the data contains and the picture does not.

    THE KNOB. `w = s**alpha * rolloff`. alpha = 1 is what the merge has always
    done; below 1 it tilts toward the shorter, sharper tiers. Dimensionless,
    so a half-res trial transfers to the full-res merge exactly -- which a
    knee expressed in raw ADU would not.

    WHY IT IS GATED, NOT SET. The same measurement says a blanket tilt would
    be a bad trade: beyond 1.3 R the short tiers are noise (coherence 0.19,
    then 0.013), and giving them weight out there buys limb detail with
    streamers. So the outer shells are guards -- an alpha that improves the
    limb but costs more than 2% of the coherent structure at 1.3-1.8 R or
    1.8-2.6 R does not win. alpha = 1.0 is the default and stays unless
    something measurably beats it.

    This is the harness 0.16.0 should have had: the merge is not changed on
    an argument, it is changed on a number from the data in front of it.
    """
    # `track` IS THE ONLY THING THIS NEEDS, and taking anything else was a bug
    # (0.22.87). The parameter used to include `Rmoon`, which the caller clears
    # whenever the moon MASK is rejected -- a routine outcome, and an unrelated
    # decision. Rejecting the mask therefore switched off this measurement
    # silently, and the run reported "no per-tier lunar track" while holding a
    # perfectly good one.
    #
    # Found on the reference test bracket: deleting one already-discarded frame shifted
    # its tier's MEAN TIMESTAMP, which moved a point on the lunar track fit
    # (0.00 -> 0.13 px/s -- the second figure being the physically sensible one
    # for 62 s at this plate scale), which flipped the mask trial from applied
    # to rejected, which cleared Rmoon, which left the exponent at 1.0 instead
    # of 0.55. The picture paid for it: merged limb 20-80% 7.0 -> 13.0 px, limb
    # fit rms 0.40 -> 5.44 px, disc mask margin 8.1 -> 15.2 px, corona 3.9 ->
    # 3.8 R. None of those steps is wrong on its own; the coupling is.
    #
    # Everything below reads `track[s]` for the per-tier disc and takes R0 from
    # its median, and the R0 check two blocks down already rejects a radius
    # that is not usable -- so Rmoon was carrying no information this function
    # did not already have.
    if not track:
        return 1.0, {"verdict": "no per-tier lunar track; left at 1.0"}
    H, W = stacks_half[secs[0]].shape
    yv = np.arange(H, dtype=np.float32)
    xv = np.arange(W, dtype=np.float32)

    def build(alpha):
        acc = np.zeros((H, W), np.float32)
        wsum = np.zeros((H, W), np.float32)
        for s in secs:
            a = stacks_half[s].astype(np.float32) / np.float32(s * cal[s])
            ady, adx = abs_shift[s]
            g = (~sat_half[s]).astype(np.float32)
            a = ndimage.shift(a, (ady, adx), order=1, mode="nearest")
            g = ndimage.shift(g, (ady, adx), order=1, mode="nearest", cval=0)
            w = np.float32(s ** alpha) * _pgauss(g, 10)
            if s in track:
                cyt, cxt, Rt = (v / 2.0 for v in track[s])
                dt = np.hypot(yv[:, None] - cyt, xv[None, :] - cxt)
                w = w * np.clip((dt - (Rt - 0.5)) / 2.0, 0.0, 1.0)
            acc += w * a
            wsum += w
        return acc / np.maximum(wsum, 1e-9)

    cy0 = float(np.median([track[s][0] for s in track])) / 2.0
    cx0 = float(np.median([track[s][1] for s in track])) / 2.0
    R0 = float(np.median([track[s][2] for s in track])) / 2.0
    if not np.isfinite(R0) or R0 <= 4:
        return 1.0, {"verdict": "lunar radius not usable; left at 1.0"}
    SHELLS = ((1.02, 1.12, "limb"), (1.30, 1.80, "mid"), (1.80, 2.60, "outer"))
    rows, base = {}, None
    for al in alphas:
        try:
            m = np.clip(build(al), 0, None)
            sc = {}
            for r0, r1, nm in SHELLS:
                if r1 * R0 > 0.48 * min(H, W):     # shell off the frame
                    continue
                sc[nm] = _fine_structure(m, cy0, cx0, R0, r0, r1)
            del m
        except Exception as e:
            return 1.0, {"verdict": f"weight trial failed ({e}); left at 1.0"}
        rows[al] = sc
        if base is None:
            base = sc
    if "limb" not in base:
        return 1.0, {"verdict": "limb shell not measurable; left at 1.0"}
    # NO GUARD SHELL, NO CHANGE. On a tight crop -- a long lens filling the
    # frame with the disc -- the mid and outer shells fall off the edge and are
    # skipped, which would leave the limb score to win unopposed. Tilting the
    # merge with nothing watching the outer field is exactly the trade this
    # trial exists to refuse. Caught by its own test case: on a 120 px frame
    # with R=100 it picked 0.55 on pure noise.
    if not any(k in base for k in ("mid", "outer")):
        return 1.0, {"verdict": "no outer shell in frame to guard with; "
                                "left at 1.0"}
    # THE GUARD IS COHERENCE, NOT A DROP IN THE SCORE.
    #
    # Giving weight to a noise-dominated tier RAISES amp in every shell, so a
    # test that only asks "did any score fall" passes it happily -- the trial's
    # own noise case scored +41% at the limb and would have been accepted.
    # What noise cannot fake is radial continuity. Measured on that case, as
    # alpha drops from 1.0 to 0.55 the coherence falls 0.933 -> 0.438 at the
    # limb and 0.398 -> 0.225 in the mid field, monotonically, while in the
    # genuine glare case it barely moves. So an alpha that costs more than 0.05
    # of coherence anywhere is buying grain, not detail, and is refused.
    _score = lambda sc, k: sc[k][0] * max(sc[k][1], 0.0)
    best, best_gain = 1.0, 0.0
    for al, sc in rows.items():
        if al == 1.0 or "limb" not in sc:
            continue
        gain = _score(sc, "limb") / max(_score(base, "limb"), 1e-12) - 1.0
        dcoh = max(base[k][1] - sc[k][1] for k in sc if k in base)
        if gain > max(best_gain, 0.05) and dcoh <= 0.05:
            best, best_gain = al, gain
    info = {"alpha": best, "gain_limb": best_gain,
            "scores": {str(a): {k: [round(v[0], 5), round(v[1], 3)]
                                for k, v in sc.items()}
                       for a, sc in rows.items()}}
    _fmt = "  ".join(
        f"a={a:.2f}:" + "/".join(f"{sc[k][0] * max(sc[k][1], 0):.4f}"
                                 for k in ("limb", "mid", "outer") if k in sc)
        for a, sc in rows.items())
    progress.log(f"merge weight trial (limb/mid/outer): {_fmt} "
                 f"-> exponent {best:.2f}"
                 + (f", {100 * best_gain:+.0f}% at the limb" if best != 1.0
                    else " (unchanged)"),
                 None)
    return best, info


def tier_headroom(wb, cam2rgb):
    """Largest output value a raw pixel at saturation can reach, in sat units.

    White balance runs at G=1, so the red and blue gains push those channels
    ABOVE the raw saturation level, and the camera->sRGB matrix can push
    further still -- typically to 3-4x for a strongly red pixel. Normalising by
    sat_level alone therefore clipped strongly coloured highlights (prominence
    H-alpha above all) that the sensor had NOT clipped.

    The cost of dividing by this instead is that scene-white lands at 1/hi
    rather than 1.0, i.e. the file looks about two stops dark. That is the
    right trade for the scene-linear export, where a host is going to rescale
    anyway and losing recorded data is the only real sin. It is the wrong trade
    for the sRGB export, which has to look correct the moment it opens, so
    that one normalises by sat_level and accepts clipping in colours that are
    already blown in the raw for the tiers where it happens.
    """
    m = np.maximum(np.asarray(cam2rgb, np.float64), 0.0)
    return float(max((m @ np.asarray(wb, np.float64)).max(), 1e-6))


_TIER_README = """\
EclipseForgeHDR -- aligned exposure tiers
=========================================

One 16-bit TIFF per exposure tier. Each file is: hot pixels repaired, that
tier's frames aligned to each other and averaged, demosaiced, white-balanced,
converted to sRGB primaries, and shifted into the common cross-tier frame.
NOT tone mapped, NOT merged, NOT stretched.

Every file carries an embedded ICC profile, so image editors and
astronomy software all interpret it the same way.
{enc_note}

Scale: pixel value 1.0 (65535) corresponds to {hi:.3f} x sensor saturation for
a scene-neutral pixel. Each tier sits at its own real signal level for its own
exposure time, so a short tier looks dark overall and a long tier is
legitimately blown across the inner corona -- that is what the bracket looked
like through the lens. A histogram against the right wall on the long tiers is
the data, not a bug.

HOW TO USE THESE
----------------
Load them as layers and blend them by hand (masks / luminosity masks), or feed
the whole set to an HDR combine (the HDR merge of an image editor or of astronomy software).

DO NOT mean- or median-stack the set as if it were one exposure. Averaging a
bracket averages blown frames with unblown ones; the result is dominated by the
longest exposure and clips wherever that one clipped. Mean stacking is the
right operation for several frames of the SAME exposure -- which is already
done inside each of these files.
"""


# Low end of the merge weight, as a fraction of sensor saturation. 0 restores
# every build before 0.22.5 exactly. 0.005 is deliberately half the best value
# measured (see the note where it is used): the reconstruction that measured it
# could not separate faint real structure from noise, so this takes the part of
# the gain that is not in doubt.
_MERGE_FLOOR = float(os.environ.get("ECLIPSEFORGE_MERGE_FLOOR", "") or 0.005)
# Upper knee of the merge weight, as a fraction of saturation (centre of the
# tanh roll-off, width 0.06). 0.87 is the shipped value. Two published
# HDR workflows both stop trusting a pixel near 0.61-0.65 of the range (AstroBin write-ups,
# literature notes E, 2026-10-14); ECLIPSEFORGE_MERGE_KNEE sets it for an A/B.
_MERGE_KNEE = float(os.environ.get("ECLIPSEFORGE_MERGE_KNEE", "") or 0.87)

#: Display names for the two feather forms, in ONE place. The log printed the
#: internal value ('plain') while the report printed a UI label ('Detail'), so
#: the same setting appeared under two names in the same run and neither said
#: what it does. These name the MECHANISM: one blurs the weight across each
#: tier's clipping edge, which joins the tiers seamlessly and lets weight leak
#: from clipped pixels into unclipped ones; the other keeps the weight exact
#: at that edge, which is radiometrically correct and leaves the join visible.
FEATHER_NAMES = {"plain": "Blended edge", "taper": "Exact edge",
                 "masked": "Masked edge"}

# WHICH FEATHER SHIPS BY DEFAULT, AND WHY IT IS THE ONE WITH THE KNOWN ERROR.
#
# 0.22.16 replaced the plain blur with a leak-free weight and fixed the radial
# profile exactly. It also made a ring artifact visible that the plain blur had
# been hiding, on every dataset, in MGN, FNRGF and NAFE alike. Fifteen weight
# forms were then rebuilt from the reference set's aligned tiers and scored (tools/):
#
#   variant                              1.02R    ring power
#   none (no feather at all)             1.000       0.94
#   the shipped taper                    1.000       1.00
#   plain blur (<= 0.22.15)              0.747       0.66
#   hard collar exclusion, 2-16 px       0.998    1.01-1.02
#   inverse-variance weighting           0.992       1.15
#   C1 roll-off to zero below the cut    1.002       0.99
#   weight from a smoothed intensity     1.006    0.96-0.97
#   two-pass fill + plain blur           0.993       1.00
#   LDIC azimuthal affine (thesis 4.15)  0.809       0.87
#
# The unfeathered merge -- no blur, no mask, no contour term anywhere -- carries
# the rings at full strength, so no property of the weight creates them. And the
# two-pass fill is decisive about what the plain blur actually does: give the
# clipped collar a correct value instead of the clipped tier's under-report and
# the photometry comes back to 0.993 while the rings return to 1.00. The plain
# blur does not remove the artifact. It covers it with a compensating error of
# the same shape -- both are bounded by each tier's saturation contour.
#
# So the plain feather is a deliberate, documented trade of brightness near the
# limb for pictures that do not show rings -- and the price is NOT a constant.
# 25% of the true level at 1.02 R on the reference test set; a factor of EIGHT on
# another test set, where it printed as a pink rim. That was reported on
# 0.22.26, which is what killed this as a global default. The PINK of that rim
# is understood since 0.23.8 and removed in the merge loop (the leaked value
# is made achromatic: the channels clip at different depths); the brightness
# error stays, by design.
#
# Since 0.22.28 the feather is chosen per dataset by measuring that ratio on
# the half-resolution stacks before the merge -- see _pick_feather. This
# constant is only the fallback for when that measurement cannot run.
#
# The artifact itself is NOT understood. What is known: it follows each tier's
# saturation contour; it survives per-tier correction by scale, by colour, by
# radius and by signal level; adjacent tiers disagree by up to 3x within 0-8 px
# outside the longer one's saturated region and by ~1% beyond 8-16 px. See
# TODO 1e and 2.
_FEATHER_DEFAULT = "plain"

# Largest pedestal this will believe, as a fraction of sensor saturation.
# 0.002 is 33 ADU of a 14-bit raw; the three real datasets that show one land at
# 2.9, 5.5 and -2.0 ADU. Anything past this is not a black-level residual and
# the fit has locked onto something else.
_PEDESTAL_MAX = 0.002
# The same ceiling for a file that reported NO black level, so the whole of it
# is still in the pixels rather than a residue of it. 0.02 of saturation is
# 1310 ADU on a 16-bit FITS and 328 on a 14-bit raw: wide enough for a real
# black level -- a FITS test set's measures 142 -- and still far below anything that
# could be corona. See TODO 22.
_PEDESTAL_UNKNOWN_MAX = 0.02
# How large a per-link offset the linear-fit chain will accept, as a fraction of
# the median signal the link was fitted on. This term models a black-level
# residual, which is a few ADU; anything approaching the signal itself is the
# fit trading slope against offset on data that cannot constrain both. On
# one long-focal-length test set every well-constrained link needed 0.5-3% and the
# one that ran away needed 60%; on the reference test set the largest is 4%. 0.20
# sits an order of magnitude above the honest ones and well below the failure.
_OFFSET_MAX_FRAC = 0.20


def _pedestal_score(prof, scale, P):
    """Tier-to-tier disagreement in the outer field for a candidate pedestal.

    `prof` is (tiers x shells) of ring medians in RAW units, NaN where a ring is
    clipped or missing; `scale` is s*cal[s] per tier. Subtract P, divide each
    tier by its own scale, and every tier should then report the SAME scene. The
    score is how much they disagree, so the right P minimises it.
    """
    with np.errstate(all="ignore"):
        A = (prof - P) / scale[:, None]
        ref = np.nanmedian(A, axis=0)
        ref = np.where(np.abs(ref) < 1e-12, np.nan, ref)
        sc = np.nanstd(A / ref, axis=0)
    sc = sc[np.isfinite(sc)]
    return float(np.median(sc)) if sc.size else np.inf


def _photometry_requested(folder, requested=None):
    """Is the per-channel linear-fit photometry SELECTED for this folder?

    One predicate, used by opts.json and by server.py's cache key, because they
    used to disagree: the pipeline recorded the mode that was APPLIED and the
    server compared it against the mode that was ASKED FOR, so any fallback made
    the two permanently unequal and forced a full re-stack on every Start.

    ON BY DEFAULT SINCE 0.22.86. It was opt-in through a marker file from
    0.22.68, which is how it should have started -- but the file is invisible
    once dropped, and that cost real work: five test runs were
    reported and discussed as linear-fit results when the folder had no marker
    in it, and the reference test folder turned out to have had one all along
    without anyone remembering. A setting nobody can see is a setting nobody can
    check.

    `requested` is the toolbar's choice, "linfit" or "scalar"; the environment
    variable still overrides both, in either direction, for a bisect. The legacy
    marker files are honoured but no longer needed, and can be deleted.
    """
    _env = os.environ.get("ECLIPSEFORGE_PHOTOMETRY")
    if _env == "linfit":
        return True
    if _env in ("scalar", "off", "none"):
        return False
    if any(os.path.exists(os.path.join(folder, _f)) for _f in
           ("linear_fit_photometry.txt",)):
        return True
    if requested is not None:
        return str(requested) != "scalar"
    return True


def _ring_sample(stack, sat, yr, xr, shift):
    """Sample one tier on the COMMON frame's rings, in the tier's own frame.

    THE BUG THIS EXISTS TO CLOSE (0.22.76). Three estimators -- the shared
    pedestal, the per-tier radial check and the LDIC azimuthal fit -- sample
    `stacks_half[s]` on rings centred at the mid tier's centre. But
    `stacks_half` is intra-tier aligned only; `abs_shift[s]` is applied in the
    merge loop, after all three have run. A tier offset by d px therefore had
    its radial profile read at r + d*cos(phi - phi0).

    What that costs each of them is different, and worth knowing:

      - LDIC fits k(phi) per azimuth, and a cos(phi) modulation IS a dipole in
        k. It went straight into the fit. tools/ldic_shift_bench.py measures
        a spurious 65% k spread at 5 px of drift where the truth is 0%.
      - the pedestal and the radial check take a MEDIAN over 720 azimuths,
        which cancels the dipole -- but not the second-order term, because the
        profile is convex. Measured on the same fixture, the error in the ring
        median at 11 px of drift runs -5.6% at 1.5 R to -1.4% at 3.5 R. A
        per-tier error that varies with radius is exactly what the pedestal fit
        is built to read as an offset, so it does not cancel there either.

    ndimage.shift(img, +s) gives out[u] = in[u - s] (see the sign note above
    _moon_track), so the point that lands at (y, x) after registration sits at
    (y - ady, x - adx) in the tier's own frame.

    Bilinear for the signal, because the shifts are sub-pixel and an integer
    cast puts a fraction of the same dipole back (4-6% against 1.7% on the
    bench). NEAREST for the saturation mask, because validity is not signal and
    interpolating it invents partial validity along every clipped edge -- the
    same reason the merge resamples its masks at order=1.
    """
    ady, adx = shift
    yy = np.clip(yr - ady, 0, stack.shape[0] - 1)
    xx = np.clip(xr - adx, 0, stack.shape[1] - 1)
    v = ndimage.map_coordinates(stack.astype(np.float64), [yy, xx],
                                order=1, mode="nearest")
    c = ndimage.map_coordinates(sat.astype(np.uint8), [yy, xx],
                                order=0, mode="nearest").astype(bool)
    return v, c


def _fit_pedestal(prof, scale, pmax):
    """One additive offset, in raw units, common to every tier.

    WHY THIS EXISTS. A tier's measured value is `S(r)*s*cal + P`: the scene times
    the exposure, plus whatever constant the black subtraction left behind. Our
    merge divides by `s*cal` and averages, so that leftover P arrives divided by
    the exposure time -- negligible on a long tier, enormous on a short one. It
    is invisible on the bright inner corona and it dominates the outer field.

    MEASURED on the exported tiers of three real datasets, as the scatter
    between tiers over 1.5-3.5 R once each is put back on the same scene scale:

        set                tiers   no offset   one global offset   fitted P
        set B              12      39.20%          2.87%        +2.87 ADU14
        set D              14      36.43%          5.17%        +5.49 ADU14
        set C               9       2.42%          1.72%        -1.97 ADU14

    Thirteen-fold and sevenfold reductions from ONE number. On set B
    the 1/1000 s tier reads 2.76x the scene at 2.9 R before the correction and
    1.18x after. Set C (a different body) barely has one, which is the
    control: this does not invent an offset where there is none.

    ONE NUMBER, NOT ONE PER TIER. Letting every tier have its own offset only
    moved 2.87% to 2.60% (set B) and 5.17% to 4.67% (set D), and the long
    tiers' values wandered to -7 ADU because a tier with plenty of signal does
    not constrain its own pedestal at all. A black-level residual is a property
    of the sensor and the session, not of the shutter speed, so the shared
    number is both the better-determined and the more honest model.

    THE PRIOR IS ZERO. P is shrunk by its own significance -- P*P^2/(P^2+sig^2)
    with sig from a leave-one-tier-out jackknife -- so a dataset whose tiers
    disagree for some other reason gets its correction pulled toward nothing
    rather than having one invented for it.

    `prof`, `scale` and `pmax` are all in RAW ADU, which is what stacks_half
    holds; the returned pedestal is in the same units and is subtracted from the
    demosaiced tier before white balance, where it is still one number per
    photosite rather than three per pixel.

    Returns (P_applied, P_raw, sigma, score_before, score_after).
    """
    ok = np.isfinite(prof).sum(axis=1) >= 8
    if ok.sum() < 4:
        return 0.0, 0.0, 0.0, np.nan, np.nan
    prof, scale = prof[ok], scale[ok]
    # 401 points over +-33 ADU is a 0.16 ADU step; over +-1310 it would be
    # 6.6, which is coarse against a black level we are trying to measure to
    # the ADU. Keep the step at or below 1 ADU, capped so the jackknife below
    # (one full re-fit per tier) stays cheap.
    _n = int(min(max(401, 2 * pmax + 1), 4001))
    grid = np.linspace(-pmax, pmax, _n)

    def _best(pr, sc):
        v = [_pedestal_score(pr, sc, p) for p in grid]
        return float(grid[int(np.argmin(v))]), float(np.min(v))

    P, after = _best(prof, scale)
    before = _pedestal_score(prof, scale, 0.0)
    if not np.isfinite(before) or not np.isfinite(after):
        return 0.0, 0.0, 0.0, before, after
    # leave-one-tier-out: a real pedestal does not depend on which tier is in
    n = prof.shape[0]
    jk = []
    for i in range(n):
        k = [j for j in range(n) if j != i]
        jk.append(_best(prof[k], scale[k])[0])
    jk = np.asarray(jk, float)
    sig = float(np.std(jk) * np.sqrt(max(n - 1, 1)))
    shrink = P * P / (P * P + sig * sig) if (P or sig) else 0.0
    return float(P * shrink), float(P), sig, before, after


# Guards for _fit_channel_floors. Both were arrived at by being wrong first;
# tools/pedestal_probe.py is the bench that caught each one.
_CH_MAX_RESID_FRAC = 0.03    # of the largest ring median
_CH_MIN_TIERS = 6            # a two-parameter fit per channel needs room
_CH_MIN_SPAN = 8.0           # shortest-to-longest exposure ratio
_CH_MAX_LADDER_DEV = 0.50    # fitted exposure vs the stated one


def _solve_photo_network(n, links, ref):
    """Least-squares log-factors from a set of measured links.

    `links` is [(i, j, log_ratio, n_pixels)]. Minimises
    sum_k w_k * (logf[j] - logf[i] - lr_k)^2 with logf[ref] pinned, the weight
    being sqrt(n_pixels) -- the standard error of a median falls as 1/sqrt(N).

    Returns (logf, residuals) or (None, None) if the system is not worth
    solving. It is not worth solving when some tier no link reaches: least
    squares would hand back a minimum-norm number for that tier, which looks
    like an answer and is not. Same trap as the alignment network.

    WHEN THIS DIFFERS FROM A CHAIN, which is narrower than it first looks. If
    the links are mutually CONSISTENT the network reproduces the chain exactly
    -- a tier that is genuinely 18% bright makes its two adjacent links read
    1.18 and 0.85 and the two-step link across it read 1.00, and those three
    agree, so there is nothing to arbitrate. What the network buys is the case
    where links CONTRADICT each other: independent measurement error on each,
    or one link measured over a region that misleads it. Then the chain
    believes whichever links lie on its path and the network averages all of
    them.
    """
    if n < 3 or len(links) < n:
        return None, None
    seen = set()
    for i, j, _, _ in links:
        seen.add(int(i)); seen.add(int(j))
    if len(seen) != n:
        return None, None
    wmax = max(np.sqrt(float(w)) for _, _, _, w in links)
    if not np.isfinite(wmax) or wmax <= 0:
        return None, None
    A, b, w = [], [], []
    for i, j, lr, npx in links:
        row = np.zeros(n); row[int(j)] = 1.0; row[int(i)] = -1.0
        A.append(row); b.append(float(lr))
        w.append(float(np.sqrt(float(npx)) / wmax))
    row = np.zeros(n); row[int(ref)] = 1.0
    A.append(row); b.append(0.0); w.append(100.0)
    A = np.asarray(A); w = np.asarray(w); b = np.asarray(b)
    try:
        sol = np.linalg.lstsq(A * w[:, None], b * w, rcond=None)[0]
    except np.linalg.LinAlgError:
        return None, None
    if not np.all(np.isfinite(sol)):
        return None, None
    sol = sol - sol[int(ref)]
    res = [float(sol[int(j)] - sol[int(i)] - float(lr)) for i, j, lr, _ in links]
    return sol, res


def _fit_channel_floors(pmed, secs, iters=200, exposures=None):
    """Per-channel black level, as DIFFERENCES about their own mean, in ADU.

    `pmed` is {sec: [R, G, B]} of outer-field ring medians in raw ADU.
    Returns (deltas, info). `deltas` sums to zero and is subtracted alongside
    the shared scalar pedestal, which keeps the common part.

    WHY NOT THE ESTIMATOR IN `_tier_colour_check`. That one searches a single
    additive offset per channel that minimises tier-to-tier disagreement, and
    its own comment says why it only reports: given a synthetic bracket with a
    pure 3%-per-step colour gain and no offset at all it returns -17 and +17
    ADU for R and B. An offset and a gain error are degenerate when only one of
    them is free.

    So both are free here. Over the tiers, one channel's ring median obeys

        m_c(i) = a_c * s_i + b_c

    with `s_i` ONE effective exposure per tier, SHARED by the three channels.
    A shutter that did not honour the requested time, a wrong EXPTIME, a gain
    compounding along the ladder -- all of these are achromatic, so they land
    in `s_i` and cannot reach `b_c`. On a FITS test set the fitted ladder comes out
    -15.5% at 1/20 s and -10.4% at 1/13 s against the stated EXPTIME, which is
    the same shape found independently from corner-patch rates; the floors come
    out regardless.

    TWO THINGS THIS DELIBERATELY GIVES UP.

    First, the absolute level. Only the DIFFERENCES between channels are
    returned. The common part is already fitted, jackknifed and shrunk toward
    zero by `_fit_pedestal`, and this does not touch it.

    Second, the part of those differences that a ladder error could have
    produced. `(s, b)` and `(s + d, b - a*d)` fit identically for any constant
    `d`, so floors PROPORTIONAL TO EACH CHANNEL'S RATE cannot be told from a
    shutter-lag shift. The bench shows this directly: given a pure achromatic
    gain and no floors at all, the raw deltas come out (+14.2, -1.8, -12.4),
    and dividing those by the mean-removed rates gives one number. That
    component is projected out. The cost is under-correcting when the true
    floors happen to lie along `a`; the gain is that no ladder error can ever
    be turned into a colour cast. That is the right way round.
    """
    secs = [s for s in secs if s in pmed]
    t = np.asarray(secs, float)
    info = {"n": int(t.size),
            "span": float(t.max() / t.min()) if t.size else 0.0}
    if t.size < _CH_MIN_TIERS or info["span"] < _CH_MIN_SPAN:
        info["usable"] = False
        info["why"] = ("%d tier(s) over %.1fx exposure; needs %d over %.0fx"
                       % (t.size, info["span"], _CH_MIN_TIERS, _CH_MIN_SPAN))
        return np.zeros(3, np.float64), info
    M = np.asarray([[float(pmed[s][c]) for s in secs] for c in range(3)], float)
    if not np.isfinite(M).all():
        info["usable"] = False
        info["why"] = "a ring median is not finite"
        return np.zeros(3, np.float64), info

    # THE LADDER, PINNED RATHER THAN FREE, when a measured one is offered.
    #
    # `sv` free per tier is what the docstring above argues for, and on data
    # whose stated times are roughly right it is fine. On a FITS test set it is
    # not: its headers carry a synthetic 1.5^n ladder ("Manual group
    # assignment" in the stacking program's own comment on the card) where the corner rates
    # measure ~1.25x per step, and the SHORT tiers have almost no sky in the
    # corner to constrain their own exposure. The fit then escapes into the
    # ladder -- +6001% on the shortest tier -- the guard below correctly refuses
    # it, and the floors are not applied on the one dataset that most needs
    # them.
    #
    # `cal` already measures the effective exposure of every tier, on the BRIGHT
    # corona where the signal-to-noise is high, and the whole pipeline already
    # trusts it: `s * cal[s]` is the quantity smoke_blind_exposure proves the
    # merge runs on. Handing that in as the ladder removes the runaway parameter
    # without weakening the protection this function exists to provide -- an
    # achromatic error still lands in the COMMON part of b, which `b - b.mean()`
    # discards, and whatever survives along the rates is still projected out
    # below. So the defence is unchanged; only the unconstrained direction is
    # gone.
    if exposures:
        sv = np.asarray([float(exposures.get(x, x)) for x in secs], float)
        info["ladder"] = "pinned to the measured effective exposure (s * cal)"
    else:
        sv = t.copy()
        info["ladder"] = "free per tier"
    a = np.zeros(3); b = np.zeros(3)
    for _ in range(1 if exposures else iters):
        A = np.vstack([sv, np.ones_like(sv)]).T
        for c in range(3):
            sol, *_ = np.linalg.lstsq(A, M[c], rcond=None)
            a[c], b[c] = float(sol[0]), float(sol[1])
        den = float((a * a).sum())
        if den <= 0:
            break
        sn = ((a[:, None] * (M - b[:, None])).sum(axis=0)) / den
        # s and a trade off; pin the SCALE against the stated ladder and leave
        # the shape free, which is the whole point of the parameter
        sn = sn * float((sn * t).sum() / max((sn * sn).sum(), 1e-30))
        if np.max(np.abs(sn - sv)) < 1e-12 * max(1.0, float(t.max())):
            sv = sn
            break
        sv = sn

    R = M - (a[:, None] * sv + b[:, None])
    info["max_resid"] = float(np.abs(R).max())
    info["resid_frac"] = float(np.abs(R).max() / max(np.abs(M).max(), 1e-9))
    info["rates"] = [round(float(x), 1) for x in a]
    info["ladder_dev_pct"] = [round(100.0 * (float(x) / float(y) - 1.0), 1)
                              for x, y in zip(sv, t)]
    # THE RESIDUAL IS NOT A GUARD ON ITS OWN. `sv` carries one free parameter
    # per tier, so the model can fit almost any set of ring medians and still
    # report a small residual -- the first real run did exactly that, returning
    # a NEGATIVE effective exposure for the shortest tier and a residual that
    # looked fine. An exposure cannot be negative, and a shutter that missed
    # its mark by more than half is not the small achromatic correction this
    # parameter exists to absorb; either way the fit has stopped describing the
    # thing it was built to describe, and the floors that come with it are not
    # black levels.
    _dev = np.abs(sv / np.maximum(t, 1e-12) - 1.0)
    info["ladder_max_dev"] = float(_dev.max())
    # The ladder guard exists because a FREE exposure per tier can hide a bad
    # fit. A pinned ladder has no such freedom -- its deviation from the stated
    # times is a measurement, not a fitted parameter, and on data with wrong
    # headers it is SUPPOSED to be large. Only the residual guard applies then.
    if (sv <= 0).any() or (not exposures
                           and float(_dev.max()) > _CH_MAX_LADDER_DEV):
        info["usable"] = False
        info["why"] = ("the fitted exposure ladder ran to %+.0f%% of the stated "
                       "times (limit %+.0f%%%s); with one free exposure per tier "
                       "a bad fit hides in the ladder rather than in the "
                       "residual, so the floors are not trusted"
                       % (100 * float(_dev.max()), 100 * _CH_MAX_LADDER_DEV,
                          ", and one came out negative" if (sv <= 0).any() else ""))
        return np.zeros(3, np.float64), info
    info["usable"] = info["resid_frac"] <= _CH_MAX_RESID_FRAC
    if not info["usable"]:
        info["why"] = ("even with the ladder free the channels miss by %.1f ADU "
                       "(%.1f%%); something beyond a floor and an achromatic "
                       "exposure error is present"
                       % (info["max_resid"], 100 * info["resid_frac"]))
        return np.zeros(3, np.float64), info

    braw = b - b.mean()
    arel = a - a.mean()
    den = float((arel * arel).sum())
    proj = (float((braw * arel).sum()) / den) * arel if den > 1e-12 \
        else np.zeros(3)
    # THE PROJECTION DEFENDS AGAINST A FREEDOM THAT A PINNED LADDER DOES NOT
    # HAVE. `(s, b)` and `(s + d, b - a*d)` fit identically for any constant d
    # -- that is why the component of the floors parallel to the rates is
    # discarded. But `d` only exists when `s` is a free parameter. Pinned to
    # `s * cal`, measured independently on the bright corona, there is no d to
    # absorb and the component along `a` is as real as any other.
    #
    # MEASURED on the FITS test set, where the true floors happen to lie largely
    # along the rate direction and the projection therefore throws most of the
    # correction away. Floors extrapolated from its two shortest frames, as
    # deltas about the mean, against what each mode returns:
    #
    #     truth        R -46.1  G -29.9  B +76.1
    #     projected    R +15.2  G -40.6  B +25.4   (31% of the blue excess)
    #     full         see tools/smoke_channel_floors.py
    #
    # The projected answer is not noise -- it is the truth minus its own
    # component along `a`, which reproduces to a decimal by hand. It is the
    # method working as designed on data the design did not anticipate.
    if exposures and not _CH_PROJECT_PINNED:
        out = braw
        info["projection"] = "skipped (the ladder is pinned, so nothing is degenerate with it)"
    else:
        out = braw - proj
        info["projection"] = "applied (the ladder is free and degenerate with the floors)"
    info["deltas_raw"] = [round(float(x), 2) for x in braw]
    info["deltas_ladder_part"] = [round(float(x), 2) for x in np.asarray(proj)]
    info["deltas"] = [round(float(x), 2) for x in out]
    return out, info


#: Keep projecting the ladder-parallel component out even when the ladder is
#: pinned to a measured one. The projection exists for a degeneracy that only a
#: FREE ladder has; with `s * cal` handed in there is nothing to be degenerate
#: with, and on data whose floors lie along the rates it discards most of a real
#: correction. True by default would be the conservative choice and is measured
#: against False in tools/smoke_channel_floors.py.
#: Drop a tier from the floor fit once its outer-field level exceeds this
#: multiple of the faintest tier's. Past that the floor is a few percent of what
#: the tier reads and contributes nothing, while any departure from a constant
#: sky rate contributes everything.
_CH_MAX_LEVEL_RATIO = 10.0

_CH_PROJECT_PINNED = False

_LDIC_SEGMENTS = 60
_LDIC_ORDER = 4
_LDIC_K_CAP = 0.15       # largest azimuthal gain excursion kept (audit 2026-10-10)
_LDIC_TABLE = 16384          # azimuth bins the merge evaluates k and q on


def _ldic_tables(k, q, ck, cq):
    """k(phi) and q(phi) sampled on `_LDIC_TABLE` bins, for the merge to index.

    Both are order-4 trigonometric polynomials, so this is the exact function,
    not an interpolation of the 60 fitted samples. `ck`/`cq` are None only on
    the degenerate path in `smooth()`, where the fit fell back to a constant.
    """
    if ck is None or cq is None:
        return (np.full(_LDIC_TABLE, np.float32(k[0])),
                np.full(_LDIC_TABLE, np.float32(q[0])))
    ang = np.arange(_LDIC_TABLE, dtype=np.float64) / _LDIC_TABLE * 2 * np.pi
    kt = np.full(_LDIC_TABLE, float(ck[0]))
    qt = np.full(_LDIC_TABLE, float(cq[0]))
    for o in range(1, _LDIC_ORDER + 1):
        c, s = np.cos(o * ang), np.sin(o * ang)
        kt += ck[2 * o - 1] * c + ck[2 * o] * s
        qt += cq[2 * o - 1] * c + cq[2 * o] * s
    return kt.astype(np.float32), qt.astype(np.float32)


def _fit_azimuthal_affine(vals, wts, secs_order):
    """Per-tier affine transform that varies with AZIMUTH -- Druckmullerova,
    doctoral thesis eq. 4.15, the LDIC composition.

        g(r,phi) = SUM_i  w(f_i) * ( k_i(phi) * f_i(r,phi) + q_i(phi) )

    k and q are fitted by linear regression in 60 angular segments against the
    composite accumulated so far, starting from the longest exposure, then
    smoothed with a trigonometric polynomial of low order. The thesis says what
    they are for: "to compose images with different distribution of diffuse
    light in the optical system ... or even images that were taken through thin
    clouds." Diffuse light off a large saturated area differs from tier to tier
    and is not axisymmetric, so one scalar per tier cannot express it.

    WHAT WE HAD: one scalar `cal[s]` per tier plus one shared additive
    pedestal. Fitted on the reference test set, k varies 3-27% around the limb
    depending on the tier and q runs to 9% of the local signal. That is the
    part a scalar cannot reach, and it is azimuthal -- so it changes wherever
    the mix of tiers changes, which is along each tier's saturation contour.

    NORMALISED, DELIBERATELY. The raw transform re-references every tier onto
    the longest exposure and moves the whole radial profile by ~20%, discarding
    the photometric chain and the shared pedestal that are already fitted and
    already measured. Taking the azimuthal MEAN out of k and q leaves exactly
    the part those two cannot express and changes nothing else: measured on the
    bench, ring power 0.87x with the radial profile held inside 4% (the raw
    form scores the same 0.87x and costs 20%).

    Honest about size: 0.87x is a real improvement and not a fix. The ring
    artifact survives it, as it survives every per-tier correction tried so far
    -- by scale, by colour, by radius, by signal level. See TODO 1e.

    `vals[i]` and `wts[i]` are one tier's sampled radiance and weight on a
    (radius x angle) ring grid, angles evenly spaced from 0. Returns
    {sec: (k[NS], q[NS])}.
    """
    NS, NA = _LDIC_SEGMENTS, vals[0].shape[1]
    per = max(NA // NS, 1)
    cen = (np.arange(NS) + 0.5) / NS * 2 * np.pi
    B = [np.ones(NS)]
    for o in range(1, _LDIC_ORDER + 1):
        B += [np.cos(o * cen), np.sin(o * cen)]
    B = np.vstack(B).T

    def smooth(v, fallback):
        """Returns (values at the 60 segment centres, trig coefficients or None).

        The COEFFICIENTS are what the caller wants. k and q are band-limited by
        construction -- an order-4 trigonometric polynomial -- so they can be
        evaluated at any azimuth exactly. Returning only the 60 samples was the
        0.22.26 mistake: the merge then looked the value up by segment index,
        which turns a smooth function into a 60-step staircase and prints a
        radial edge every 6 degrees across the whole frame.
        """
        m = np.isfinite(v)
        if m.sum() < 2 * _LDIC_ORDER + 3:
            return np.full(NS, fallback if not m.any() else np.nanmedian(v)), None
        sol, *_ = np.linalg.lstsq(B[m], v[m], rcond=None)
        return B @ sol, sol

    out = {}
    C = np.zeros_like(vals[0]); Wt = np.zeros_like(vals[0])
    for i, sec in enumerate(secs_order):
        f, w = vals[i], wts[i]
        if i and Wt.max() > 0:
            comp = np.where(Wt > 1e-9, C / np.maximum(Wt, 1e-9), np.nan)
            ks = np.full(NS, np.nan); qs = np.full(NS, np.nan)
            for j in range(NS):
                sl = slice(j * per, (j + 1) * per)
                x = f[:, sl].ravel(); y = comp[:, sl].ravel()
                ok = (np.isfinite(x) & np.isfinite(y) & (w[:, sl].ravel() > 0.5)
                      & (Wt[:, sl].ravel() > 0.05) & (x > 0))
                if ok.sum() < 50:
                    continue
                A = np.vstack([x[ok], np.ones(int(ok.sum()))]).T
                yy_ = y[ok]
                sol, *_ = np.linalg.lstsq(A, yy_, rcond=None)
                # robust: two passes of 3-MAD residual rejection (audit 2026-10-10)
                for _it in range(2):
                    res = yy_ - A @ sol
                    mad = 1.4826 * float(np.median(np.abs(res - np.median(res)))) + 1e-12
                    keep = np.abs(res) < 3.0 * mad
                    if keep.sum() < 50 or keep.all():
                        break
                    sol, *_ = np.linalg.lstsq(A[keep], yy_[keep], rcond=None)
                ks[j], qs[j] = sol
            if np.isfinite(ks).sum() >= 20:
                k, ck = smooth(ks, 1.0); q, cq = smooth(qs, 0.0)
                km = float(np.mean(k))
                if np.isfinite(km) and km > 1e-6:
                    k = k / km                       # azimuthal mean 1
                    q = q - float(np.mean(q))        # azimuthal mean 0
                    # CAPPED (audit 2026-10-10): more than +-15 % of azimuthal
                    # gain, or an offset beyond 5 % of the tier's own median,
                    # is not diffuse light on a prime lens; it is the fit
                    # following the limb or the noise. The cap is logged by
                    # the caller through ldic_k_spread_pct.
                    _qm = 0.05 * float(np.nanmedian(np.abs(f[np.isfinite(f) & (w > 0.5)]))) if (np.isfinite(f) & (w > 0.5)).any() else 0.0
                    if float(np.max(np.abs(k - 1.0))) > _LDIC_K_CAP or (_qm > 0 and float(np.max(np.abs(q))) > _qm):
                        _sc = min(1.0, _LDIC_K_CAP / max(float(np.max(np.abs(k - 1.0))), 1e-9),
                                  (_qm / max(float(np.max(np.abs(q))), 1e-9)) if _qm > 0 else 1.0)
                        k = 1.0 + (k - 1.0) * _sc
                        q = q * _sc
                        if ck is not None:
                            ck = np.asarray(ck, np.float64) * _sc + (1.0 - _sc) * km * np.eye(1, len(ck), 0)[0]
                        if cq is not None:
                            cq = np.asarray(cq, np.float64) * _sc
                    # the same normalisation on the coefficients, so the
                    # continuous form and the sampled form are the same
                    # function: scale everything by km, then drop the constant
                    # term of q (B's first column is the constant 1).
                    if ck is not None:
                        ck = np.asarray(ck, np.float64) / km
                    if cq is not None:
                        cq = np.asarray(cq, np.float64).copy()
                        cq[0] = 0.0
                    if np.isfinite(k).all() and np.isfinite(q).all():
                        out[sec] = (k.astype(np.float32), q.astype(np.float32),
                                    ck, cq)
        adj = f
        if sec in out:
            kk, qq, ck, cq = out[sec]
            if ck is not None and cq is not None:
                # continuous, exactly as the merge applies it -- so the running
                # composite the NEXT tier is fitted against is the same
                # function, not a staircase version of it
                ang = np.arange(NA) / NA * 2 * np.pi
                kf = np.full(NA, ck[0]); qf = np.full(NA, cq[0])
                for o in range(1, _LDIC_ORDER + 1):
                    c, sn = np.cos(o * ang), np.sin(o * ang)
                    kf += ck[2 * o - 1] * c + ck[2 * o] * sn
                    qf += cq[2 * o - 1] * c + cq[2 * o] * sn
            else:
                kf = np.repeat(kk, per)[:NA]; qf = np.repeat(qq, per)[:NA]
            adj = f * kf[None, :] + qf[None, :]
        good = np.isfinite(adj) & (w > 0)
        C += np.where(good, adj * w, 0.0); Wt += np.where(good, w, 0.0)
    return out


def _bayer_planes(cfa):
    """The three colour planes of an RGGB mosaic at half resolution.

    R is [0::2, 0::2], B is [1::2, 1::2], G is the mean of the two greens. The
    result is the same shape as `stacks_half` and shares its geometry, so the
    ring grids and masks built for the luminance fit index all four identically.
    Each plane is offset from the quad centre by half a photosite; at ring-median
    scale that is far below the measurement.

    Built on demand and thrown away, never held for every tier at once: three
    half-res planes are 0.75x the size of the full-res mosaic they come from, and
    a long bracket at full frame already keeps gigabytes of those.

    CROPPED TO EVEN DIMENSIONS FIRST. A stacked mosaic is not guaranteed to have
    an even number of rows and columns -- the alignment shift trims the border it
    vacated, and it can trim an odd number. On a 4015-row mosaic cfa[0::2] has
    2008 rows and cfa[1::2] has 2007, so averaging the two greens raises
    "operands could not be broadcast together", which is exactly how this failed
    on a test bracket: (2008,3010) against (2007,3010). Dropping the last
    row and column costs a half-pixel strip at one edge and makes all four quads
    the same shape.
    """
    h = (cfa.shape[0] // 2) * 2
    w = (cfa.shape[1] // 2) * 2
    cfa = cfa[:h, :w]
    return {"R": cfa[0::2, 0::2],
            "G": 0.5 * (cfa[0::2, 1::2] + cfa[1::2, 0::2]),
            "B": cfa[1::2, 1::2]}


_CHANNELS = ("R", "G", "B")


def _linfit_mad(x, y, nmin=200, nmax=100000, rng=None):
    """Straight-line fit by MINIMISING MEAN ABSOLUTE DEVIATION. y = a + b*x.

    This is what the linear fit of a widely used astronomy package actually
    does, and it is NOT least squares. From its class reference:

        "Robust straight line fitting by minimization of mean absolute
         deviation."

    and of the intercept:

        "a ... represents a constant additive pedestal present in the whole
         dataset"

    Its outlier resistance comes from the L1 objective itself rather than from
    any rejection step; the class documents no rejection parameters at all. The
    published fit's *process* adds a plain value-range filter (its reject-low and
    reject-high) BEFORE this fit, which is a different mechanism again -- see
    the caller.

    WHY IT MATTERS THAT THIS IS NOT LEAST SQUARES. 0.22.43 implemented the fit
    as least squares with sigma clipping, on the reasoning that "fit, throw out
    outliers, refit" is the same idea. It is not the same estimator: L1 puts the
    line through the bulk of the data and lets distant points stay distant,
    while clipped L2 decides membership first and then fits the survivors as if
    they were all there was. On a corona bracket the "outliers" are stars,
    prominences and residual alignment error along steep gradients -- real
    structure, not noise -- and the two estimators treat them differently.

    Algorithm is the standard one for this objective (Numerical Recipes 15.7,
    `medfit`): for a given slope the optimal intercept is the MEDIAN of
    (y - b*x), so the problem reduces to one dimension, and the derivative
    sum(x*sign(residual)) is monotonic in b and bracketed and bisected from the
    least-squares solution.

    CHECKED AGAINST THE REAL THING. That package's linear fit was run on two real
    frames of the reference bracket (1/13 s as reference, 1/8 s as target) and
    this function on the same two files decoded to sensor channels:

        channel   reference     ours     difference
        G          0.625255   0.624724     -0.08%

    Green is the honest comparison, because it is the one channel that package's
    RAW loading leaves closest to the sensor. Agreement to 0.08% on 44 million
    pixels says the ESTIMATOR is right.

    Red and blue did not match, and the reason is not the fit. Its RAW loader
    was set to VNG interpolation with camera white balance, black point
    correction and highlight clipping (read off the preferences dialog), and
    those steps CREATE the colour difference. Same two frames, same fit, same
    0.92 window, varying only what the fit was given:

        sensor channels, no demosaic          R/G 0.9988   B/G 0.9997
        VNG demosaic, no white balance        R/G 1.0069   B/G 0.9819
        VNG demosaic + camera white balance   R/G 1.0333   B/G 0.9835
        reference (VNG + camera WB)           R/G 1.0181   B/G 0.9721

    The sensor channels show no colour difference at all. Demosaicing adds
    some, white balance adds more, and the reference lands in the same region --
    not on our exact figure, because its normalisation differs from dcraw's,
    but the mechanism is not in doubt. VNG is gradient-directed, so it
    interpolates R and B differently in two frames whose gradients differ, and
    the two frames of a bracket differ exactly there: around the limb, where
    the longer one is closer to clipping.

    THE CONSEQUENCE FOR WHERE WE APPLY IT. Because the reported per-channel
    slopes depend on the preprocessing, a fit run after a demosaic and a white
    balance is partly measuring those rather than a difference between the two
    exposures. Anyone comparing our per-channel numbers against a linear fit run
    in that package will find ours smaller, and this table is the reason. `_linfit_chain` therefore fits in the sensor
    channel domain, before white balance, where the three channels are
    independent measurements of the same photons. That is a deliberate choice
    and this is the evidence for it.

    Returns (b, a, n_used) -- slope first, to match _linfit_clipped's order.
    """
    m = np.isfinite(x) & np.isfinite(y)
    n = int(m.sum())
    if n < nmin:
        return np.nan, np.nan, n
    X, Y = x[m], y[m]
    if n > nmax:                      # the fit does not need more than this
        r = rng if rng is not None else np.random.default_rng(0)
        k = r.choice(n, nmax, replace=False)
        X, Y = X[k], Y[k]
    N = X.size
    sx = X.sum(); sy = Y.sum(); sxx = float(X @ X); sxy = float(X @ Y)
    den = N * sxx - sx * sx
    if not np.isfinite(den) or den == 0:
        return np.nan, np.nan, n
    bb = (N * sxy - sx * sy) / den                     # least-squares start
    aa = (sxx * sy - sx * sxy) / den
    chi2 = float(np.sum((Y - (aa + bb * X)) ** 2))
    sigb = np.sqrt(chi2 / den) if chi2 > 0 else 0.0

    def rof(b):
        a = float(np.median(Y - b * X))
        d = Y - (a + b * X)
        return float(np.sum(X * np.sign(d))), a

    b1 = bb
    f1, a1 = rof(b1)
    if sigb <= 0 or not np.isfinite(f1):
        return float(bb), float(aa), n
    b2 = bb + np.sign(f1) * 3.0 * sigb
    f2, a2 = rof(b2)
    guard = 0
    while f1 * f2 > 0 and guard < 60:                  # bracket the root
        bb = b2 + 1.6 * (b2 - b1)
        b1, f1 = b2, f2
        b2 = bb
        f2, a2 = rof(b2)
        guard += 1
    if f1 * f2 > 0:
        return float(b1), float(a1), n
    tol = max(abs(sigb) * 0.001, 1e-12)
    a = a1
    while abs(b2 - b1) > tol:                          # bisect
        bb = b1 + 0.5 * (b2 - b1)
        if bb == b1 or bb == b2:
            break
        f, a = rof(bb)
        if f * f1 >= 0:
            f1, b1 = f, bb
        else:
            f2, b2 = f, bb
    b = 0.5 * (b1 + b2)
    a = rof(b)[1]
    return float(b), float(a), n


def _linfit_clipped(x, y, iters=4, clip=3.0, nmin=200):
    """Least squares y = k*x + q with sigma-clipping (a linear fit as astronomy software does it).

    Both parameters at once, and that is the whole point: a slope and an offset
    fitted one after the other are degenerate -- whichever is fitted first
    absorbs the other's error, in either direction. See the caller.

    The clipping is on the residual, re-estimated from the median absolute
    deviation each round, which is what makes this survive a prominence, a hot
    pixel or a star in the comparison region. Returns (k, q, n_used); k is NaN
    if there was never enough to fit.
    """
    m = np.isfinite(x) & np.isfinite(y)
    k = q = np.nan
    for _ in range(iters + 1):
        nu = int(m.sum())
        if nu < nmin:
            return np.nan, np.nan, nu
        xm, ym = x[m], y[m]
        A = np.empty((nu, 2), np.float64)
        A[:, 0] = xm
        A[:, 1] = 1.0
        try:
            (k, q), *_ = np.linalg.lstsq(A, ym, rcond=None)
        except np.linalg.LinAlgError:
            return np.nan, np.nan, nu
        del A, xm, ym
        r = y - (k * x + q)
        rm = float(np.median(r[m]))
        sd = 1.4826 * float(np.median(np.abs(r[m] - rm)))
        if not np.isfinite(sd) or sd <= 0:
            break
        nm = m & (np.abs(r - rm) < clip * sd)
        if int(nm.sum()) == nu:
            break
        m = nm
    return float(k), float(q), int(m.sum())


# The published fit's value-range rejection, in fractions of full scale. The PROCESS
# applies these before the fit; its library class documents no rejection at all, so
# this is the process's own step and not part of the estimator.
#
# CONFIRMED against a real installation of that package: the tool opens with
# Reject low 0.000000 and Reject high 0.920000. Neither documentation page
# states the defaults, so this came from the dialog itself.
#
# 0.92 is worth noting next to our own numbers rather than just copied: the
# merge weight already goes hard to zero above 0.97 of saturation and starts
# its knee at 0.87, so the published fit's upper limit sits between the two. Three
# independent choices landing in the same band is mild evidence that the band
# is right, not that anyone copied anyone.
_LINFIT_REJECT_LOW = 0.0
_LINFIT_REJECT_HIGH = 0.92


def _linfit_chain(bayer, sat_half, secs, links_good, cal, sat_level, pedestal,
                progress, stats, shifts=None):
    """The published photometric combine: a per-channel LINEAR FIT between neighbours.

    THE PUBLISHED METHOD, implemented as described rather than as re-derived.
    From a conference talk on eclipse HDR processing (~52:36-55:22, ~58:10-59:23,
    ~1:00:27-1:01:06) and its slides:

      - each exposure is fitted to its NEIGHBOUR, not to a distant reference,
        because adjacent frames overlap best;
      - the chain runs between NEIGHBOURS -- 2->1, 3->2, 4->3 -- because
        adjacent frames overlap best. The published reference is the longest exposure and
        the talk accepts the propagation risk explicitly; we reference the middle
        tier instead, for a reason measured on a 14-tier bracket and set out
        at the chaining step below;
      - the fit is an astronomy package's linear fit: a slope AND an offset, PER COLOUR
        CHANNEL (the slide shows Y = 3.05x + -0.01);

    WHAT THAT FIT ACTUALLY IS, from its own documentation rather than from an
    assumption about it. Its class reference calls it "robust straight line
    fitting by minimization of mean absolute deviation", describes the intercept
    as "a constant additive pedestal present in the whole dataset", and
    documents NO rejection parameters -- the robustness is the L1 objective
    itself. The process wrapped around it adds a plain value-range filter
    (reject-low / reject-high) before the fit. So there are two separate
    mechanisms, and 0.22.43 had neither of them right: it used least squares
    with sigma clipping for both. Corrected in 0.22.44; see `_linfit_mad`.
      - and the stated reason it matters: "you see a lot of HDR techniques, if
        they don't perform this step, they have ringing ... those ringing
        artifacts if you don't perform this step".

    WHAT WE HAD, AND WHY THIS IS NOT THE SAME. The shipped chain is a special
    case of this one with two constraints bolted on: the slope is a single
    scalar per tier fitted on LUMINANCE and shared by R, G and B, and the offset
    is ONE number shared by every tier as well as every channel. In the shipped
    form a tier's value is

        (raw - pedestal) / (sec * cal[sec])

    which is exactly `K * (raw/sec) + Q` with K constrained to 1/cal and Q
    constrained to -pedestal/(sec*cal). This function lets K and Q be free, per
    tier and per channel, which is what the published fit does.

    ON THE MEASUREMENTS THAT SAID IT WOULD NOT HELP MUCH. Measured on a 14-tier
    test set, the colour freedom buys nothing resolvable (the three channels
    agree to within the ~1% the measurement itself can distinguish) and the
    per-pair offset improves link agreement most on the LONG tiers, which build
    the outer corona rather than the near-limb band where the rings sit. That is
    an argument about size, not about correctness, and it is measured on one
    bracket with an estimator that has already been wrong twice in this file's
    history. The published method is the defensible default to offer, so it is
    offered, and the measurement stands beside it rather than in place of it.

    ONE PROPERTY OF THE METHOD, NOT A BUG IN THIS CODE. A chain of pairwise
    fits equalises every tier ONTO the reference; it cannot see an offset the
    reference itself carries, because nothing is left to compare it against.
    Verified on a synthetic bracket with +9/+4/-3 ADU injected into every tier:
    the fit recovers it on all tiers except the reference, which comes out at
    exactly 0 by construction. So a black-level residual COMMON to the whole
    bracket survives this mode, where the shipped shared pedestal removed it.
    That is the better failure of the two -- a common offset is a uniform error
    in the composite, while the per-tier part, which this does remove, is the
    one that arrives divided by the exposure time and shows up as tier
    disagreement in the outer field. Worth knowing on a bracket whose fitted
    pedestal is large: it was -0.46 ADU on the reference test set (nothing) and +2.87
    ADU on another one (not nothing).

    THE DEFAULT SINCE 0.22.86, and a toolbar setting -- "Photometry", with
    "Single scale factor" for the old behaviour. Opt-in through a marker file
    from 0.22.68 until then, which is how it should have started and not how it
    should have stayed: an invisible setting cost five test runs,
    reported and discussed as linear-fit results on folders that had no marker
    in them. ECLIPSEFORGE_PHOTOMETRY still overrides the toolbar in either
    direction (`linfit` or `scalar`) for a bisect, and the marker files are
    still honoured.

    Returns ({sec: K[3]}, {sec: Q[3]}) in the convention

        value_on_common_scale = K[sec] * (raw_channel / sec) + Q[sec]

    normalised so the middle tier's mean slope is 1.0, which is the scale the
    rest of the pipeline already expects (cal[mid] == 1). Returns (None, None)
    if the chain could not be built.
    """
    n = len(secs)
    if n < 2:
        return None, None
    mid = n // 2
    rs = np.random.default_rng(0)
    k_link = np.ones((n - 1, 3))
    q_link = np.zeros((n - 1, 3))
    # Which links carried NO usable overlap at all. A link like that tells you
    # nothing about colour, and the chaining below must not carry a colour
    # correction across it -- see the note beside _blind. (0.22.79)
    blind = np.zeros(n - 1, bool)
    nfell = 0
    nqcap = 0
    modes = []
    _prev = None
    for i in range(n - 1):
        pa = _prev if _prev is not None else _bayer_planes(bayer[secs[i]])
        pb = _bayer_planes(bayer[secs[i + 1]])
        _prev = pb
        # THE PAIR COMPARED IN ONE PLACE (2026-11-27): `shifts` holds where
        # each tier sits against the others when they lie far apart (see
        # _link_shift in run); the next tier is moved onto this one before
        # the pixel-by-pixel fit. None (tiers together): as before.
        if shifts:
            _d = (shifts[secs[i + 1]][0] - shifts[secs[i]][0], shifts[secs[i + 1]][1] - shifts[secs[i]][1])
            pb = {c_: ndimage.shift(v_, _d, order=1, mode="nearest") for c_, v_ in pb.items()}
        _qbad = False
        g = links_good[i]
        if g is not None:
            _h = min(g.shape[0], pa["R"].shape[0])
            _w = min(g.shape[1], pa["R"].shape[1])
            g = g[:_h, :_w]
        if g is None or int(g.sum()) < 1000:
            nfell += 1
            blind[i] = True
            del pa
            continue
        _ng = int(g.sum())
        sub = (rs.choice(_ng, 300000, replace=False) if _ng > 300000
               else slice(None))
        _h, _w = g.shape
        # The published fit's reject-low / reject-high: a plain value-range filter on
        # BOTH images, applied before the fit, in fractions of full scale. Not
        # an outlier test -- the estimator does its own robustness -- so it uses
        # the raw level, and the same pixels for all three channels.
        _lvA = np.zeros_like(pa["G"][:_h, :_w][g][sub])
        _lvB = np.zeros_like(_lvA)
        for c in _CHANNELS:
            _wt = 2.0 if c == "G" else 1.0
            _lvA += _wt * pa[c][:_h, :_w][g][sub]
            _lvB += _wt * pb[c][:_h, :_w][g][sub]
        _sl = max(float(sat_level), 1e-9)
        _keep = ((_lvA / 4.0 / _sl > _LINFIT_REJECT_LOW)
                 & (_lvA / 4.0 / _sl < _LINFIT_REJECT_HIGH)
                 & (_lvB / 4.0 / _sl > _LINFIT_REJECT_LOW)
                 & (_lvB / 4.0 / _sl < _LINFIT_REJECT_HIGH))
        # HOW MUCH THE LINK CAN ACTUALLY CONSTRAIN. Two free parameters need
        # pixels where BOTH exposures carry real signal, not merely pixels the
        # mask let through. On a 14-tier bracket the short end has almost none:
        # measured on the reference set, the 1/4000->1/2000 link had ZERO
        # pixels above 2% of saturation in both tiers and the 1/2000->1/500
        # link had 23. Fitted anyway, the slope and the offset traded against
        # each other and returned a per-tier factor of 2.529 where the scalar
        # chain read 1.273, and the tiers then agreed three times WORSE at the
        # limb (variance 0.074 -> 0.206).
        #
        # So the model is reduced to what the data supports:
        #   plenty of overlap  -> slope and offset, the full published fit
        #   thin overlap       -> slope only; an offset there is fitted noise
        #   almost none        -> the exposure ratio, as the scalar chain does
        _both = ((_lvA / 4.0 / _sl > 0.02) & (_lvB / 4.0 / _sl > 0.02))
        _nboth = int(_both.sum())
        del _lvA, _lvB
        if int(_keep.sum()) < 1000:
            _keep = slice(None)
        _mode = ("full" if _nboth >= 5000
                 else "slope" if _nboth >= 500 else "ratio")
        modes.append(_mode)
        if _mode == "ratio":
            nfell += 3
            del pa
            continue
        for j, c in enumerate(_CHANNELS):
            # The shared pedestal comes off BEFORE the pairwise fit. The two
            # corrections do different jobs and neither replaces the other: the
            # pedestal removes the offset COMMON to the whole bracket, which a
            # chain of pairwise fits is blind to by construction, and the fitted
            # q removes what DIFFERS between two exposures. 0.22.43 switched the
            # shared one off on the assumption that the per-link offsets replaced it;
            # they do not, and the leftover then reached the sky-gradient step
            # and was removed as if it were sky (its blue span went 1.41x ->
            # 1.83x on the reference bracket).
            x = (pa[c][:_h, :_w][g][sub][_keep] - pedestal) / secs[i]
            y = (pb[c][:_h, :_w][g][sub][_keep] - pedestal) / secs[i + 1]
            # MAD minimisation, as the reference linear fit does it -- not least
            # squares with clipping, which is what 0.22.43 used.
            k, q, _nk = _linfit_mad(x, y, rng=rs)
            if _mode == "slope":
                # Refit through the origin once the offset is dropped, rather
                # than keeping a slope that was fitted alongside one.
                _m = np.isfinite(x) & np.isfinite(y)
                k = (float(np.median(y[_m] / np.maximum(x[_m], 1e-9)))
                     if _m.any() else np.nan)
                q = 0.0
            # Same implausibility guard the luminance chain uses. A link a
            # scalar fit would have thrown away must not enter this one either;
            # falling back to the exposure ratio means k=1, q=0 in these
            # exposure-normalised units.
            #
            # AND A GUARD ON THE OFFSET (0.22.80), which this never had. The
            # slope was checked and q was taken on trust, so a link whose fit
            # ran away in the offset went straight into the chain. On one
            # long-focal-length test set every tier with real overlap needed |q| of 50-260
            # in these units, and the 0.5s->1s link -- the last one carrying any
            # signal at all -- returned 1149, 1171 and 899. Those propagate to
            # every longer tier, i.e. the whole outer corona.
            #
            # The scale to judge q against is the signal the link was fitted on.
            # An offset worth a large fraction of the median level is not a
            # black-level residual, which is what this term exists to model; it
            # is the fit trading slope against offset on data that cannot
            # constrain both. Falling back to slope-only keeps what the link
            # does know -- the ratio -- and discards what it does not.
            # Judged PER LINK, not per channel: an offset kept on two channels
            # and dropped on the third would itself be a colour error, so the
            # verdict is recorded here and applied to all three below.
            _lvl = float(np.median(np.abs(y[np.isfinite(y)]))) if y.size else 0.0
            if (np.isfinite(q) and _lvl > 0
                    and abs(q) > _OFFSET_MAX_FRAC * _lvl):
                _qbad = True
            if not np.isfinite(k) or k <= 0 or abs(np.log(k)) > np.log(2.5) \
                    or not np.isfinite(q):
                nfell += 1
            else:
                k_link[i, j], q_link[i, j] = k, q
            del x, y
        if _qbad:
            # Drop the offset for the whole link and keep the slopes. The link
            # still knows the RATIO; what it does not know is a black-level
            # residual, and it has just claimed one worth a fifth of the signal.
            q_link[i, :] = 0.0
            modes[-1] = "slope"
            nqcap += 1
        del pa
    del _prev

    # CHAIN FROM THE MIDDLE TIER, NOT THE LONGEST, AND HERE IS WHY.
    #
    # The published workflow chains from the longest exposure and says plainly that it accepts the
    # risk of propagating an error down the chain. That is a fair trade on ITS
    # bracket, which is four or five frames: nothing is more than a few links
    # from the reference. This app is routinely handed fourteen tiers spanning
    # 12.6 EV, and then the shortest exposure sits THIRTEEN links from the
    # longest -- every one of them contributing its own error, and the last two
    # of them fitted on almost no overlapping signal.
    #
    # Referencing the middle tier halves the worst case: no tier is more than
    # n/2 links away. It is the same choice the scalar chain already makes, for
    # the same reason, and it changes nothing about the fit itself -- only which
    # tier is declared to be 1.000.
    #
    # Measured: chaining from the longest on the reference bracket moved the
    # 1/4000 s tier from 1.273 to 2.529 and tripled the tier-to-tier
    # disagreement at the limb.
    #
    # Composing T_j = T_{j+1} o (k_j, q_j) gives K_j = K_{j+1} k_j and
    # Q_j = K_{j+1} q_j + Q_{j+1}; the same composition runs the other way for
    # tiers above the reference.
    K = np.ones((n, 3))
    Q = np.zeros((n, 3))
    # NO COLOUR ACROSS A BLIND LINK (0.22.79).
    #
    # A failed link leaves k=1, q=0, so the composition below hands the tier its
    # neighbour's ACCUMULATED K and Q unchanged -- including the per-channel
    # part, which was measured on the neighbour's data and says nothing about
    # this tier. Found on a long-focal-length test set, where the 1s->2s and
    # 2s->4s links had literally zero pixels carrying signal in both exposures:
    # the 1s tier's fit (red 9.7% above green, plus its offset) was inherited
    # verbatim by 2s and 4s, which are the tiers that carry the OUTER corona.
    # The merged red channel crossed zero at 3 R and ran to -1234 by 4 R, i.e.
    # 100% of pixels negative, and printed as a cyan ring.
    #
    # Scale may propagate across such a link -- the exposure ratio is still the
    # best estimate of it -- but colour may not. So the accumulated transform is
    # made ACHROMATIC at a blind link: all three channels take the mean, and the
    # offset is dropped, which is exactly what the scalar chain would do.
    #
    # A bracket whose links all fit is untouched: `blind` is all False and this
    # is the arithmetic it always was. Verified on the reference test set, where
    # every tier's K is distinct and no channel is negative anywhere.
    _flat = []
    for j in range(mid - 1, -1, -1):            # shorter than the reference
        K[j] = K[j + 1] * k_link[j]
        Q[j] = K[j + 1] * q_link[j] + Q[j + 1]
        if blind[j]:
            K[j] = np.full(3, float(np.mean(K[j])))
            Q[j] = np.zeros(3)
            _flat.append(secs[j])
    for j in range(mid + 1, n):                 # longer than the reference
        # invert the link: if y = k x + q maps j-1 onto j, then j onto j-1 is
        # x = (y - q)/k, so K_j = K_{j-1}/k and Q_j = Q_{j-1} - K_{j-1} q/k
        _k = np.where(np.abs(k_link[j - 1]) > 1e-9, k_link[j - 1], 1.0)
        K[j] = K[j - 1] / _k
        Q[j] = Q[j - 1] - K[j - 1] * q_link[j - 1] / _k
        if blind[j - 1]:
            # ACHROMATIC, AND Q DROPS TO ZERO (0.22.79, restored in .82).
            #
            # 0.22.80 made Q carry the neighbour's level instead, reasoning that
            # a blind link teaches us nothing so the neighbour's transform is
            # the honest one. On this bracket that carried the 1s tier's runaway
            # offset of about -1150 into every longer tier and the merge came
            # back 11% negative -- worse than the two thin rings it was meant to
            # remove. Measured on real data, zero is the better of the two.
            #
            # The step that leaves at the 1s/2s crossover is real and is what
            # those two thin rings are. Its CAUSE is the 1s tier's own offset,
            # which is five to eight times its neighbours'; the fix belongs
            # there, not here.
            K[j] = np.full(3, float(np.mean(K[j])))
            Q[j] = np.zeros(3)
            _flat.append(secs[j])

    # Put the result on the scale the rest of the pipeline expects. The shipped
    # convention is cal[mid] == 1, i.e. a mean slope of 1 at the middle tier;
    # The published chain is referenced to the longest exposure instead, so the two
    # differ by one constant. Normalising by the mean over the three channels
    # (not per channel) keeps whatever colour the fit found -- discarding it
    # here would silently reimpose the constraint this function exists to lift.
    _nrm = float(np.mean(K[mid]))
    if not np.isfinite(_nrm) or _nrm <= 0:
        progress.log("[warn] linear-fit chain: normalisation failed, scalar chain used", None)
        return None, None
    K /= _nrm
    Q /= _nrm
    if not (np.isfinite(K).all() and np.isfinite(Q).all()):
        progress.log("[warn] linear-fit chain: non-finite terms, scalar chain used", None)
        return None, None

    # 0.22.81 TRIED A NON-NEGATIVITY CONSTRAINT HERE AND IT WAS WRONG.
    #
    # The idea was sound -- K*x + Q maps a radiance to a radiance, so it must
    # not go negative -- but x_lo was taken as the 1st percentile of the whole
    # frame. That includes the occulted disc and the sky, which after pedestal
    # subtraction are noise centred on ZERO, so x_lo came out negative and the
    # constraint demanded a large POSITIVE offset: +41435 on the 1/2000s tier,
    # which is the one carrying the inner corona. That test set's render came back
    # entirely red.
    #
    # A constraint like this is only meaningful over the range where the tier
    # actually CONTRIBUTES to the merge -- where its saturation weight is
    # non-zero -- not over every pixel in its frame. Recorded here rather than
    # re-attempted, because three consecutive attempts to patch this from the
    # chain's downstream end each traded one artifact for another.

    Kd = {s: K[i].astype(np.float32) for i, s in enumerate(secs)}
    Qd = {s: Q[i].astype(np.float32) for i, s in enumerate(secs)}
    # How far this moves each tier against the scalar chain it replaces. 1/K is
    # the equivalent of cal[], so this is a like-for-like comparison.
    _dev, _worst = 0.0, None
    for i, s in enumerate(secs):
        c_equiv = 1.0 / max(float(np.mean(K[i])), 1e-9)
        d = abs(c_equiv / max(cal[s], 1e-9) - 1.0)
        if d > _dev:
            _dev, _worst = d, s
    _col = float(np.max(np.abs(K[mid] / max(float(np.mean(K[mid])), 1e-9) - 1.0)))
    stats["linfit_chain"] = {
        "K": {("%g" % s): [round(float(v), 5) for v in Kd[s]] for s in secs},
        "Q": {("%g" % s): [round(float(v), 4) for v in Qd[s]] for s in secs},
        "links_fallen_back": nfell,
        "link_model": {f"{_exp_name(secs[i])}->{_exp_name(secs[i + 1])}": m
                       for i, m in enumerate(modes)},
        "worst_dev_vs_scalar_pct": round(100 * _dev, 2),
        "worst_dev_tier": None if _worst is None else ("%g" % _worst),
        "colour_spread_at_mid_pct": round(100 * _col, 2)}
    # THE CHAIN MAY NOT RUN AWAY FROM THE DATA (2026-10-14).
    #
    # The scalar chain above is the measured reference: one factor per link,
    # fitted on the same overlaps. The linear fit is allowed to refine it --
    # colour, a small offset -- not to move a tier by half its brightness.
    # Measured worst change against the scalar chain:
    #
    #   set D, one bracket                   1.35 %   clean
    #   set B, one bracket                   8.2 %    clean
    #   reference set, one pass              14.1 %   clean
    #   set B, 7 brackets in 86 s          48.9 %   limb disagreement x12
    #   set D, 3 brackets                    62.7 %   isophote rings, K 0.44..1.53,
    #                                                 offsets to 11 000 ADU
    #
    # The two failures are repeated brackets: tiers shot minutes apart, through
    # changing haze and with the Moon moved, which a slope plus offset per link
    # reads as an exposure difference. Above the limit the whole linear fit is
    # dropped and the scalar chain used, and the log says so in orange.
    # ECLIPSEFORGE_LINFIT_MAXDEV sets the limit in percent (0 = no guard).
    _lim = float(os.environ.get("ECLIPSEFORGE_LINFIT_MAXDEV", "") or 25.0)
    if _lim > 0 and 100 * _dev > _lim:
        stats["linfit_chain"]["rejected"] = True
        stats["linfit_chain"]["rejected_reason"] = (
            f"worst change {100 * _dev:.1f}% > {_lim:.0f}%")
        progress.log(
            f"[warn] linear-fit chain moved {_exp_name(float(_worst))} by "
            f"{100 * _dev:.1f}% against the single-factor chain (limit {_lim:.0f}%; "
            f"{modes.count('slope')} slope-only, {modes.count('ratio')} ratio-only, "
            f"{len(_flat)} blind link(s)): single scale factor per tier used", None)
        return None, None
    # A RADIANCE MAY NOT GO NEGATIVE WHERE THE TIER CARRIES THE PICTURE
    # (0.30.2, 2026-11-12). The guard above judges the slopes; the offsets can
    # still run away on a link whose longer tier is clipped over most of the
    # frame. On a tightly framed test bracket (1/60-4 s, one frame each) the
    # 1.6 -> 4 s link carried offsets of R -105 / G -223 / B -34 and the merged
    # red was 0 in 100% of pixels beyond 5 R: a green ring, gone with the
    # single scale factor. 0.22.81 tried a non-negativity constraint over the
    # whole frame and failed because the disc and the sky are noise about zero;
    # this checks only where the tier is the one that counts -- unclipped, its
    # next longer tier clipped (or none), and its own green clearly above
    # zero -- and, rather than patching an offset, falls back to the scalar
    # chain, which is the measured cure. A bracket where no tier goes negative
    # there is untouched.
    _negmax, _negtier = 0.0, None
    try:
        for i, s_ in enumerate(secs):
            _pl = _bayer_planes(bayer[s_])
            _sh = (min(_pl["G"].shape[0], sat_half[s_].shape[0]),
                   min(_pl["G"].shape[1], sat_half[s_].shape[1]))
            _own = ~np.asarray(sat_half[s_][:_sh[0], :_sh[1]], bool)
            if i + 1 < n:
                _own &= np.asarray(sat_half[secs[i + 1]][:_sh[0], :_sh[1]], bool)
            _g = (_pl["G"][:_sh[0], :_sh[1]] - pedestal)
            _own &= _g > 8.0                    # ADU: real signal, not noise about zero
            _own = _own[::3, ::3]
            if int(_own.sum()) < 2000:
                del _pl
                continue
            _anyneg = np.zeros(int(_own.sum()), bool)
            for j, c in enumerate(_CHANNELS):
                _x = (_pl[c][:_sh[0], :_sh[1]][::3, ::3][_own] - pedestal) / s_
                _anyneg |= (Kd[s_][j] * _x + Qd[s_][j]) < 0
            _f = float(_anyneg.mean())
            if _f > _negmax:
                _negmax, _negtier = _f, s_
            del _pl, _anyneg
    except Exception as _e:
        progress.log(f"[warn] linear-fit chain: negativity check skipped ({_e})", None)
    stats["linfit_chain"]["neg_where_carrying_pct"] = round(100 * _negmax, 2)
    _nlim = float(os.environ.get("ECLIPSEFORGE_LINFIT_NEGMAX", "") or 1.0)
    if _nlim > 0 and 100 * _negmax > _nlim:
        stats["linfit_chain"]["rejected"] = True
        stats["linfit_chain"]["rejected_reason"] = (
            f"{100 * _negmax:.1f}% of the {_exp_name(float(_negtier))} tier's own pixels "
            f"negative after the fit")
        progress.log(
            f"[warn] linear-fit chain pushed a colour below zero on {100 * _negmax:.1f}% of "
            f"the pixels the {_exp_name(float(_negtier))} tier carries (limit {_nlim:g}%): "
            f"single scale factor per tier used", None)
        return None, None
    progress.log(
        f"[ok] linear-fit chain: max change {100 * _dev:.1f}% "
        f"({_exp_name(float(_worst)) if _worst else 'n/a'}), "
        f"colour spread {100 * _col:.1f}%, links {modes.count('full')} "
        f"slope+offset / {modes.count('slope')} slope / "
        f"{modes.count('ratio')} ratio, {nfell} fallback(s)"
        + (f", {nqcap} refitted through origin" if nqcap else "")
        + (f", {len(_flat)} blind link(s) without colour correction"
           if _flat else ""), None)
    return Kd, Qd


def _per_channel_photometry(bayer, sat_half, secs, ref, links_good, cal,
                            pedestal, cym, cxm, Rseed, sat_level, progress,
                            stats, wd=None):
    """Does any of our three photometric corrections depend on COLOUR?

    WHY THIS EXISTS. Every photometric correction in this pipeline is fitted on
    luminance and applied identically to R, G and B:

        per-tier scale   cal[s]      one scalar, fitted on the half-res luma
        additive offset  pedestal    one number, shared by every tier
        azimuthal gain   LDIC k,q    fitted on luma, applied to all channels

    The published method this is measured against -- an astronomy package's linear fit, as
    used in the published HDR eclipse workflow -- fits a slope AND an offset PER
    CHANNEL, chained from the longest exposure. Ours is more general in space
    (azimuthal, 60 segments, per tier; the published one is global) and strictly less general
    in colour (one channel; it uses three). If the tier-to-tier variation a real
    bracket carries has any colour in it -- thin cloud, changing airmass, the
    sky brightening through totality -- this pipeline cannot express it. It gets
    absorbed into the luminance fit as an average and comes back out as a colour
    error that varies with radius, which is what a corona reported as orange or
    green after merging would look like.

    So: fit all three corrections a second time, per channel, on the SAME pixels
    the luminance fit used, and report the spread. Nothing is corrected and no
    output changes. It is a number, so the decision about a per-channel
    photometric chain is made on four datasets instead of on a video.

    `bayer[s]` is one tier's stacked full-res RGGB mosaic in RAW ADU, before
    white balance -- the WB multiplier is one constant per channel and cancels
    exactly in a ratio between tiers, so the factors below are directly
    comparable across channels. `links_good[i]` is the boolean mask the
    luminance fit used for the link secs[i] -> secs[i+1]; reusing it is the
    point, because then the only thing that differs between the three channels
    is the data.

    Returns a dict for `stats`, or None if there was nothing to measure.
    """
    n = len(secs)
    out = {"scale": {}, "pedestal": {}, "ldic_k_spread_pct": {}}
    _dump = {} if wd else None

    # ONE SHAPE FOR EVERYTHING. The colour planes come from the full-res mosaic
    # and the masks from the half-res luminance stack, and the two need not agree
    # to the last row: an odd-sized mosaic loses its final row to _bayer_planes,
    # while sat_half kept it. Everything below is cropped to the smaller of the
    # two so a plane, a mask and a ring grid can always be indexed together.
    _Hh, _Wh = sat_half[secs[0]].shape
    _ph, _pw = _bayer_planes(bayer[secs[0]])["R"].shape
    _Hh, _Wh = min(_Hh, _ph), min(_Wh, _pw)

    def _fit(a):
        return a[:_Hh, :_Wh]

    # ---- ring samples, in ONE pass over the tiers --------------------------
    # The offset fit and the azimuthal fit both work on ring grids, so a tier's
    # planes are built once, sampled onto both grids, and dropped. What survives
    # the loop is a handful of (rings x angles) arrays per tier, which is
    # nothing.

    def _grid(r0, r1, step, nang, nmin):
        rmax = min(cym, cxm, _Hh - cym, _Wh - cxm) - 2.0
        rs = np.arange(r0 * Rseed, min(r1 * Rseed, rmax), step * Rseed)
        if rs.size < nmin:
            return None
        th = np.linspace(0, 2 * np.pi, nang, endpoint=False)
        return (np.clip((cym + rs[:, None] * np.sin(th)).astype(np.int32),
                        0, _Hh - 1),
                np.clip((cxm + rs[:, None] * np.cos(th)).astype(np.int32),
                        0, _Wh - 1))

    _gp = _grid(1.5, 3.5, 0.05, 720, 8)            # pedestal: the outer field
    _gl = _grid(1.00, 2.5, 0.02, 12 * _LDIC_SEGMENTS, 10)   # LDIC: 1.0-2.5 R
    _sl = max(float(sat_level), 1e-9)
    _pmed = {}          # sec -> {chan: ring medians}, NaN where the ring clips
    _lval = {}          # sec -> {chan: ring samples}
    _lw = {}            # sec -> LDIC weight, from luminance
    for s in secs:
        _pl = _bayer_planes(bayer[s])
        if _gp is not None:
            _ys, _xs = _gp
            _keep = (~sat_half[s][_ys, _xs]).mean(axis=1) > 0.98
            _pmed[s] = {c: np.where(_keep, np.median(_pl[c][_ys, _xs], axis=1),
                                    np.nan) for c in _CHANNELS}
        if _gl is not None:
            _ys, _xs = _gl
            _lval[s] = {c: _pl[c][_ys, _xs].astype(np.float64)
                        for c in _CHANNELS}
            # The weight is built from the LUMINANCE level, as in the shipped
            # LDIC fit, so all three channels are fitted on the same pixels for
            # the same reason and a channel is not selected differently just
            # because it is brighter.
            _fr = (_lval[s]["R"] + 2 * _lval[s]["G"] + _lval[s]["B"]) / 4.0 / _sl
            _u = np.clip((0.85 - _fr) / 0.10, 0, 1)
            _l = np.clip((_fr - 0.004) / 0.008, 0, 1)
            _w = (_u * _u * (3 - 2 * _u)) * (_l * _l * (3 - 2 * _l))
            _lw[s] = np.where(sat_half[s][_ys, _xs], 0.0, _w)
            del _fr, _u, _l, _w
        del _pl

    # ---- 1. the shared additive offset, per channel ------------------------
    # Same outer-field ring medians and the same fitter, one channel at a time.
    # A black-level residual that differs between channels is exactly the thing
    # a single shared pedestal cannot carry.
    #
    # REPORTED, NOT USED to correct anything below. On its own this estimator
    # cannot separate an offset from a gain: given a synthetic bracket carrying
    # a pure 3%-per-step COLOUR GAIN and no offset at all, it returns -17 and
    # +17 ADU of offset for R and B. The gain and the offset are degenerate
    # when each is fitted alone, in both directions, which is exactly why the
    # measurement that matters below fits the two together.
    try:
        if _pmed:
            _sc = np.asarray([s * cal[s] for s in secs], float)
            for c in _CHANNELS:
                _pr = np.asarray([_pmed[s][c] for s in secs], float)
                _P, _Praw, _sig, _b0, _b1 = _fit_pedestal(
                    _pr, _sc, _PEDESTAL_MAX * float(sat_level))
                out["pedestal"][c] = {"applied": round(float(_P), 3),
                                      "fitted": round(float(_Praw), 3),
                                      "scatter_before": round(float(_b0), 5),
                                      "scatter_after": round(float(_b1), 5)}
    except Exception as _e:
        out["pedestal"] = {"error": str(_e)}
    # ---- 1b. the same offsets, with the exposure ladder free ---------------
    # This one IS used, on FITS. See _fit_channel_floors for why it does not
    # inherit the degeneracy that keeps 1. above to reporting.
    # THE FLOOR FIT NEEDS THE FAINT FIELD, AND `_gp` CANNOT REACH IT.
    #
    # `_grid` caps its radius at the nearest frame edge, so on a bracket where
    # the disc fills the frame it stops early -- 2.85 R on a FITS test set. At
    # that radius the corona still swamps a hundred ADU of floor, the fit is
    # ill-conditioned, and with one free exposure per tier it can absorb the
    # mismatch into the ladder instead: the first real run returned an
    # effective exposure of -225% of the stated time, which is a negative
    # exposure, and reported floors that bore no relation to the measured ones.
    #
    # The corners of a frame sit further out than the edge midpoints, so a
    # MASK reaches where a ring grid cannot. Beyond 3 R the corona is faint
    # enough that a floor is a real fraction of the signal, which is the only
    # regime in which these two parameters separate.
    _fmed = {}
    try:
        _yy = np.arange(_Hh, dtype=np.float32)[:, None] - cym
        _xx = np.arange(_Wh, dtype=np.float32)[None, :] - cxm
        _rr = np.hypot(_yy, _xx)
        _fm = (_rr > 3.0 * Rseed)
        if int(_fm.sum()) >= 5000:
            for s in secs:
                _pl = _bayer_planes(bayer[s])
                _ok = _fm & (~sat_half[s])
                if int(_ok.sum()) < 5000:
                    continue
                _fmed[s] = [float(np.median(_pl[c][_ok])) for c in _CHANNELS]
                del _pl
    except Exception:
        _fmed = {}

    try:
        if _fmed:
            _scal = {s: _fmed[s] for s in secs if s in _fmed}
            _scal = {s: v for s, v in _scal.items()
                     if np.isfinite(np.asarray(v, float)).all()}
            # Hand it the MEASURED effective exposure, not the stated one. See
            # the note in _fit_channel_floors: with the ladder free, a bracket
            # whose headers are wrong sends the fit into the ladder instead of
            # the floors, and the guard then refuses the whole thing.
            # ONLY THE TIERS WHERE A FLOOR IS STILL PART OF THE SIGNAL.
            #
            # The model is one rate plus one floor per channel. It breaks on the
            # long end of the FITS test set, where the corner level rises ~2.0x
            # per 1.5x step -- the sky brightened through the end of totality,
            # so a constant rate cannot describe it, and with all 18 tiers in
            # the residual is 3.5% and the fit is refused. Those tiers carry no
            # information about a floor anyway: at 15 s the floor is 0.5% of the
            # corner level.
            #
            # So keep a tier while the floor is at least about a tenth of what
            # it reads. Measured on that set, residual against the cut:
            #
            #     tiers kept      6      7      8     10     11     18
            #     residual    2.53%  1.76%  1.05%  0.25%  0.16%  3.50%
            #
            _lv = {s: float(np.mean(_scal[s])) for s in _scal}
            _lo = min(_lv.values()) if _lv else 0.0
            _keep = [s for s in secs if s in _scal
                     and _lv[s] <= _CH_MAX_LEVEL_RATIO * max(_lo, 1e-9)]
            if len(_keep) >= _CH_MIN_TIERS:
                _scal = {s: _scal[s] for s in _keep}
            _sv = {s: float(s) * float(cal.get(s, 1.0) or 1.0)
                   for s in secs if s in _scal}
            _d, _dinfo = _fit_channel_floors(
                _scal, [s for s in secs if s in _scal], exposures=_sv)
            out["channel_floors"] = _dinfo
            out["channel_floor_deltas"] = [float(x) for x in _d]
    except Exception as _e:
        out["channel_floors"] = {"error": str(_e)}
    del _pmed
    _pv = [v["applied"] for v in out["pedestal"].values()
           if isinstance(v, dict) and np.isfinite(v.get("applied", np.nan))]
    _ped_spread = (max(_pv) - min(_pv)) if len(_pv) == 3 else None
    # ---- 2. slope AND offset together, per link, per channel ---------------
    # This is the measurement the rest of the check rests on, and it is a
    # deliberate copy of the published method being compared against: a linear
    # fit of each exposure against its neighbour, with outlier rejection,
    # yielding a slope and an offset -- an astronomy package's linear fit, as used in the
    # HDR eclipse workflow this pipeline is measured against.
    #
    # JOINTLY, because separately does not work. A synthetic bracket carrying a
    # pure per-channel OFFSET reads as a 39% colour gain if the offset is not
    # removed first; a synthetic carrying a pure per-channel GAIN makes the
    # offset estimator invent +-17 ADU. Fitting one and then the other picks up
    # whichever error was fitted first. A single fit over the link's full
    # dynamic range constrains both, and recovers each cleanly on the same two
    # synthetics.
    #
    # x and y are exposure-normalised, so a slope of 1.000 means the two tiers
    # agree once their shutter speeds are accounted for -- the same convention
    # as cal[].
    _rat = {c: [] for c in _CHANNELS}
    _off = {c: [] for c in _CHANNELS}
    _band_rat = {"lo": {c: [] for c in _CHANNELS},
                 "hi": {c: [] for c in _CHANNELS}}
    _prev = None
    _rs2 = np.random.default_rng(0)
    for i in range(n - 1):
        pa = _prev if _prev is not None else _bayer_planes(bayer[secs[i]])
        pb = _bayer_planes(bayer[secs[i + 1]])
        _prev = pb
        g = None if links_good[i] is None else _fit(links_good[i])
        if g is None or g.sum() < 1000:
            for c in _CHANNELS:
                _rat[c].append(0.0); _off[c].append(np.nan)
                _band_rat["lo"][c].append(np.nan)
                _band_rat["hi"][c].append(np.nan)
            continue
        # A link can select millions of pixels and the fit does not need them; a
        # fixed seed keeps the number reproducible from run to run. The
        # subsample indexes INTO the mask-compacted array rather than into the
        # full plane, because `plane[g]` already compacts in one step and gives
        # the same pixels in the same order for every channel -- whereas
        # ravel()ing a strided colour plane copies the whole thing first.
        _ng = int(g.sum())
        sub = (_rs2.choice(_ng, 300000, replace=False) if _ng > 300000
               else slice(None))
        # SIGNAL BANDS, to tell a real colour gain from sensor non-linearity.
        # A gentle roll-off near the top of the range is not the same size in
        # every channel, because the channels sit at different raw levels for
        # the same scene, so it can MANUFACTURE a colour tilt. A true gain
        # difference cannot know how bright the pixel is. So the same fit is
        # repeated on a faint band and a bright band, defined once from the
        # LONGER tier's luminance so all three channels use identical pixels:
        # if the tilt is the same in both bands it is a gain, and if it is much
        # larger in the bright band it is non-linearity.
        _lb = ((_fit(pb["R"]) + 2 * _fit(pb["G"]) + _fit(pb["B"]))[g][sub]
               / 4.0 / max(float(sat_level), 1e-9))
        _bands = {"lo": (_lb > 0.02) & (_lb < 0.20),
                  "hi": (_lb > 0.35) & (_lb < 0.85)}
        _keepxy = {}
        for c in _CHANNELS:
            x = _fit(pa[c])[g][sub] / secs[i]
            y = _fit(pb[c])[g][sub] / secs[i + 1]
            if _dump is not None:
                # A thinned copy of the actual pixel pairs this link was fitted
                # on. THE POINT: every question asked of this measurement so far
                # -- chain or per link, which signal band, which estimator, how
                # to reject outliers -- has needed another full run of the
                # pipeline to answer. The samples are what the estimator sees,
                # so keeping them lets the next estimator be tried on the same
                # real data without re-stacking anything.
                _st = max(1, x.size // 40000)
                _keepxy[f"{i}_{c}_x"] = x[::_st].astype(np.float32)
                _keepxy[f"{i}_{c}_y"] = y[::_st].astype(np.float32)
            for _bn, _bm in _bands.items():
                # NaN, never 0.0, when the band cannot be fitted. 0.0 is a log
                # ratio of exactly 1.000 -- "the channels agree perfectly" --
                # and a rejected fit reported that way is indistinguishable
                # from a clean result. It happened: two links of a real run
                # printed R/G and B/G of exactly 1.0000 in the bright band
                # because all three channels had been rejected there.
                _bk = np.nan
                if int(_bm.sum()) >= 2000:
                    _bk, _, _ = _linfit_clipped(x[_bm], y[_bm])
                _band_rat[_bn][c].append(
                    np.nan if (not np.isfinite(_bk) or _bk <= 0
                               or abs(np.log(_bk)) > np.log(2.5))
                    else float(np.log(_bk)))
            k, q, _nk = _linfit_clipped(x, y)
            # same implausibility guard as the luminance chain, so a link the
            # luminance fit would have thrown away cannot show up here as a
            # colour effect
            if not np.isfinite(k) or k <= 0 or abs(np.log(k)) > np.log(2.5):
                _rat[c].append(0.0); _off[c].append(np.nan)
            else:
                _rat[c].append(float(np.log(k)))
                # q comes out in exposure-normalised units, where it is
                # dominated by the exposure ratio and unreadable. If both tiers
                # carry the same raw offset P, then
                #     y = k*x + P*(1/s_b - k/s_a)
                # so dividing q by that bracket puts it back into RAW ADU, on
                # the same scale as the shared pedestal, and the two can be
                # compared directly. Verified on a synthetic: +6 ADU injected,
                # +6.00 recovered.
                _d = 1.0 / secs[i + 1] - k / secs[i]
                _off[c].append(float(q / _d) if abs(_d) > 1e-9 else np.nan)
            del x, y
        if _dump is not None:
            _dump.update(_keepxy)
            _dump[f"{i}_lum"] = _lb[::max(1, _lb.size // 40000)].astype(np.float32)
            _dump[f"{i}_secs"] = np.array([secs[i], secs[i + 1]], np.float64)
        del _keepxy
        del pa
    del _prev

    def _chain(rat):
        lf = np.zeros(n)
        for i in range(ref, n - 1):
            lf[i + 1] = lf[i] + rat[i]
        for i in range(ref, 0, -1):
            lf[i - 1] = lf[i] - rat[i - 1]
        return {("%g" % s): round(float(np.exp(lf[i])), 5)
                for i, s in enumerate(secs)}

    for c in _CHANNELS:
        out["scale"][c] = _chain(_rat[c])
    out["link_offset"] = {
        c: {f"{_exp_name(secs[i])}->{_exp_name(secs[i + 1])}":
            (None if not np.isfinite(_off[c][i]) else round(_off[c][i], 4))
            for i in range(n - 1)} for c in _CHANNELS}

    # The number that matters: how far apart are the three chains on each tier,
    # after taking out the fact that the reference tier is 1.000 in all three by
    # construction. Expressed against G, which is where the luminance sits.
    _tilt, _worst_scale, _worst_tier = {}, 0.0, None
    for s in secs:
        k = "%g" % s
        gg = out["scale"]["G"][k]
        if gg > 1e-9:
            _tilt[k] = {"R_over_G": round(out["scale"]["R"][k] / gg, 5),
                        "B_over_G": round(out["scale"]["B"][k] / gg, 5)}
            d = max(abs(_tilt[k]["R_over_G"] - 1.0),
                    abs(_tilt[k]["B_over_G"] - 1.0))
            if d > _worst_scale:
                _worst_scale, _worst_tier = d, k
    out["scale_tilt"] = _tilt

    # The band comparison. A link whose band could not be fitted contributes
    # nothing rather than a zero, so a missing link does not read as agreement:
    # the chain is built only over links all three channels could fit, and the
    # tilt is reported per ADJACENT LINK rather than chained, because a chain
    # with holes in it is not comparable between the two bands.
    _band_tilt = {}
    for _bn in ("lo", "hi"):
        rows = {}
        for i in range(n - 1):
            v = {c: _band_rat[_bn][c][i] for c in _CHANNELS}
            if not all(np.isfinite(x) for x in v.values()):
                continue
            # per-link ratio of the channel slopes, as a percentage
            rows[f"{_exp_name(secs[i])}->{_exp_name(secs[i + 1])}"] = {
                "R_over_G": round(float(np.exp(v["R"] - v["G"])), 5),
                "B_over_G": round(float(np.exp(v["B"] - v["G"])), 5)}
        _band_tilt[_bn] = rows
    out["scale_tilt_by_band"] = _band_tilt

    def _worst_band(rows):
        w = 0.0
        for r in rows.values():
            w = max(w, abs(r["R_over_G"] - 1.0), abs(r["B_over_G"] - 1.0))
        return w

    # Compare only on the links BOTH bands could fit, or the comparison is
    # between different sets of links and says nothing.
    _both = set(_band_tilt["lo"]) & set(_band_tilt["hi"])
    _wlo = _worst_band({k: v for k, v in _band_tilt["lo"].items() if k in _both})
    _whi = _worst_band({k: v for k, v in _band_tilt["hi"].items() if k in _both})
    out["band_links_compared"] = sorted(_both)
    out["worst_tilt_faint_band_pct"] = round(100 * _wlo, 2)
    out["worst_tilt_bright_band_pct"] = round(100 * _whi, 2)

    # ---- 3. the azimuthal gain, per channel --------------------------------
    # k(phi) is the part a scalar cannot reach. Fitting it per channel asks
    # whether the diffuse light that motivates it is grey.
    try:
        if _lval:
            _order = sorted(secs, reverse=True)     # longest exposure first
            _W = [_lw[s] for s in _order]
            for c in _CHANNELS:
                # the SHARED pedestal, exactly as the shipped LDIC fit uses it,
                # so this measures the azimuthal gain under the treatment the
                # pipeline actually applies. The fit runs over 1.0-2.5 R, where
                # a few ADU is parts per thousand of the signal, so the choice
                # does not move it.
                _vals = [(_lval[s][c] - pedestal) / (s * cal[s])
                         for s in _order]
                _f = _fit_azimuthal_affine(_vals, _W, _order)
                out["ldic_k_spread_pct"][c] = {
                    ("%g" % k): round(float(100 * (np.percentile(v[0], 90) -
                                                   np.percentile(v[0], 10))), 1)
                    for k, v in _f.items()}
                del _vals, _f
            del _W
    except Exception as _e:
        out["ldic_k_spread_pct"] = {"error": str(_e)}
    del _lval, _lw

    # ---- verdict -----------------------------------------------------------
    # 1% is not arbitrary: the shipped luminance chain's own links are trusted
    # to a few tenths of a percent where the tiers overlap well, and a 1% colour
    # tilt on a tier is the level at which it becomes visible as a cast in the
    # merged corona rather than as noise in the fit.
    out["worst_scale_tilt_pct"] = round(100 * _worst_scale, 2)
    out["worst_scale_tilt_tier"] = _worst_tier
    if _ped_spread is not None:
        out["pedestal_spread_adu"] = round(float(_ped_spread), 3)
    # the largest azimuthal-gain difference between channels on any tier
    _kd = None
    _kk = out.get("ldic_k_spread_pct") or {}
    if all(isinstance(_kk.get(c), dict) for c in _CHANNELS):
        for t in _kk["G"]:
            v = [_kk[c].get(t) for c in _CHANNELS]
            if all(x is not None for x in v):
                _kd = max(_kd or 0.0, max(v) - min(v))
        if _kd is not None:
            out["ldic_k_spread_diff_pct"] = round(float(_kd), 2)
    stats["per_channel_photometry"] = out

    if _dump:
        try:
            _dp = os.path.join(wd, "per_channel_samples.npz")
            np.savez_compressed(_dp, **_dump)
            out["samples_file"] = os.path.basename(_dp)
            out["samples_mb"] = round(os.path.getsize(_dp) / 1e6, 1)
        except Exception as _e:
            progress.log(f"[warn] per-channel samples not written ({_e})", None)
    _dump = None

    # The largest per-link offset any channel needed, in raw ADU. This is the
    # term the shipped pipeline has no per-channel form of at all: one pedestal,
    # shared by every tier and every channel.
    _od = None
    for c in _CHANNELS:
        for v in out["link_offset"][c].values():
            if v is not None:
                _od = max(_od or 0.0, abs(float(v)))
    if _od is not None:
        out["worst_link_offset"] = round(float(_od), 4)

    _pt = (f", outer offset spread "
           f"{_ped_spread:.2f} ADU" if _ped_spread is not None else "")
    _ot = (f", max link offset {_od:.1f} ADU"
           if _od is not None else "")
    # The band comparison is the part that says WHAT the tilt is, so it goes in
    # the log rather than only in the bundle.
    _bt = ""
    if _both:
        _bt = (f", faint {100 * _wlo:.1f}% / bright {100 * _whi:.1f}% "
               f"over {len(_both)} link(s)")
        if _whi > max(2 * _wlo, _wlo + 0.005):
            _bt += " (non-linearity, upper bound)"
        elif _wlo > max(2 * _whi, _whi + 0.005):
            _bt += " (noise-dominated)"
        else:
            _bt += " (per-channel gain)"
    _kt = (f", azimuthal swing differs up to "
           f"{_kd:.0f} pts" if _kd is not None else "")
    if _worst_tier is not None and _worst_scale > 0.01:
        progress.log(
            f"[warn] per-channel photometry: {_exp_name(float(_worst_tier))} "
            f"slope differs {100 * _worst_scale:.1f}% between channels"
            f"{_pt}{_ot}{_kt}{_bt}; not corrected", None)
    elif _worst_tier is not None:
        progress.log(
            f"per-channel photometry: channels agree to "
            f"{100 * _worst_scale:.1f}%{_pt}{_ot}{_kt}{_bt}",
            None)
    return out


def _pick_feather(stacks_half, sat_half, secs, cal, pedestal, sat_level,
                  cym, cxm, Rseed, alpha, sigma_half, progress,
                  advise_only=False):
    """Choose the merge feather from THIS dataset, not from a global default.

    0.22.25 put the plain feather back because it hides the ring artifact.
    That was right for the reference test set, where the leak it trades for costs
    25% of the true brightness at 1.02 R, and wrong for another test set,
    where the same leak costs a factor of EIGHT and prints as a pink rim
    around the limb -- which is exactly what was reported on 0.22.26.

    The severity is a property of the bracket (how much weight a blown tier
    carries, how steep the limb gradient is), it is not knowable in advance,
    and it is cheap to measure: merge the half-resolution stacks both ways and
    compare the near-limb level. A few hundred milliseconds against a run of
    minutes.

    The rule: use the plain feather while its error stays small enough not to
    read as a rim, and fall back to the leak-free taper when it does not. The
    threshold is 25%, which is where the one dataset known to be acceptable
    sits -- so this ships the picture already approved on the reference data and
    refuses the 8x version on the other set.

    Returns (mode, ratio) with ratio = plain level / taper level at 1.02 R.
    """
    H, W = stacks_half[secs[0]].shape
    rmax = min(cym, cxm, H - cym, W - cxm) - 2.0
    rs = np.arange(1.00 * Rseed, min(1.30 * Rseed, rmax), 0.01 * Rseed)
    if rs.size < 6:
        return "plain", float("nan")
    th = np.linspace(0, 2 * np.pi, 360, endpoint=False)
    ys = np.clip((cym + rs[:, None] * np.sin(th)).astype(np.int32), 0, H - 1)
    xs = np.clip((cxm + rs[:, None] * np.cos(th)).astype(np.int32), 0, W - 1)
    acc = {"plain": None, "taper": None}
    wsum = {"plain": None, "taper": None}
    for s in secs:
        # `stacks_half` is a LUMA of the Bayer quad, after the flat -- not a
        # per-channel maximum in raw units. 0.22.28 compared it against
        # 0.87*sat_level anyway, so the knee almost never fired, both weights
        # came out nearly identical, and every dataset reported 95-96%
        # whatever its bracket actually did. The saturation mask is the thing
        # that is right at this resolution: `sat_half` is true where ANY
        # photosite in the quad hit the ceiling, measured before the flat.
        # So scale the knee by the luma at which THIS tier clips.
        lum_h = stacks_half[s].astype(np.float32)
        sat = sat_half[s]
        v = (~sat).astype(np.float32)
        _lsat = float(np.median(lum_h[sat])) if sat.any() else 0.0
        if _lsat <= 0:
            x = np.zeros_like(lum_h)          # nothing clips: no knee to apply
        else:
            x = lum_h / np.float32(_lsat)
        q = 0.5 * (1.0 + np.tanh((_MERGE_KNEE - x) / 0.06)).astype(np.float32)
        q[sat] = 0.0
        _lo = _MERGE_FLOOR
        q *= 0.5 * (1.0 + np.tanh((x - _lo) / (0.5 * _lo)))
        q = q.astype(np.float32)
        val = (lum_h - pedestal) / np.float32(s * cal[s])
        sa = np.float32(s ** alpha)
        ws = {"plain": sa * _feather_weight(q, v, sigma_half, "plain"),
              "taper": sa * _feather_weight(q, v, sigma_half, "taper")}
        for k, w in ws.items():
            if acc[k] is None:
                acc[k] = np.zeros_like(val); wsum[k] = np.zeros_like(val)
            acc[k] += w * val; wsum[k] += w
        del lum_h, sat, v, q, val, ws, x
    out = {}
    for k in acc:
        lum = acc[k] / np.maximum(wsum[k], 1e-9)
        out[k] = np.median(lum[ys, xs], axis=1)
    # Over a BAND, not one radius, and with a degeneracy guard. The leak can
    # only ever pull the merged level DOWN, so a ratio above 1 means the
    # comparison is meaningless -- which happens when every tier is clipped
    # across the band and the leak-free merge has no weight left to average.
    # A synthetic bracket blown 100% at the limb returned 8e17 before this.
    band = (rs >= 1.01 * Rseed) & (rs <= 1.15 * Rseed)
    with np.errstate(all="ignore"):
        rr = out["plain"][band] / np.where(out["taper"][band] > 0,
                                           out["taper"][band], np.nan)
    rr = rr[np.isfinite(rr)]
    # the MINIMUM over the band, not the median: a rim is visible where the
    # deficit is worst, and the deficit shrinks quickly with radius (on
    # one test set, 0.13 at 1.02 R but 0.49 by 1.06 R -- a median over the
    # band would blur the two datasets together).
    ratio = float(np.min(rr)) if rr.size >= 3 else float("nan")
    if not np.isfinite(ratio) or ratio > 1.2:
        progress.log("[warn] feather trial: no usable limb comparison, plain feather kept", None)
        return "plain", float("nan")
    # THRESHOLD, AND WHAT IT IS CALIBRATED ON. Two real numbers, measured by
    # rebuilding both merges from the exported tiers:
    #     reference set   0.747  -- judged good, no rim
    #     set B           0.126  -- a pink rim reported on 0.22.26
    # Anything in (0.13, 0.75) separates them; 0.60 means "accept up to a 40%
    # deficit". Two calibration points that far apart do not pin it down, and
    # a third dataset landing between them is what would.
    mode = "plain" if ratio >= 0.60 else "taper"
    if mode == "plain":
        progress.log(f"feather trial: plain feather {100 * ratio:.0f}% of leak-free "
                     f"level at 1.02 R, plain kept", None)
    else:
        progress.log(f"[warn] feather trial: plain feather only {100 * ratio:.0f}% of "
                     f"leak-free level at 1.02 R, leak-free weight used (ring visible)", None)
    return mode, ratio


def _feather_weight(w, valid, sigma, mode=None):
    """Smooth a merge weight so it neither leaks into, nor steps at, the edge of
    the region where the tier is clipped.

    THREE VERSIONS, TWO OF THEM WRONG, ALL THREE MEASURED. Two-tier merge
    rebuilt from one test set's raws (1/125 s and 1/8 s, identical weights,
    only this function changed). "max weight step" is the largest jump one
    tier's weight makes between neighbouring pixels; the profile columns are the
    merged radial profile against the unfeathered reference:

        version                 peak at   1.00R  1.02R  1.06R  1.20R   step
        no feather (reference)   1.025 R  1.000  1.000  1.000  1.000  0.978
        plain blur (<=0.22.15)   1.095 R  3.690  0.674  0.856  0.977  0.027
        blur then mask (0.22.16) 1.025 R  0.999  1.000  1.000  1.000  0.986
        this one                 1.025 R  1.054  1.000  1.000  1.000  0.046

    A PLAIN BLUR goes both ways, so it hands a tier weight in the band where
    that tier is CLIPPED, and a clipped tier under-reports by definition.
    Weight goes as exposure time, so a blown 2 s tier outvotes an unblown
    1/1000 s one two thousand to one: the merged inner corona was dragged down
    over a band just outside the limb, with a bright overshoot at the limb
    itself. That pair was the "pink rim" reported on two datasets.

    NORMALIZED CONVOLUTION AND A HARD MASK fixed the profile exactly and broke
    something else. Restoring the weight's magnitude at the boundary and then
    zeroing it just past that boundary leaves a step of nearly the full weight
    -- 0.986 against the plain blur's 0.027. Every tier's saturation contour
    then prints as its own arc in the merged image. It showed immediately on
    the reference test set: *"strange rims in the corona, in almost all layers.
    Something broke - it was perfect with my data before."*
    It showed on that set and not on the other because that bracket runs at
    exposure exponent 0.55 (the alpha trial fires there), so every tier carries
    comparable weight and every tier's boundary is visible; at alpha 1.0 the
    longest unclipped tier dominates and the others' steps do not show.

    THE FIX IS TO TAPER TO ZERO AT THE BOUNDARY FROM INSIDE. `den`, the blurred
    validity mask, is 1 deep inside the usable region and 0.5 on the boundary,
    so a smoothstep on (den-0.5)/0.5 reaches zero exactly where the tier starts
    clipping and 1 where it is safely unclipped. The weight is then continuous
    everywhere, still exactly zero on every clipped pixel, and the merged
    profile is unchanged from 1.02 R outward.

    The cost is real and worth naming: a tier that clips loses a band about one
    sigma wide INSIDE its own clipping contour. That is the conservative
    direction -- a tier within a feather of its ceiling is the one you least
    want to average in -- and a tier that never clips is untouched, because its
    `den` is 1 everywhere.
    """
    if sigma <= 0:
        return np.asarray(w, np.float32)
    # `mode` explicit beats the environment. _pick_feather has to be able to
    # ask for BOTH forms in one process, and reading the variable here made it
    # silently compare a thing with itself -- the trial returned exactly 1.000
    # on brackets that were 100% blown at the limb.
    _mode = (mode or os.environ.get("ECLIPSEFORGE_FEATHER",
                                    _FEATHER_DEFAULT)).lower()
    if _mode == "plain":                       # <= 0.22.15, leaks into the clip
        return _pgauss(np.asarray(w, np.float32),
                                       sigma).astype(np.float32)
    v = np.asarray(valid, np.float32)
    den = _pgauss(v, sigma)
    num = _pgauss(np.asarray(w, np.float32) * v, sigma)
    out = np.where(den > 1e-3, num / np.maximum(den, 1e-3), 0.0)
    if _mode == "masked":                      # 0.22.16, steps at the clip edge
        return (out * v).astype(np.float32)
    t = np.clip((den - 0.5) * 2.0, 0.0, 1.0)
    t = t * t
    # ... AND BY DISTANCE FROM THE CLIPPED PIXELS (0.24 lab). `den` reaches 0.5
    # only at the edge of a clipped region LARGER than the feather: around a
    # small clipped island -- a prominence, 8-15 px across in the 1/100 and
    # 1/60 s tiers of the reference test set -- `den` stays near 1, so the taper never
    # starts and the weight still jumps to zero at the island's edge. Measured
    # weight just outside a clipped island of radius 4/8/15/30/200 px: 0.93,
    # 0.74, 0.39, 0.10, 0.01. That step printed every prominence's outline
    # into the merge (the outlines and dark crescents that had been healed by hand in
    # an image editor). Rebuilt from that set's raws: the outlines are there with the
    # taper alone and gone with this; the limb profile is unchanged, because
    # at the limb the old taper is already the smaller of the two.
    # ECLIPSEFORGE_TAPER_NODIST=1 restores the taper alone.
    if (v < 0.5).any() and os.environ.get("ECLIPSEFORGE_TAPER_NODIST", "") in ("", "0"):
        d = ndimage.distance_transform_edt(v > 0.5)
        td = np.clip(d / float(sigma), 0.0, 1.0)
        t = np.minimum(t, td * td * (3.0 - 2.0 * td))
        del d, td
    return (out * t * v).astype(np.float32)


def _write_tier_tiff(folder, sec, cal_s, sat_level, hi, rgb_norm, n_frames,
                     linear, progress):
    """Write one aligned tier as a 16-bit TIFF for third-party stacking.

    The pipeline divides by (exposure x photometric factor) before this point,
    so that is multiplied back out: the file holds the tier at its own real
    signal level, matching its EXIF exposure time.

    Encoding: sRGB by default, because that is what image editors
    expect and an untagged linear file shown through an sRGB decode is what
    made these look overstretched with a clipped histogram. `linear=True`
    writes scene-linear instead, for astronomy processing software and for anyone doing their own
    HDR combine. Either way the matching ICC profile is embedded, so no host
    has to guess.
    """
    import tifffile
    from . import icc
    from .brand import OUTPUT_NAME
    out = os.path.join(folder, OUTPUT_NAME, "aligned_tiers")
    os.makedirs(out, exist_ok=True)
    nm = (f"1_{1 / sec:.0f}s" if sec < 0.4 else f"{sec:g}s").replace(".", "p")
    path = os.path.join(out, f"tier_{nm}_{'linear' if linear else 'srgb'}.tif")
    top = sat_level * (hi if linear else 1.0)
    a = np.clip(rgb_norm * np.float32(sec * cal_s / max(top, 1e-9)), 0.0, 1.0)
    if linear:
        prof, enc = icc.linear_profile(), "scene-linear"
    else:
        a = icc.encode_srgb(a)
        prof, enc = icc.srgb_profile(), "sRGB transfer function"
    hi = hi if linear else 1.0
    tifffile.imwrite(path, (a * 65535.0 + 0.5).astype(np.uint16),
                     photometric="rgb",
                     extratags=[(34675, 1, len(prof), prof, False)],
                     description=(f"EclipseForgeHDR aligned tier; exposure {sec}s; "
                                  f"{n_frames} frames; photometric factor "
                                  f"{cal_s:.4f}; {enc}; sRGB primaries; "
                                  f"1.0 = {hi:.4f} x sensor saturation"))
    with open(os.path.join(out, "README.txt"), "w") as fh:
        fh.write(_TIER_README.format(
            hi=hi,
            enc_note=("These are scene-LINEAR (gamma 1.0). Do not let a host\n"
                      "apply an sRGB decode to them -- that is what makes an\n"
                      "untagged linear file look harsh and clipped."
                      if linear else
                      "These carry the sRGB transfer function, so they open\n"
                      "looking correct with no adjustment.")))
    progress.log(f"  wrote {os.path.basename(path)}", None)


_WMODE_SEEN = {}


def _weight_exposure_mode(cal, progress):
    """WHICH EXPOSURE THE MERGE WEIGHT ASKS (TODO 21, 0.24).

    The weight is exposure^alpha. Normally the stated exposure (EXIF/FITS) is
    right and the photometric factors sit near 1 (the reference set and three
    others: 0.94-1.18). When a factor leaves 0.8-1.25 the header and the data
    disagree, and the weight should follow the light the tier actually got:
    s * cal[s]. Bench (the 41 FITS of a set with EXPTIME falsified by up to
    1.9x): pixel rms against the true-header run at 1.00-1.05 R 15.5 % -> 3.8 %,
    at 1.05-1.15 R 4.2 % -> 1.0 %, centre 1.4 px -> 0.1 px off. The LEVEL error
    (+23 % at 1.05-1.6 R) is the same either way -- it does not come from the
    weight. ECLIPSEFORGE_WEIGHT_EXPOSURE=stated|measured forces one."""
    key = (id(cal), tuple(sorted((float(k), float(v)) for k, v in cal.items())))
    if key in _WMODE_SEEN:
        return _WMODE_SEEN[key]
    env = os.environ.get("ECLIPSEFORGE_WEIGHT_EXPOSURE", "").strip().lower()
    vals = [float(v) for v in cal.values() if v and np.isfinite(float(v))]
    off = [v for v in vals if v < 0.8 or v > 1.25]
    if env in ("stated", "measured"):
        mode = env
        progress.log(f"merge weight: {mode} exposure times (ECLIPSEFORGE_WEIGHT_EXPOSURE)", None)
    elif off:
        mode = "measured"
        progress.log(f"[odd] merge weight: {len(off)} tier(s) at {min(vals):.2f}-{max(vals):.2f}x "
                     f"stated exposure, measured exposure used", None)
    else:
        mode = "stated"
    _WMODE_SEEN.clear(); _WMODE_SEEN[key] = mode
    return mode


def subtract_sky(wd, cy, cx, R, stats, progress, write=True):
    """THE SKY IS SUBTRACTED (TODO 22, 0.24).

    Sky light scales with exposure exactly like the corona, so it passes
    through the merge untouched and arrives as a CONSTANT (a gently tilted
    plane, at a low Sun) added to every pixel. Measured on a FITS test set:
    2.4x the corona in red and 6.8x in blue at 2.85 R, the colour of the
    outer field walking from the corona's (B/R 0.48) to the sky's (1.47): the
    radial colour swing. `_fit_pedestal` cannot take it: that is one constant
    for every TIER, a black-level model, and sky is not one.

    MODEL, per channel, on the merge beyond 1.5 R:
        v = a * r^-n  +  f * r^-2.5  +  p0 + p1*x + p2*y
    the corona's own fall-off -- the steep inner (K) corona, n from the
    luminance profile, and the slow outer (F) corona at r^-2.5 -- and the sky as
    a plane. Without the F term the slow outer corona is read as sky: on the
    reference merge the profile fits 15x worse (relative rms 0.056 against 0.0037)
    and the sky comes out 10 % too bright. Only the plane is subtracted. Fitting the two TOGETHER is
    the point: a sky fitted alone "beyond the corona" either eats the corona's
    outer profile (fitted beyond 2.55 R on the FITS set it drove it to zero) or has
    no region left to fit in.

    THE GUARDS: the sky must be MEASURED -- its level may change by at most
    10 % when any one of 12 azimuth sectors is left out of the fit -- and it has to dominate SOMEWHERE in the frame, or it is not
    identifiable. If the corona model still exceeds the fitted sky at 90 % of
    the largest radius in the frame, nothing is subtracted and the log says so.
    A negative fitted sky (an over-subtracted pedestal) is not subtracted either.
    OFF BY DEFAULT (0.24, after a run of 2026-10-06): on the reference
    set it took the blue sky out with the gradient, its plane left the
    curved part of the sky behind (far-field brightness varying ~25 % around
    the Sun at 5-7 R, against 1-2 % with the multiplicative quadratic
    division), and the reddened corona showed as a hue edge. The same
    conclusion as docs/SKY_SUBTRACTION.md (0.22.51-0.22.61) and the
    2026-09-11 status: the sky cannot be fitted reliably from the science
    frames alone. ECLIPSEFORGE_SKYSUB=1 turns it on for experiments.
    """
    if os.environ.get("ECLIPSEFORGE_SKYSUB") != "1":
        stats["sky_sub"] = {"applied": False, "why": "off by default (ECLIPSEFORGE_SKYSUB=1 turns it on)"}
        return None
    hp = os.path.join(wd, "hdr_rgb.npy")
    hdr = np.load(hp, mmap_mode="r")
    H, W, _ = hdr.shape
    d = max(2, int(round(R / 100.0)))
    S = np.array(hdr[::d, ::d], dtype=np.float64, copy=True)
    del hdr
    h, w, _ = S.shape
    yy = (np.arange(h, dtype=np.float64)[:, None] * d - cy) / R
    xx = (np.arange(w, dtype=np.float64)[None, :] * d - cx) / R
    r = np.hypot(yy, xx) * np.ones((h, w))
    X = xx * np.ones((h, w)); Y = yy * np.ones((h, w))
    rmax = float(r.max())
    lum = 0.2126 * S[..., 0] + 0.7152 * S[..., 1] + 0.0722 * S[..., 2]
    zone = (r > 1.5) & np.isfinite(lum)
    if zone.sum() < 5000 or rmax < 2.2:
        progress.log(f"[warn] sky subtraction skipped: frame reaches only {rmax:.1f} R", None)
        stats["sky_sub"] = {"applied": False, "why": "frame too tight", "rmax_R": rmax}
        return None
    from scipy.optimize import lsq_linear
    # n from the luminance profile: power law plus a constant, best of a grid.
    # BOTH CORONA TERMS NON-NEGATIVE (0.24, the bench): unbounded, on a
    # frame reaching 2.5 R, the F term went negative to buy a brighter sky and
    # the blue corona came out NEGATIVE at 3 R (B/R -0.10).
    edges = np.arange(1.5, rmax, 0.05)
    idx = np.digitize(r[zone], edges)
    lz = lum[zone]
    prof = np.array([np.median(lz[idx == k]) if (idx == k).sum() > 30 else np.nan
                     for k in range(1, len(edges))])
    rc = 0.5 * (edges[1:] + edges[:-1])
    ok = np.isfinite(prof) & (prof > 0)
    rc, prof = rc[ok], prof[ok]
    NF = 2.5
    best = None
    for n in np.arange(3.0, 10.01, 0.25):
        A = np.stack([rc ** -n, rc ** -NF, np.ones_like(rc)], 1) / prof[:, None]
        c = lsq_linear(A, np.ones_like(prof), bounds=([0, 0, -np.inf], [np.inf] * 3)).x
        e = float(np.sum((A @ c - 1.0) ** 2))
        if best is None or e < best[0]:
            best = (e, n, c)
    _, n, cl = best
    # PER CHANNEL: ONE CORONA COLOUR, k_c * C(r), plus the sky plane. The K and
    # F corona are both scattered sunlight; fitted with free shapes per channel
    # the corona and the sky trade against each other. Measured where it is
    # well determined (two test sets): the two terms' own colours agree
    # (B/R 0.257 and 0.250; 0.243 and 0.285). Robust: three passes, 3 sigma.
    sub = zone.copy()
    rr, xs, ys = r[sub], X[sub], Y[sub]
    Cr = cl[0] * rr ** -n + cl[1] * rr ** -NF
    A4 = np.stack([Cr, np.ones_like(rr), xs, ys], 1)
    lo4 = [0, -np.inf, -np.inf, -np.inf]; hi4 = [np.inf] * 4
    coef = []; keeps = []
    for ch in range(3):
        v = S[..., ch][sub]
        keep = np.isfinite(v)
        for _ in range(3):
            c = lsq_linear(A4[keep], v[keep], bounds=(lo4, hi4)).x
            res = v - A4 @ c
            s = 1.4826 * np.median(np.abs(res[keep]))
            keep = np.isfinite(v) & (np.abs(res) < 3 * max(s, 1e-12))
        coef.append([c[0] * cl[0], c[0] * cl[1], c[1], c[2], c[3]]); keeps.append(keep)
    coef = np.array(coef)                       # (3, 5): a, f, p0, p1, p2
    A = np.stack([rr ** -n, rr ** -NF, np.ones_like(rr), xs, ys], 1)
    # IS THE SKY MEASURED? Jackknife over 12 azimuth sectors: the streamers,
    # not the noise, decide how well corona and sky separate. Bench (0.24):
    # 0.5 % and 0.7 % on two test sets' frames (12 R and 8 R), 52 % to
    # 350 % on frames reaching 2.5 R or filled by the corona.
    ang = np.arctan2(ys, xs)
    sec = ((ang + np.pi) / (2 * np.pi) * 12).astype(int) % 12
    wl = np.array([0.2126, 0.7152, 0.0722])
    vl = S[sub] @ wl; kl = keeps[1]
    bjk = []
    for k in range(12):
        m = kl & (sec != k)
        if m.sum() > 100:
            bjk.append(lsq_linear(A4[m], vl[m], bounds=(lo4, hi4)).x[1])
    bjk = np.array(bjk)
    sky_err = (float(np.sqrt((len(bjk) - 1) / len(bjk) * np.sum((bjk - bjk.mean()) ** 2)))
               if len(bjk) > 3 else float("inf"))
    cl_ = wl @ coef
    corona = lambda rr_, c=None: ((coef[:, 0] * rr_ ** -n + coef[:, 1] * rr_ ** -NF)
                                  if c is None else (cl_[0] * rr_ ** -n + cl_[1] * rr_ ** -NF))
    b_l = float(cl_[2])
    info = {"n": float(n), "nF": NF, "decim": d, "rmax_R": rmax,
            "sky": [float(x) for x in coef[:, 2]],
            "tilt_per_R": [[float(coef[c, 3]), float(coef[c, 4])] for c in range(3)],
            "corona_a": [float(x) for x in coef[:, 0]], "corona_f": [float(x) for x in coef[:, 1]],
            "sky_rel_err": float(sky_err / max(abs(float(wl @ coef[:, 2])), 1e-12))}
    if info["sky_rel_err"] > 0.10:
        progress.log(f"[warn] sky subtraction: sky not measurable (level shifts "
                     f"{100*info['sky_rel_err']:.0f}% on leave-one-out), nothing subtracted", None)
        stats["sky_sub"] = dict(info, applied=False, why="sky not measurable")
        return info
    if b_l <= 0 or corona(2.0, "l") <= 0 or (coef[:, 2] <= 0).any():
        progress.log(f"[warn] sky subtraction skipped: fitted sky R {coef[0,2]:.4g} "
                     f"G {coef[1,2]:.4g} B {coef[2,2]:.4g} not all positive", None)
        stats["sky_sub"] = dict(info, applied=False, why="sky not positive")
        return info
    _rg = np.linspace(1.5, max(rmax, 1.6), 400)
    _cg = np.array([corona(x, "l") for x in _rg])
    r_cross = float(_rg[np.argmax(_cg < b_l)]) if (_cg < b_l).any() else float("inf")
    info["r_cross_R"] = float(r_cross)
    if r_cross > 0.9 * rmax:
        progress.log(f"[warn] sky subtraction: corona outshines sky to frame edge "
                     f"({r_cross:.1f} R, frame {rmax:.1f} R), nothing subtracted", None)
        stats["sky_sub"] = dict(info, applied=False, why="corona fills the frame")
        return info
    # what it changes: the sky against the corona at 2 and 3 R, per channel
    for rr_ in (2.0, 3.0):
        _co = corona(rr_)
        info[f"sky_over_corona_{rr_:g}R"] = [float(coef[c, 2] / max(_co[c], 1e-30)) for c in range(3)]
    br_before = []; br_after = []
    for rr_ in (1.5, 2.0, 2.5, 3.0):
        cor = corona(rr_)
        br_after.append(float(cor[2] / cor[0]))
        br_before.append(float((cor[2] + coef[2, 2]) / (cor[0] + coef[0, 2])))
    info["BR_1.5_2_2.5_3R_before"] = br_before
    info["BR_1.5_2_2.5_3R_after"] = br_after
    # A NEUTRAL FLOOR STAYS (measured on a FITS test set): subtracted to zero, the far
    # field where the corona is below the noise becomes 0 and clipped, and every
    # layer that works in log brightness (NAFE, FNRGF) draws a ring where that
    # zero begins -- 0.45 in NAFE at 2.87 R. The floor has the corona's colour
    # (see floor_rgb below, so the sky's colour cast still goes) and three times the far
    # field's own noise, at least 3 % of the sky.
    far = sub & (r > max(r_cross, 2.0))
    if far.sum() < 500:
        far = sub & (r > np.percentile(r[sub], 80))
    _res_l = (wl @ np.stack([S[..., c][far] - (A[far[sub]] @ coef[c]) for c in range(3)], 0))
    _sig = 1.4826 * float(np.median(np.abs(_res_l - np.median(_res_l))))
    floor = max(3.0 * _sig, 0.03 * b_l)
    info["neutral_floor"] = float(floor)
    # IN THE CORONA'S COLOUR, NOT GREY (0.24, reference test stack): the
    # corona of a low Sun is strongly reddened (R:G:B 1.59 : 0.88 : 0.44 of
    # luminance there), and a grey floor beside it is a hue edge wherever the
    # corona fades into it -- a brown ring in the picture. Same luminance, so
    # every luminance layer is unchanged; only the colour is continuous now.
    _kc = coef[:, 0] / max(float(wl @ coef[:, 0]), 1e-30)
    floor_rgb = (floor * _kc) if np.isfinite(_kc).all() and _kc.min() > 0 else np.full(3, floor)
    info["floor_rgb"] = [float(x) for x in floor_rgb]
    info["far_noise_lum"] = float(_sig)
    info["applied"] = True
    stats["sky_sub"] = info
    progress.log(f"[ok] sky subtracted: R {coef[0,2]:.4g} G {coef[1,2]:.4g} B {coef[2,2]:.4g} "
                 f"(+tilt), corona = sky at {r_cross:.1f} R, B/R 2 R {br_before[1]:.2f} -> "
                 f"{br_after[1]:.2f}, 3 R {br_before[3]:.2f} -> {br_after[3]:.2f}, floor {floor:.4g}", None)
    if not write:
        return info
    out = np.load(hp)
    yf_all = (np.arange(H, dtype=np.float64) - cy) / R
    xf = ((np.arange(W, dtype=np.float64) - cx) / R)[None, :]
    for y0 in range(0, H, 512):
        y1 = min(y0 + 512, H)
        yf = yf_all[y0:y1, None]
        for ch in range(3):
            plane = coef[ch, 2] + coef[ch, 3] * xf + coef[ch, 4] * yf - floor_rgb[ch]
            out[y0:y1, :, ch] -= plane.astype(np.float32)
    np.clip(out, 0.0, None, out=out)
    np.save(hp, out)
    lum2 = (0.2126 * out[:, :, 0] + 0.7152 * out[:, :, 1] + 0.0722 * out[:, :, 2]).astype(np.float32)
    np.save(os.path.join(wd, "hdr_lum.npy"), lum2)
    return info


def remove_sky_gradient(wd, cy, cx, R, extent_R, stats, progress):
    """Divide out the smooth brightness AND colour gradient across the frame.

    At low solar altitude the sky is neither uniform nor uniformly coloured. On
    the reference set (sun below 7 deg) it varies by 1.20x corner to corner in
    red and 1.34x in blue -- blue steepest, which is what Rayleigh scattering
    with airmass does, and the best evidence that what is being fitted is real
    atmosphere rather than an artefact.

    WHAT IT IS NOT: lens vignetting. That is radial about the FRAME centre, and
    such a model explains 0.0% of the tilt and 2.5% of the curvature here,
    against 54% and 52% for a plane and a quadratic. Flats would not remove it;
    it has to be fitted per run.

    THE ORDER: a plane leaves a curved remainder that reads as darkening on the
    OTHER side and around the corners. Measured on what a plane leaves behind:
    another plane explains 0.8%, a radial model 2.5%, a full quadratic 51.8%.

    PER CHANNEL, not on luminance. One shared correction flattens brightness and
    leaves the colour gradient untouched. Fitting each channel separately takes
    the colour with it -- measured on the reference set, the spread of sky colour
    between frame quadrants:

                  before   after
        R         0.0551   0.0106
        G         0.0123   0.0024
        B         0.0429   0.0072

    WHERE IT IS FITTED matters more than the model. Fitted close in, it absorbs
    the corona's OWN east-west asymmetry, which is real solar structure: the
    fitted amplitude runs 1.22 in the 1.6-2.4 R shell, 0.55 at 2.4-3.2 R, 0.34
    at 3.2-4 R and 0.22 beyond 4 R, converging only once the corona has faded.
    The direction is stable at -13 to -18 deg throughout, which is what says it
    is one real gradient. So the fit is restricted to beyond the MEASURED corona
    extent. After removal the sky shell keeps 15% of its gradient while the
    corona shells keep 93% and 71% of theirs.

    ECLIPSEFORGE_NO_SKYGRAD=1 skips the whole step. It exists because this is a
    PER-CHANNEL division extrapolated over the entire frame from an annulus
    beyond the corona, so any error in it lands as a colour cast on the inner
    corona, where nothing constrains the fit. On one long-focal-length test set the
    fitted spans are R 1.141x G 1.104x B 1.054x -- RED steepest, the opposite of
    the Rayleigh ordering the paragraph above offers as the evidence that what
    is being fitted is atmosphere. The switch turns the question into one run.
    Diagnostic only: it changes nothing in the merge.
    """
    if os.environ.get("ECLIPSEFORGE_NO_SKYGRAD") == "1":
        stats["sky_gradient"] = {"applied": False,
                                 "skipped_by_env": True}
        progress.log("[warn] sky gradient skipped (ECLIPSEFORGE_NO_SKYGRAD=1)",
                     None)
        return
    hp = os.path.join(wd, "hdr_rgb.npy")
    if not os.path.exists(hp):
        return
    hdr = load_big(hp)
    H, W, _ = hdr.shape
    d = 6
    # copy=True IS THE WHOLE POINT (0.22.76). hdr_rgb.npy is float32 and
    # np.asarray(view, np.float32) is then a no-copy VIEW of the memmap:
    # np.shares_memory(S, hdr) is True and S.base is still the memmap after the
    # `del` below, so the mapping stayed open through the np.save at the end of
    # this function and Windows refused the write -- the failure this comment
    # already described, with a fix that never took effect.
    S = np.array(hdr[::d, ::d], dtype=np.float32, copy=True)
    # RELEASE THE MAP BEFORE THE WRITE (Windows).
    #
    # `S` is a copy, so `hdr` has no reader left -- but on Windows an open
    # memory mapping LOCKS the file, and the np.save at the end of this function
    # then fails with [Errno 22] Invalid argument on the very path it is trying
    # to write. POSIX allows overwriting a mapped file, which is why this never
    # showed up on macOS. Reported from a Windows run as
    #
    #     sky gradient removal skipped ([Errno 22] Invalid argument:
    #     'C:\\Users\\...\\.eclipseforgehdr\\hdr_rgb.npy')
    #
    # An earlier report of the same error was blamed on OneDrive refusing to
    # memory-map, because the path had OneDrive in it. It was a local folder
    # that merely happened to be named that way, and `load_big`'s fallback --
    # written for that theory -- was already shipping when this one arrived. So
    # the failure was never in OPENING the map. It is in closing it.
    del hdr
    h, w, _ = S.shape
    yy = np.arange(h, dtype=np.float32)[:, None] - cy / d
    xx = np.arange(w, dtype=np.float32)[None, :] - cx / d
    r = np.hypot(yy, xx)
    Rd = max(R / d, 1e-6)
    rb = np.clip((r / Rd * 8).astype(np.int32), 0, 400)
    # beyond the corona, with a floor so a short bracket cannot fit on the corona
    r_fit = max(float(extent_R or 0.0), 4.0)
    m = (r > r_fit * Rd)
    if m.sum() < 20000:
        progress.log(f"[warn] sky gradient skipped: too little sky beyond {r_fit:.1f} R "
                     f"({int(m.sum())} px)", None)
        return
    # six terms need plenty of sky to be stable; fall back to a plane if not
    quad = int(m.sum()) >= 100000

    def _design(X, Y):
        cols = [np.ones_like(X), X, Y]
        if quad:
            cols += [X * X, Y * Y, X * Y]
        return np.stack(cols, 1)

    Xg = np.ones((h, 1), np.float32) * (xx / w)
    Yg = (yy * np.ones((1, w), np.float32)) / h
    A = _design(Xg[m], Yg[m])
    coeffs, spans = [], []
    for ch in range(3):
        c_ = S[:, :, ch]
        pos = c_[c_ > 0]
        if pos.size < 1000:
            return
        # TRUE log, not log1p: the correction is multiplicative on the linear
        # image, so the fit has to live where a multiplicative change is an
        # additive one. log1p(S/median) compresses exactly where the sky sits,
        # and a fit made there came out at half strength.
        Ls = np.log(np.maximum(c_, max(float(np.percentile(pos, 0.5)), 1e-12)))
        prof = np.array([np.median(Ls[rb == k]) if (rb == k).sum() > 20 else np.nan
                         for k in range(int(rb.max()) + 1)])
        ok = np.flatnonzero(np.isfinite(prof))
        if ok.size < 4:
            return
        prof = np.interp(np.arange(prof.size), ok, prof[ok])
        res = Ls - prof[rb]
        cc, *_ = np.linalg.lstsq(A, res[m], rcond=None)
        mf = A @ cc
        coeffs.append(cc)
        spans.append(float(mf.max() - mf.min()))
    amp = float(max(spans))
    ang = float(np.degrees(np.arctan2(coeffs[1][2], coeffs[1][1])))
    # significance, by bootstrap on the green channel
    Lg = np.log(np.maximum(S[:, :, 1],
                           max(float(np.percentile(S[:, :, 1][S[:, :, 1] > 0], 0.5)), 1e-12)))
    pg = np.array([np.median(Lg[rb == k]) if (rb == k).sum() > 20 else np.nan
                   for k in range(int(rb.max()) + 1)])
    okg = np.flatnonzero(np.isfinite(pg))
    pg = np.interp(np.arange(pg.size), okg, pg[okg])
    resg = (Lg - pg[rb])[m]
    rs = np.random.default_rng(0)
    aa = []
    for _ in range(24):
        i = rs.integers(0, A.shape[0], A.shape[0] // 4)
        c2, *_ = np.linalg.lstsq(A[i], resg[i], rcond=None)
        mm = A @ c2
        aa.append(float(mm.max() - mm.min()))
    sig = amp / max(float(np.std(aa)), 1e-9)
    stats["sky_gradient"] = {"amp_log": amp, "ratio": float(np.exp(amp)),
                             "angle_deg": ang, "sigma": sig,
                             "fitted_beyond_R": r_fit,
                             "order": 2 if quad else 1,
                             "per_channel": [float(np.exp(x)) for x in spans]}
    # a sky model has no business spanning more than a factor of two
    if amp > 0.7:
        progress.log(f"[warn] sky gradient not applied: model spans {np.exp(amp):.2f}x, "
                     f"implausible", None)
        stats["sky_gradient"]["applied"] = False
        return
    # ... NOR ANYWHERE ELSE IN THE FRAME (2026-12-05). The model is fitted
    # on the sky beyond the corona and applied to every pixel. With the Sun far
    # off-centre that sky lies on one side only, and a quadratic fitted there
    # runs away on the other: on a test set (Sun at 72 % of the width, fitted
    # beyond 5.9 R) it spanned 1.33x / 1.39x / 1.26x where it was fitted and
    # took green/red from 5.2 at the left edge to 0.3 at the right. The span
    # over the whole frame is held to the same factor of two.
    try:
        _Aall = _design(np.broadcast_to(Xg, (h, w)).ravel()[::7], np.broadcast_to(Yg, (h, w)).ravel()[::7])
        _amp_all = max(float(np.ptp(_Aall @ cc_)) for cc_ in coeffs)
    except Exception:
        _amp_all = amp
    stats["sky_gradient"]["ratio_whole_frame"] = float(np.exp(_amp_all))
    if _amp_all > 0.7:
        progress.log(f"[warn] sky gradient not applied: fitted on the sky beyond {r_fit:.1f} R it spans "
                     f"{np.exp(amp):.2f}x there but {np.exp(_amp_all):.1f}x across the whole frame "
                     f"(the Sun is far off-centre, the fit runs away on the other side)", None)
        stats["sky_gradient"]["applied"] = False
        return
    if amp < 0.02 or sig < 8.0:
        progress.log(f"sky gradient: {np.exp(amp):.3f}x ({sig:.0f} sigma), below "
                     f"threshold, left alone", None)
        stats["sky_gradient"]["applied"] = False
        return
    # Evaluated in row blocks: six full-resolution term arrays per channel would
    # be several gigabytes on a 45 MP frame.
    yf_all = (np.arange(H, dtype=np.float32) - cy) / float(H)
    xf = ((np.arange(W, dtype=np.float32) - cx) / float(W))[None, :]
    out = np.load(hp)
    for y0 in range(0, H, 512):
        y1 = min(y0 + 512, H)
        yf = yf_all[y0:y1, None]
        for ch in range(3):
            cc = coeffs[ch]
            e = cc[1] * xf + cc[2] * yf
            if quad:
                e = e + cc[3] * (xf * xf) + cc[4] * (yf * yf) + cc[5] * (yf * xf)
            out[y0:y1, :, ch] *= np.exp(-e).astype(np.float32)
    np.save(hp, out)
    lum2 = (0.2126 * out[:, :, 0] + 0.7152 * out[:, :, 1]
            + 0.0722 * out[:, :, 2]).astype(np.float32)
    np.save(os.path.join(wd, "hdr_lum.npy"), lum2)
    stats["sky_gradient"]["applied"] = True
    progress.log(f"[ok] sky gradient removed: R {np.exp(spans[0]):.3f}x "
                 f"G {np.exp(spans[1]):.3f}x B {np.exp(spans[2]):.3f}x "
                 f"({'quadratic' if quad else 'plane'}, fitted beyond {r_fit:.1f} R)", None)


def neutralise_corona_colour(wd, cy, cx, R, stats, progress):
    """White-balance a stack that arrived without a camera white balance.

    WHY IT IS NEEDED. `RawFile` gets `daylight_whitebalance` and a colour matrix
    from LibRaw. `FitsFrame` and `TiffFrame` have neither -- no FITS convention
    carries them -- so both fall back to wb (1,1,1) and cam2rgb = identity, and
    the merge comes out in RAW SENSOR RGB. A silicon sensor under a CFA is far
    more sensitive in green than in red, so raw-sensor white is not white: on a
    25-tier FITS bracket the corona measured R/((G+B)/2) = 0.56 where a
    colour-managed stack of the same corona reads 1.11, and the picture had a
    blue-cyan rim around the Moon on a brown sky. It also puts the prominence
    gate's reference colour in the wrong place, which is why that run flagged
    nothing.

    WHY THE CORONA IS A LEGITIMATE WHITE REFERENCE, and this is not a taste
    call: the K-corona is photospheric light Thomson-scattered off free
    electrons. Thomson scattering is wavelength-independent, so the inner
    corona has the SUN's spectrum -- it is the one thing in the frame that is
    white by physics rather than by convention. The dusty F-corona is redder and
    takes over further out, so the reference is taken close in, at 1.05-1.6 R,
    and the outward reddening the file actually contains is left alone.

    ONLY when there was no camera white balance to use. A raw bracket keeps the
    body's own numbers; this never runs for it.
    """
    hp = os.path.join(wd, "hdr_rgb.npy")
    if not os.path.exists(hp):
        return
    a = load_big(hp)
    H, W, _ = a.shape
    # Decimate against the DISC, not by a fixed factor. A fixed d=4 leaves a
    # 40 px moon with ~460 px in the reference annulus and the measurement is
    # abandoned; scaling with R keeps roughly 13k-20k px whether the disc is
    # 100 px across or 1000, which is the range these brackets actually span
    # (a 200 mm frame gives R=108 px, a 1000 mm one R=524).
    d = int(np.clip(round(R / 50.0), 1, 8))
    # copy=True, for the reason spelled out in remove_sky_gradient: on a float32
    # file np.asarray is a view and `del a` does not close the mapping. This one
    # happened to survive because `del S` precedes its np.load, which is luck
    # rather than design and would break on any reordering.
    S = np.array(a[::d, ::d], dtype=np.float32, copy=True)
    del a                                  # see remove_sky_gradient: Windows
    h, w, _ = S.shape
    yy = np.arange(h, dtype=np.float32)[:, None] - cy / d
    xx = np.arange(w, dtype=np.float32)[None, :] - cx / d
    r = np.hypot(yy, xx) / max(R / d, 1e-6)
    m = (r > 1.05) & (r < 1.60)
    if m.sum() < 2000:
        progress.log("[warn] corona white balance: too few px in 1.05-1.6 R, "
                     "raw sensor colour kept", None)
        return
    med = np.median(S[m].reshape(-1, 3), axis=0).astype(np.float64)
    del S
    if not np.isfinite(med).all() or med.min() <= 0:
        progress.log("[warn] corona white balance: no usable signal in 1.05-1.6 R, "
                     "raw sensor colour kept", None)
        return
    lum = 0.2126 * med[0] + 0.7152 * med[1] + 0.0722 * med[2]
    g = (lum / med).astype(np.float32)     # unit-luminance, so brightness holds
    # A sensor's raw R:G:B never needs more than a few times' correction. More
    # than that is a broken channel or a mono frame read as colour, and dividing
    # by it would invent colour rather than correct it.
    if float(g.max() / max(g.min(), 1e-6)) > 8.0:
        progress.log(f"[warn] corona white balance not applied: implausible gains "
                     f"{g[0]:.2f}/{g[1]:.2f}/{g[2]:.2f}", None)
        stats["corona_wb"] = {"gains": [float(x) for x in g], "applied": False}
        return
    out = np.load(hp)
    out *= g[None, None, :]
    np.save(hp, out)
    np.save(os.path.join(wd, "hdr_lum.npy"),
            (0.2126 * out[:, :, 0] + 0.7152 * out[:, :, 1]
             + 0.0722 * out[:, :, 2]).astype(np.float32))
    rgb_before = float(med[0] / max(0.5 * (med[1] + med[2]), 1e-9))
    stats["corona_wb"] = {"gains": [float(x) for x in g], "applied": True,
                          "r_over_gb_before": rgb_before}
    progress.log(f"[ok] corona white balance from 1.05-1.6 R: R/GB was "
                 f"{rgb_before:.2f}, gains R {g[0]:.3f} G {g[1]:.3f} B {g[2]:.3f}", None)


def shift_bayer_even(a, dy, dx):
    """Shift a Bayer mosaic by an EVEN number of pixels without wrapping.

    Even shifts keep every photosite on its own colour, so the mosaic stays
    decodable. np.roll would do that too, but it wraps: a 300 px shift folds a
    300 px strip of the opposite edge into the frame, which then merges as if it
    were real sky. Edge-replication is wrong too, but it is wrong quietly at the
    border instead of loudly in the middle.
    """
    dy = int(round(dy / 2.0)) * 2
    dx = int(round(dx / 2.0)) * 2
    if dy == 0 and dx == 0:
        return a
    out = np.empty_like(a)
    ys_src = slice(max(0, -dy), a.shape[0] - max(0, dy))
    ys_dst = slice(max(0, dy), a.shape[0] - max(0, -dy))
    xs_src = slice(max(0, -dx), a.shape[1] - max(0, dx))
    xs_dst = slice(max(0, dx), a.shape[1] - max(0, -dx))
    out[...] = a[a.shape[0] // 2, a.shape[1] // 2]
    out[ys_dst, xs_dst] = a[ys_src, xs_src]
    # replicate the nearest valid row/column into the vacated border
    if dy > 0:
        out[:dy] = out[dy:dy + 1]
    elif dy < 0:
        out[dy:] = out[dy - 1:dy]
    if dx > 0:
        out[:, :dx] = out[:, dx:dx + 1]
    elif dx < 0:
        out[:, dx:] = out[:, dx - 1:dx]
    return out


def shift_bayer_subpixel(a, dy, dx, keep=None):
    """Shift a Bayer mosaic by a FRACTIONAL number of pixels (0.25.1).

    shift_bayer_even() rounds every shift to 2 px so the colour pattern stays
    put. That threw away up to 1 px per axis of each frame's measured
    position, and the intra-tier stack paid for it in resolution: with four
    frames, structure 4 px across kept about 73 % of its contrast and 3 px
    about 56 % (2026-10-10, against a full-resolution reference render of the
    same frames).

    The even part is still moved by slicing. What is left (at most 1 px, i.e.
    half a photosite of one colour) moves each of the four CFA planes by the
    same amount with a cubic spline, so every photosite stays on its own
    colour and the mosaic stays decodable. `keep` marks photosites that are
    saturated or next to it: there the even shift is kept, so a clipped value
    is never interpolated into something that looks unclipped.

    Returns (shifted mosaic, residual (ry, rx) in full-res px)."""
    ey = int(round(dy / 2.0)) * 2
    ex = int(round(dx / 2.0)) * 2
    out = shift_bayer_even(a, ey, ex)
    ry, rx = float(dy - ey), float(dx - ex)
    if abs(ry) < 0.02 and abs(rx) < 0.02:
        return out, (ry, rx)
    sub = np.empty_like(out)
    for oy in (0, 1):
        for ox in (0, 1):
            sub[oy::2, ox::2] = ndimage.shift(out[oy::2, ox::2], (ry / 2.0, rx / 2.0),
                                              order=3, mode="nearest")
    if keep is not None and keep.any():
        sub[keep] = out[keep]
    return sub, (ry, rx)


def _sat_keep(sat_half, shape, dy, dx):
    """Full-res mask of photosites at or next to saturation, moved the even
    part of (dy, dx) like the mosaic (see shift_bayer_subpixel)."""
    if sat_half is None or not sat_half.any():
        return None
    f = np.repeat(np.repeat(sat_half, 2, 0), 2, 1)
    k = np.zeros(shape, bool)
    h, w = min(shape[0], f.shape[0]), min(shape[1], f.shape[1])
    k[:h, :w] = f[:h, :w]
    k = shift_bayer_even(k, int(round(dy / 2.0)) * 2, int(round(dx / 2.0)) * 2)
    return ndimage.binary_dilation(k, iterations=4)


def measure_black_from_tiers(tiers, secs, min_ratio=1.4):
    """Per-channel black level (R, G, B) of frames whose file reports none,
    measured from the frames themselves, or (None, info).

    Two frames of different exposure see the same scene: y - b = k (x - b),
    so a straight-line fit y = k x + c gives the black level b = c / (1 - k).
    The slope k is free, so nothing here depends on the exposure times or on
    the photometric ladder (which is exactly what the shared-pedestal fit
    trades the black level off against). Fitted on bin medians, as the
    measured-brightness grouping does, so noise in x does not bias k. Sky light
    scales with the exposure like the corona and does not enter b.

    2026-10-13, a FITS test set from a stacking program: the shared pedestal and the per-channel
    floor fit settled ~30 ADU low in every channel; 21 of 22 photometric links
    then leaned the same way (0.973, compounding to 0.55). Measured this way on
    five frame pairs from 1/82 s to 1/3 s the floors are R 96-108, G 103-122,
    B 213-229 ADU -- the 102.7 / 116.2 / 222.8 recorded for this set before."""
    from scipy.ndimage import uniform_filter, minimum_filter
    order = sorted(s for s in secs if tiers.get(s))
    n = len(order)
    if n < 2:
        return None, {"why": "fewer than two tiers"}
    pairs = []
    # the short-to-middle part of the bracket: there the inner corona is
    # unclipped and spans a wide range of levels in both frames. Pairs among
    # the long tiers see only the faint outer field beside a clipped core
    # (on that set they gave 127-284 ADU against 100-123 from the short end)
    for q in (0.1, 0.25, 0.4, 0.55):
        i = int(round(q * (n - 1)))
        for j in range(i + 1, n):
            if order[i] > 0 and order[j] / order[i] >= min_ratio:
                if (order[i], order[j]) not in pairs:
                    pairs.append((order[i], order[j]))
                break
    if not pairs:
        return None, {"why": "no two tiers %.1fx apart" % min_ratio}
    cache = {}

    def planes(s):
        if s not in cache:
            rf = open_frame(sorted(tiers[s])[0])
            b = np.asarray(rf.bayer, np.float32)
            sat = float(getattr(rf, "white_level", None) or rf.sat_level)
            pl = (b[0::2, 0::2], 0.5 * (b[0::2, 1::2] + b[1::2, 0::2]), b[1::2, 1::2])
            # usable: inside the data (a registering writer's border is 0), and
            # well below the ceiling
            ok = minimum_filter((b[0::2, 0::2] > 0) & (b[1::2, 1::2] > 0), 7)
            cache[s] = (pl, sat, ok)
        return cache[s]

    est = [[], [], []]
    for a_, b_ in pairs:
        (pa, sa, oka), (pb, sb, okb) = planes(a_), planes(b_)
        for c in range(3):
            x = uniform_filter(pa[c], 5)[::3, ::3]
            y = uniform_filter(pb[c], 5)[::3, ::3]
            m = (oka & okb)[::3, ::3] & (x < 0.6 * sa) & (y < 0.6 * sb)
            if m.sum() < 5000:
                continue
            xs, ys = x[m].astype(np.float64), y[m].astype(np.float64)
            q = np.quantile(xs + ys, np.linspace(0.02, 0.98, 61))
            bi = np.digitize(xs + ys, q)
            X, Y = [], []
            for k in range(1, len(q)):
                sel = bi == k
                if sel.sum() > 50:
                    X.append(np.median(xs[sel]))
                    Y.append(np.median(ys[sel]))
            if len(X) < 10:
                continue
            k_, c_ = np.polyfit(np.asarray(X), np.asarray(Y), 1)
            if k_ >= 1.25:
                est[c].append(float(c_ / (1.0 - k_)))
    cache.clear()
    info = {"pairs": [(float(a_), float(b_)) for a_, b_ in pairs],
            "per_pair": [[round(v, 1) for v in e] for e in est]}
    if min(len(e) for e in est) < 2:
        info["why"] = "too few usable tier pairs"
        return None, info
    med = [float(np.median(e)) for e in est]
    spr = [float(max(e) - min(e)) for e in est]
    info["spread"] = [round(v, 1) for v in spr]
    if any(sp > max(25.0, 0.2 * abs(md)) for sp, md in zip(spr, med)) or min(med) < 0:
        info["why"] = "tier pairs disagree"
        return None, info
    return [round(v, 1) for v in med], info


# ---------- main pipeline ----------

def resolve_flat_dir(folder, flat_dir=None):
    """Where the flats are: what the caller asked for, or the convention.

    "" / None  -> a flats subfolder of the light folder if there is one
    "off"      -> no flat correction even if such a folder exists
    anything else -> that path, expanded
    """
    from . import flat as _flat
    s = (flat_dir or "").strip()
    if s.lower() in ("off", "none", "no", "-"):
        return None
    if s:
        p = os.path.abspath(os.path.expanduser(s))
        if not holds_lights(folder, p):
            return p
        # the light frames themselves are not flats (2026-10-07: a run on
        # a test set built its "master flat" from the eclipse frames)
    return _flat.find_flat_dir(folder)


def holds_lights(folder, d):
    """True when calibration folder `d` is the light folder, or holds any of
    its raw files (same name and size). Such a folder is refused as flats,
    bias or darks, and the conventional subfolder is used instead."""
    try:
        if not d or not os.path.isdir(d):
            return False
        if os.path.realpath(d) == os.path.realpath(folder):
            return True
        lights = {(os.path.basename(p), os.path.getsize(p)) for p in list_raws(folder)}
        if not lights:
            return False
        return any((os.path.basename(p), os.path.getsize(p)) in lights for p in list_raws(d))
    except Exception:
        return False


def find_short_dir(folder):
    """A subfolder of short exposures kept apart from the bracket (0.24 lab):
    the first one whose name has "short" or "prom" in it and holds frames. Its
    frames feed the prominence layer and nothing else. A folder chosen by
    hand in tab 1 (frameselect.dir_override) comes first; "off" means none."""
    try:
        from .frameselect import dir_override
        _st, _p = dir_override(folder, "short")
        if _st == "off":
            return None
        if _st == "path":
            return _p
    except Exception:
        pass
    try:
        for name in sorted(os.listdir(folder)):
            p = os.path.join(folder, name)
            n = name.lower()
            if (os.path.isdir(p) and ("short" in n or "prom" in n)
                    and not n.startswith("eclipseforge")):
                try:
                    if list_raws(p):
                        return p
                except Exception:
                    continue
    except Exception:
        pass
    return None


def short_frames(folder):
    """The short exposures of a folder: the frames of its short-exposure
    subfolder (find_short_dir) and the frames of the image folder given that
    role in the Frames panel (frameselect.reassigned). Returns (where they
    come from, in words; [paths])."""
    sd = find_short_dir(folder)
    ps = []
    if sd:
        try:
            ps = list(list_raws(sd))
        except Exception:
            ps = []
    ex = []
    try:
        from .frameselect import reassigned
        ex = [p for p in reassigned(folder, "short") if p not in ps]
    except Exception:
        pass
    label = os.path.basename(sd) if (sd and ps) else ""
    if ex:
        label = (label + " and " if label else "") + f"{len(ex)} given that role in Frames"
    return label, ps + ex


def resolve_calib_dir(folder, which, arg=None):
    """Where the bias or dark frames are. Same contract as resolve_flat_dir.

    `which` is "bias" or "dark". The conventional subfolder names are `bias/`
    and `darks/` beside the light frames, alongside `flats/`; list_raws() reads
    only the files directly in a folder, so none of the three can ever be
    mistaken for a light frame.
    """
    from . import dark as _dark
    s = (arg or "").strip()
    if s.lower() in ("off", "none", "no", "-"):
        return None
    if s:
        p = os.path.abspath(os.path.expanduser(s))
        if not holds_lights(folder, p):
            return p
    return (_dark.find_bias_dir(folder) if which == "bias"
            else _dark.find_dark_dir(folder))


# COLOUR-PLANE ALIGNMENT (0.23.9, setting "Colour planes", off by default).
#
# Near the horizon the atmosphere is a weak prism: it lifts blue more than red,
# so the three colour images of one exposure land a few pixels apart along one
# direction. White balance cannot touch that -- it scales each channel, it does
# not move one. Measured on the reference test set (Sun low):
# the lunar limb fitted separately per channel sits 4.5 px apart in blue
# against red (2.1 px red-green, 2.4 px blue-green) along one line at about
# -48 deg in image coordinates, the same in a single 1/100 s tier (3.6 px) as in
# the merge, a pure shift all round the limb (0.5 px left after a shift-only
# fit, against 3.2 px before) and the SAME RADIUS in every channel -- so it is
# not lateral colour in the lens, which would scale one channel against another.
#
# The offset is measured here on the short tiers, per camera channel, from the
# lunar limb (fit_limb_rays on each channel, seeded by green), and red and blue
# are moved onto green right after each tier's demosaic: in CAMERA channels,
# before the white balance and the camera matrix, because the matrix mixes the
# three and a shift applied after it would move a mixture.
CPLANE_TIERS = 3            # the shortest tiers the offset is measured on
CPLANE_MIN_PX = 0.2         # below this in both channels: nothing to correct
CPLANE_MAX_SPREAD = 1.0     # tiers must agree to this (px) or nothing is applied


def measure_colour_planes(stacks_bayer, secs, demosaic_method, progress, skip=None):
    """Offset of the red and blue camera channels against green, full-res px,
    as {0: (dy, dx), 2: (dy, dx), "tiers": [...], ...}, or None with a reason
    logged. Positive dy = that channel's image sits lower than green's.
    `skip`: exposures whose stack has no clean limb to measure on (large Moon
    only, see the call); the next shortest ones take their place."""
    rows = []
    _cand = sorted(secs)
    if skip:
        _clean = [s for s in _cand if s not in skip]
        if len(_clean) >= 2:
            _left = [s for s in _cand[:CPLANE_TIERS] if s in skip]
            if _left:
                progress.log("colour planes: " + ", ".join(_exp_name(s) for s in _left)
                             + " not measured on (the Moon moves across that stack), the next "
                             "shortest exposure(s) instead", None)
            _cand = _clean
    for s in _cand[:CPLANE_TIERS]:
        try:
            rgb = _demosaic(stacks_bayer[s], demosaic_method)
            g = np.ascontiguousarray(rgb[:, :, 1])
            H, W = g.shape
            c0 = fit_limb(g, H / 2.0, W / 2.0)
            fg = fit_limb_rays(g, c0[0], c0[1], c0[2])
            if fg is None:
                continue
            row = {"tier": float(s), "G": [fg[0], fg[1], fg[2], fg[3]]}
            ok = True
            for c, nm in ((0, "R"), (2, "B")):
                f = fit_limb_rays(np.ascontiguousarray(rgb[:, :, c]), fg[0], fg[1], fg[2])
                if f is None or f[4] < 0.5 * f[5]:
                    ok = False
                    break
                row[nm] = [f[0] - fg[0], f[1] - fg[1], f[2] - fg[2], f[3]]
            del rgb, g
            if ok:
                rows.append(row)
        except Exception as e:
            progress.log(f"[warn] colour planes: tier {_exp_name(s)} not measured ({e})", None)
    if len(rows) < 2:
        progress.log("[warn] colour planes: < 2 tiers with a limb in every channel, "
                     "nothing applied", None)
        return None
    out = {"tiers": rows}
    worst = 0.0
    for c, nm in ((0, "R"), (2, "B")):
        dy = np.array([r[nm][0] for r in rows]); dx = np.array([r[nm][1] for r in rows])
        my, mx = float(np.median(dy)), float(np.median(dx))
        worst = max(worst, float(np.max(np.hypot(dy - my, dx - mx))))
        out[c] = (my, mx)
        out[nm] = {"dy": round(my, 3), "dx": round(mx, 3),
                   "dr": round(float(np.median([r[nm][2] for r in rows])), 3)}
    out["spread_px"] = round(worst, 3)
    txt = ("R %+.2f/%+.2f px, B %+.2f/%+.2f px vs G (dy/dx, "
           "%d tiers, spread %.2f px)"
           % (out[0][0], out[0][1], out[2][0], out[2][1], len(rows), worst))
    if worst > CPLANE_MAX_SPREAD:
        progress.log("[warn] colour planes: " + txt + ", tiers disagree, nothing applied", None)
        out["applied"] = False
        return out
    if max(np.hypot(*out[0]), np.hypot(*out[2])) < CPLANE_MIN_PX:
        progress.log("colour planes: " + txt + ", below %.1f px, not "
                     "corrected" % CPLANE_MIN_PX, None)
        out["applied"] = False
        return out
    progress.log("[ok] colour planes: " + txt + ", R and B moved onto G", None)
    out["applied"] = True
    return out


def _cp_apply(rgb, cp):
    """Move the red and blue camera channels onto green (see above). Cubic, as
    the tier shifts are, so no channel is softened against the others."""
    if not cp or not cp.get("applied"):
        return rgb
    for c in (0, 2):
        dy, dx = cp[c]
        rgb[:, :, c] = ndimage.shift(rgb[:, :, c], (-dy, -dx), order=3,
                                     mode="nearest")
    return rgb


def _cp_shift(rgb, cp, dy=0.0, dx=0.0, unsq=None):
    """One cubic resample per channel for BOTH the colour-plane move and the
    tier shift. The two used to be separate passes -- red and blue were moved
    onto green, then all three channels were shifted onto the reference tier --
    which cost five cubic passes per tier where three do, and resampled red and
    blue twice (each cubic pass keeps ~0.88 of a 2.8 px feature, so the second
    pass cost another 12% of the finest structure on two channels). The tier
    shift is the same on all three channels, so folding it in here, before the
    white balance and the camera matrix, is exact: both are linear and
    per-pixel, and a shift commutes with them. A channel whose total shift is
    zero (the reference tier without a colour-plane move) is left untouched.
    The three channels run on threads; ndimage releases the GIL."""
    tot = []
    for c in range(3):
        cy, cx = (cp[c] if (cp and cp.get("applied") and c in (0, 2))
                  else (0.0, 0.0))
        tot.append((float(dy) - float(cy), float(dx) - float(cx)))
    todo = [c for c in range(3)
            if unsq is not None or abs(tot[c][0]) > 1e-6 or abs(tot[c][1]) > 1e-6]
    if not todo:
        return rgb

    def _one(c):
        rgb[:, :, c] = _place(rgb[:, :, c], tot[c][0], tot[c][1], order=3,
                              mode="nearest", unsq=unsq)

    if len(todo) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(todo)) as _ex:
            list(_ex.map(_one, todo))
    else:
        _one(todo[0])
    return rgb


# ---------- the refraction oval ("squash") and its removal ----------
#
# At low Sun the atmosphere compresses the image toward the horizon:
# differential refraction, dR/dh, 1.4-1.6 % at 7 degrees of altitude. The
# Moon is round, so the limb profile shows it directly as a cos(2 theta) term
# (reference test set, 2026-10-10: axis ratio 1.53 %, residual 0.34 px rms;
# a reference render corrects 1.41 % on the same frames). Every ring statistic in the
# detail layers assumes a round Sun, and at 3 R the oval is +-14 px.
#
# The stretch is folded into the ONE cubic resample every tier already goes
# through for its shift (see _cp_shift): out[o] = tier[S^-1 (o - C) + C - s].
# It costs nothing in time or sharpness. Applied only when the measured oval
# is in the refraction range and its short axis agrees with the dispersion
# direction (blue toward the zenith, measured by the colour-plane step on the
# same limb) and, when the site is known, with the refraction prediction.
UNSQUASH_MIN = 0.003      # axis ratio - 1 below this: not worth a transform
UNSQUASH_MAX = 0.04       # above this: not refraction, not corrected
UNSQUASH_AXIS_TOL = 25.0  # degrees between the oval's short axis and the dispersion
UNSQUASH_PRED_TOL = 0.6   # |measured - predicted| / predicted, when a site is known


def fit_limb_oval(profs):
    """cos(2 theta) fit to the median of per-tier limb profiles (720 samples
    over 0..2 pi, y = cy + r sin theta, x = cx + r cos theta), with the
    cos/sin terms absorbing any decentre. Returns dict or None."""
    P = np.nanmedian(np.asarray(profs, float), axis=0)
    n = P.size
    th = np.linspace(0, 2 * np.pi, n, endpoint=False)
    A = np.stack([np.ones(n), np.cos(th), np.sin(th), np.cos(2 * th), np.sin(2 * th)], 1)
    ok = np.isfinite(P)
    if ok.sum() < 0.8 * n:
        return None
    coef, *_ = np.linalg.lstsq(A[ok], P[ok], rcond=None)
    res = P[ok] - A[ok] @ coef
    R = float(coef[0])
    if R <= 0:
        return None
    e = float(np.hypot(coef[3], coef[4]) / R)
    phi_long = 0.5 * float(np.arctan2(coef[4], coef[3]))      # radians, where r is largest
    return {"e": e, "ratio": (1 + e) / (1 - e), "R": R,
            "phi_long_deg": float(np.degrees(phi_long) % 180.0),
            "phi_short_deg": float((np.degrees(phi_long) + 90.0) % 180.0),
            "rms_before": float(np.std(P[ok] - np.mean(P[ok]))),
            "rms_after": float(np.std(res)),
            "decentre_px": float(np.hypot(coef[1], coef[2]))}


def unsquash_matrix(ratio, phi_short_deg):
    """The 2x2 (y, x) stretch by `ratio` along the short axis."""
    phi = np.radians(phi_short_deg)
    u = np.array([np.sin(phi), np.cos(phi)], float)
    return np.eye(2) + (float(ratio) - 1.0) * np.outer(u, u)


def refraction_squash(alt_deg, height_m=None):
    """Predicted axis ratio - 1 from differential refraction at the refracted
    altitude `alt_deg` (Bennett's formula, scaled for the site's pressure)."""
    from .observer import refraction_factor
    def _ref(h):
        return (1.0 / np.tan(np.radians(h + 7.31 / (h + 4.4)))) / 60.0    # degrees
    d = 0.05
    k = refraction_factor(height_m or 0.0)
    return float(k * (_ref(alt_deg - d) - _ref(alt_deg + d)) / (2 * d))


def _shift_cover(shape, d, margin=0):
    """Where an image moved by d = (dy, dx) with ndimage.shift still shows its
    own pixels (not the filling at the edge), `margin` px inside that."""
    H, W = shape
    y0, y1 = max(0, int(np.ceil(d[0])) + margin), min(H, H + int(np.floor(d[0])) - margin)
    x0, x1 = max(0, int(np.ceil(d[1])) + margin), min(W, W + int(np.floor(d[1])) - margin)
    m = np.zeros(shape, bool)
    if y1 > y0 and x1 > x0:
        m[y0:y1, x0:x1] = True
    return m


def _place(img, dy, dx, order=1, mode="nearest", cval=0.0, unsq=None, origin=(0.0, 0.0), scale=1.0):
    """ndimage.shift(img, (dy, dx)) with the un-squash folded in, when there
    is one: out[o] = in[S^-1 (o - C) + C - s]. `origin` is where this image's
    (0, 0) sits in the frame `unsq["C"]` is given in (a sub-box), `scale` is
    this image's pixel size relative to that frame (0.5 for a half-res
    image: C and s are then halved)."""
    if unsq is None:
        return ndimage.shift(img, (dy, dx), order=order, mode=mode, cval=cval)
    S = np.asarray(unsq["S"], float)
    C = (np.asarray(unsq["C"], float) - np.asarray(origin, float)) * float(scale)
    Si = np.linalg.inv(S)
    # "t": a shift added before the matrix (a turn about another centre than C)
    t = np.asarray(unsq.get("t") or (0.0, 0.0), float) * float(scale)
    off = C - Si @ C - np.array([dy, dx], float) - t
    return ndimage.affine_transform(img, Si, offset=off, order=order, mode=mode, cval=cval)


def _unsq_point(p, unsq, origin=(0.0, 0.0), scale=1.0):
    """Where a point of the un-stretched frame lands after the stretch."""
    if unsq is None:
        return tuple(p)
    S = np.asarray(unsq["S"], float)
    C = (np.asarray(unsq["C"], float) - np.asarray(origin, float)) * float(scale)
    t = np.asarray(unsq.get("t") or (0.0, 0.0), float) * float(scale)
    q = S @ (np.asarray(p[:2], float) + t - C) + C
    return (float(q[0]), float(q[1]))


def _cp_clip(cmax, cp):
    """The clipping test is asked of the mosaic, where the channels are still
    where the sensor put them; after the move a clipped red or blue photosite
    lands up to a few px away, so the flag is widened by that much."""
    if not cp or not cp.get("applied"):
        return cmax
    k = int(np.ceil(max(np.hypot(*cp[0]), np.hypot(*cp[2]))))
    return ndimage.maximum_filter(cmax, size=2 * k + 1) if k > 0 else cmax


_COV_FRAC = 0.10                 # frames of one exposure lying this share of the long side apart: counted by coverage
_COV_RAMP = 0.04                 # a frame's weight rises from its edge over this share of the long side
_ROT_LINK_ERR_MAX_DEG = 0.15     # a pairwise turn between two exposures counts when measured this well


class RotationRerun(Exception):
    """One exposure turned within itself while the others did not
    (rotation.contradicted): the stack is made again without that turn."""


def run(folder, progress, *args, **kw):
    """The pipeline (_run_once). When the frame rotation check finds that one
    exposure's turn is contradicted by the others, the run is made a second
    time with that turn refused (rotation_veto.json in the work folder, read
    and removed at the start of that run)."""
    try:
        return _run_once(folder, progress, *args, **kw)
    except RotationRerun:
        return _run_once(folder, progress, *args, **kw)


def _run_once(folder, progress: Progress, crop_pc=1600, denoise="off",
        earthshine=False, despeckle=True, frames="all", export_tiers=False,
        tier_linear=False, flat_dir=None, feather="taper",
        wb_source="camera", demosaic_method="mhc",
        photometry="linfit", bias_dir=None, dark_dir=None,
        photo_solve="network", tier_mode="exposure",
        fnrgf_preset="published", stack_combine="clip",
        align_filter="isotropic", align_corr="semi",
        intra_lock="corona", partialconv=True, colour_planes="auto",
        align_mode="auto", bracket_mode="tiers", _sub=None, noise_map=False):
    # every option, as given: HDR per bracket runs each bracket with the same
    _run_kw = dict(crop_pc=crop_pc, denoise=denoise, earthshine=earthshine,
                   despeckle=despeckle, frames=frames, export_tiers=False,
                   tier_linear=tier_linear, flat_dir=flat_dir, feather=feather,
                   wb_source=wb_source, demosaic_method=demosaic_method,
                   photometry=photometry, bias_dir=bias_dir, dark_dir=dark_dir,
                   photo_solve=photo_solve, tier_mode=tier_mode,
                   fnrgf_preset=fnrgf_preset, stack_combine=stack_combine,
                   align_filter=align_filter, align_corr=align_corr,
                   intra_lock=intra_lock, partialconv=partialconv,
                   colour_planes=colour_planes, align_mode=align_mode)
    # THE NOISE MAP (2026-11-23): every tier is also stacked from its
    # frames in two interleaved halves A and B; (A - B), scaled to the noise of
    # the full stack, holds no corona at all, only noise. It goes through the
    # merge with the merge's own weights, which gives one honest realisation of
    # the picture's noise (noise_lum.npy) -- measured, not modelled.
    _halfstack = bool(noise_map) and not _sub and str(bracket_mode or "tiers").lower() != "hdr"
    if noise_map and not _halfstack:
        progress.log("noise map: not made in this mode (HDR per bracket)", None)
    noise_bayer = {}
    from . import flat as _flat
    from . import dark as _dark
    # WHAT THE FRAMES OF ONE TIER ARE ALIGNED ON. "corona" ignores the Moon
    # (see corona_shift); "moon" is the pre-0.23.8 estimator. Per PAIR, the
    # corona setting still falls back to the Moon when that window holds too
    # little corona to lock on -- measured, not assumed, and the log says so
    # per tier. "mixed" is that same fallback with a far higher bar
    # (INTRA_LOCK_MIXED_MIN), which in practice puts the fast tiers on the Moon
    # and the rest on the corona, but by measured coverage rather than by
    # shutter speed. It is offered, NOT recommended and NOT measured: on a
    # round-robin bracket the fast tiers are the ones whose inner corona must
    # not be smeared, so sending them to the Moon gives up exactly what the
    # corona lock was for. It is here to be A/B'd on real data.
    _intra_lock = str(intra_lock or "corona").strip().lower()
    if _intra_lock not in ("corona", "moon", "mixed"):
        _intra_lock = "corona"
    if _sub:
        # ONE BRACKET OF AN HDR-PER-BRACKET RUN (bracketmode.py): its own
        # files go to a subfolder, the master flat and dark are the main run's
        # (cached there), and it stops after its merge
        wd = _sub["wd"]
        os.makedirs(wd, exist_ok=True)
        _mwd = _sub["masters_wd"]
        paths = list(_sub["paths"])
        export_tiers = False
    else:
        wd = workdir(folder)
        _mwd = wd
        paths = list_raws(folder)
    # FRAMES FORCED IN by the user (Frames panel, frameselect.py): they pass
    # the not-totality test, the sharpness choice and the brightness test,
    # and the log says so each time
    try:
        from .frameselect import forced as _fs_forced, key as _fs_key
        _fk = _fs_forced(folder)
        _forced = {p for p in paths if _fs_key(p, folder) in _fk}
    except Exception:
        _forced = set()
    if _forced:
        progress.log(f"{len(_forced)} frame(s) forced in by you: "
                     + ", ".join(sorted(os.path.basename(p) for p in _forced)), None)
    if len(paths) < 3:
        raise RuntimeError(f"only {len(paths)} raw files found in {folder}")
    progress.log(f"{len(paths)} raw files found", 0.01)
    # Say out loud which ECLIPSEFORGE_* switches this BUILD actually honours.
    # During a bisect a switch was set on a shell that then launched an older
    # build, which ignored it silently; the run looked like a test and was a
    # repeat of the default, bit for bit. A build that can read the variable
    # says so here, so its absence is the signal that the app was not reinstalled.
    _sw = {k: v for k, v in os.environ.items()
           if k.startswith("ECLIPSEFORGE_") and v not in ("", "0")}
    if _sw:
        progress.log("switches honoured by this build (%s): %s"
                     % (__version__, ", ".join("%s=%s" % kv
                                               for kv in sorted(_sw.items()))),
                     None)
    _flat_dir = resolve_flat_dir(folder, flat_dir)
    _bias_dir = resolve_calib_dir(folder, "bias", bias_dir)
    _dark_dir = resolve_calib_dir(folder, "dark", dark_dir)
    for _what, _arg, _got in (("flats", flat_dir, _flat_dir), ("bias", bias_dir, _bias_dir),
                              ("darks", dark_dir, _dark_dir)):
        _a = (_arg or "").strip()
        if _a and _a.lower() not in ("off", "none", "no", "-") and holds_lights(
                folder, os.path.abspath(os.path.expanduser(_a))):
            progress.log(f"[warn] {_what} folder ignored: it holds the light frames; "
                         + (f"using {os.path.basename(_got)}/" if _got else f"no {_what} applied"), None)
    stats = {"version": __version__, "folder": folder, "n_files": len(paths),
             "options": {"denoise": denoise, "earthshine": bool(earthshine),
                         "despeckle": bool(despeckle), "frames": frames,
                         "export_tiers": bool(export_tiers),
                         "tier_linear": bool(tier_linear),
                         "noise_map": bool(_halfstack),
                         "feather": str(feather),
                         "wb_source": str(wb_source),
                         "demosaic": str(demosaic_method),
                         "photo_solve": str(photo_solve),
                         "fnrgf_preset": str(fnrgf_preset),
                         "stack_combine": str(stack_combine),
                         "align_filter": str(align_filter),
                         "align_corr": str(align_corr),
                         "intra_lock": str(intra_lock),
                         "partialconv": bool(partialconv),
                         "tier_mode": str(tier_mode),
                         "align_mode": str(align_mode or "auto"),
                         "colour_planes": str(colour_planes),
                         "intra_subpixel": bool(INTRA_SUBPIXEL),
                         "flat_dir": _flat_dir,
                         "bias_dir": _bias_dir, "dark_dir": _dark_dir},
             "camera_info": read_camera_info(paths[0])}

    # FRAMES ANOTHER PROGRAM ALREADY REGISTERED (2026-10-13). Decided from the
    # data: a registering writer (a stacking program) pads every frame it
    # shifted with a black border of that frame's own width -- see
    # simple.writer_registered. Such a set is stacked as written, in this path
    # as in the simple stack: re-aligning it only adds error (a FITS
    # test set from a stacking program: a re-alignment moved the 6.5 s frame 6 px off a registration
    # that holds to ~2 px). "align" and "keep" overrule the detection.
    _am = str(align_mode or "auto").strip().lower()
    if _am not in ("auto", "align", "keep"):
        _am = "auto"
    if _am == "keep":
        _keep_reg = True
        progress.log("alignment off (setting): the frames are stacked as they are", None)
    elif _am == "align":
        _keep_reg = False
    else:
        try:
            from .simple import writer_registered as _wreg
            _keep_reg, _wb = _wreg(paths)
        except Exception as _e:
            _keep_reg, _wb = False, []
            progress.log(f"[odd] registration check skipped ({_e})", None)
        if _keep_reg:
            progress.log(f"frames already registered by the program that wrote them "
                         f"({len(_wb)} of the sampled frames carry a registration "
                         f"border, widths differ): kept as written, no alignment", None)
    stats["prealigned"] = bool(_keep_reg)

    # --- metadata & tiers ---
    meta = {}
    for p in paths:
        sec, iso, ts = read_exif(p)
        meta[p] = {"sec": sec, "iso": iso, "ts": ts}
    # FRAMES OUTSIDE TOTALITY (2026-12-05; totality.py). Tests and
    # partial-phase frames shot minutes away from the totality frames are left
    # out here, by their clocks and, with the site saved, by the predicted
    # contacts. On a tripod test set seven of them (6 to 42 min before
    # totality, five at another focal length) made the shoot read as 45 min
    # long, put the Moon's reference moment 20 min before totality and stopped
    # the run on contradicting links; switched off by hand, the shoot read
    # 2 min 47 s. Frames forced in by the user stay.
    if not _sub:
        _bn = {os.path.basename(p): p for p in paths}
        try:
            from . import totality as _tot
            from .observer import load as _site_load
            from .timeline import epoch_of as _eo
            _tz = _tot.split({n: (_eo(meta[p]["ts"]) if meta[p]["ts"] else None) for n, p in _bn.items()},
                             {n: meta[p]["ts"] for n, p in _bn.items()}, _site_load(folder))
        except Exception as _e:
            _tz = None
            progress.log(f"[odd] totality frames not checked ({_e})", None)
        _outn = dict((_tz or {}).get("outside") or {})
        for n in sorted(_outn):
            if _bn[n] in _forced:
                progress.log(f"{n} kept, forced in by you ({_outn.pop(n)})", None)
        if _outn and len(paths) - len(_outn) >= 3:
            progress.log(f"[warn] {len(_outn)} frame(s) shot outside totality left out "
                         "(switch them off in Frames, or force them in there):", None)
            for n in sorted(_outn):
                progress.log(f"  {n}: {_outn[n]}", None)
            paths = [p for p in paths if os.path.basename(p) not in _outn]
            stats["outside_totality"] = _outn
            stats["n_files"] = len(paths)
        _clk = (_tz or {}).get("clock")
        if _clk and _clk.get("from") != "site":
            progress.log(f"camera clock: the frames fall in the predicted totality at UTC{_clk['offset_h']:+g}"
                         + (f" (the site form says UTC{_clk['site_offset_h']:+g})"
                            if _clk.get("site_offset_h") is not None else ""), None)
    tiers = {}
    # ONE TIER PER FRAME, when asked for.
    #
    # Grouping by EXIF shutter speed is the one place this pipeline TRUSTS the
    # exposure metadata rather than measuring past it. Everything downstream
    # already measures: `cal[s]` is fitted from the data, and a bench over three
    # header ladders showed the merged levels move by one constant and 0.6% of
    # shape when the times are wrong. But two frames only land in the same tier
    # -- and get averaged as though they were the same measurement -- because
    # their headers say so.
    #
    # On a FITS test set the exposure times were typed in by hand from the
    # video, so that is exactly the assumption that does not hold. Druckmüller,
    # Rušin & Minarovjech (2006) do not group at all: every frame is calibrated
    # and enters one weighted average. This is that, reached the cheap way.
    #
    # THE KEY STAYS THE EXPOSURE TIME, nudged by a relative 1e-9 per frame so
    # the dict keeps them apart. That is far below any measurement precision --
    # `s * cal[s]` is unchanged to nine figures, the ordering is unchanged, and
    # `_exp_name(s)` prints the same string -- so nothing downstream has to
    # learn a new kind of key. The alternative, an opaque key plus a parallel
    # seconds lookup, would touch every `s * cal[s]` in this file.
    _tm = str(tier_mode or "exposure").strip().lower()
    if _tm == "frame":
        for k, p in enumerate(sorted(paths, key=lambda q: (meta[q]["sec"], q))):
            tiers[float(meta[p]["sec"]) * (1.0 + k * 1e-9)] = [p]
        progress.log(f"one tier per frame: {len(tiers)} frames, no grouping", None)
    elif _tm == "settings":
        # TIERS BY CAMERA SETTINGS (2026-12-05). A camera that changes ISO
        # and aperture along with the shutter (a tripod test set: 1/1000 s f/5.6
        # ISO 200 up to 3 s f/2.8 ISO 800 in 1-stop steps, 1/2 s at three
        # different apertures and ISOs) records the light of each frame in its
        # three settings. By shutter speed alone, 1/2 s f/5.6 ISO 200 and 1/2 s
        # f/4 ISO 400 land in one tier at a factor 4 apart. By measured
        # brightness, the clipped long frames measured far off (2 s f/2.8
        # ISO 400 at 41 % of what its settings give; the four 2 s ISO 800 frames
        # spread over four tiers) and a bracket that got 13 % less light split
        # off one-frame tiers. Here every combination of shutter, ISO and
        # aperture is one tier, at the light its settings give: seconds at the
        # most common ISO and f-number, so those tiers keep their own times.
        # Light that changed between brackets is the per-frame gain's job, as
        # with any grouping; the merge's calibration measures the steps.
        from collections import Counter as _Ctr
        _fnum = {}
        for p in paths:
            try:
                _fnum[p] = float(read_camera_info(p).get("f_number") or 0.0) or None
            except Exception:
                _fnum[p] = None
        _isov = {p: (float(meta[p]["iso"]) if meta[p]["iso"] else None) for p in paths}
        _hf = all(_fnum[p] for p in paths if meta[p]["sec"])
        _hi = all(_isov[p] for p in paths if meta[p]["sec"])
        _combo = {}
        for p in paths:
            if not (meta[p]["sec"] and meta[p]["sec"] > 0):
                continue
            c = (round(float(meta[p]["sec"]), 9), round(_isov[p]) if _hi else None,
                 round(_fnum[p], 1) if _hf else None)
            _combo.setdefault(c, []).append(p)
        _iref = _Ctr(c[1] for c, ps in _combo.items() for _ in ps).most_common(1)[0][0] if _combo else None
        _fref = _Ctr(c[2] for c, ps in _combo.items() for _ in ps).most_common(1)[0][0] if _combo else None
        _tinfo = {}
        for c, ps in sorted(_combo.items()):
            k = c[0] * ((c[1] / _iref) if _hi else 1.0) * (((_fref / c[2]) ** 2) if _hf else 1.0)
            while k in tiers:
                k *= 1.0 + 1e-9
            tiers[k] = ps
            _tinfo[k] = c
        _by = ["shutter speed"] + (["ISO"] if _hi else []) + (["aperture"] if _hf else [])
        _at = " and ".join(x for x in ((f"ISO {_iref:g}" if _hi else ""), (f"f/{_fref:g}" if _hf else "")) if x)
        progress.log(f"tiers by camera settings: {len(tiers)} tiers from " + " and ".join(_by)
                     + (f" (brightness given at {_at})" if _at else "")
                     + ("" if (_hi and _hf) else "; the files do not all carry "
                        + " and ".join(x for x, h in (("their ISO", _hi), ("their f-number", _hf)) if not h)
                        + ", so it is left out of the grouping"), None)
        _other = [k for k in sorted(_tinfo) if (_hi and _tinfo[k][1] != _iref) or (_hf and _tinfo[k][2] != _fref)]
        if _other:
            progress.log("  at other settings: " + ", ".join(
                f"{_exp_name(_tinfo[k][0])}"
                + (f" f/{_tinfo[k][2]:g}" if _hf else "") + (f" ISO {_tinfo[k][1]:g}" if _hi else "")
                + f" = {_exp_name(k)} ({len(tiers[k])})" for k in _other), None)
        stats["tier_settings"] = {f"{k:g}": {"sec": c[0], "iso": c[1], "f": c[2], "n": len(tiers[k])}
                                  for k, c in _tinfo.items()}
    elif _tm == "measured":
        # TIERS BY MEASURED BRIGHTNESS (grouping.py): for headers whose times
        # are labels rather than exposures. The keys are seconds-like (scaled
        # to the headers in the median), so nothing below changes; dark
        # current is still scaled per frame by its own header time.
        from .grouping import by_brightness
        tiers, _ginfo = by_brightness(
            [p for p in paths if meta[p]["sec"] and meta[p]["sec"] > 0],
            {p: meta[p]["sec"] for p in paths}, {p: meta[p]["ts"] for p in paths},
            progress)
        stats["tier_measured"] = {k: v for k, v in _ginfo.items() if k != "frames"}
        stats["tier_measured_frames"] = _ginfo["frames"]
    else:
        for p in paths:
            tiers.setdefault(meta[p]["sec"], []).append(p)
    # a broken ExposureTime (0 s) divided every merge by zero and cached inf
    _bad = [s for s in tiers if not (s > 0)]
    for s in _bad:
        progress.log(f"[warn] {len(tiers[s])} frame(s) with no usable exposure time left out: "
                     + ", ".join(os.path.basename(q) for q in tiers[s][:4]), None)
        del tiers[s]
    if not tiers:
        raise RuntimeError("no frame has a usable exposure time in its metadata")
    secs = sorted(tiers)
    isos = sorted({meta[p]["iso"] for p in paths if meta[p]["iso"]})
    stats["iso"] = ", ".join(str(i) for i in isos) if isos else None
    tss = sorted(x for x in (meta[p]["ts"] for p in paths) if x)
    if tss:
        stats["shot_first"], stats["shot_last"] = tss[0], tss[-1]
    def _epoch(ts):
        try:
            # EXIF writes "2026:08:12 13:47:53"; FITS DATE-OBS is ISO-8601 with
            # a T, "2026-08-12T13:47:53.0" (0.22.78). Splitting on a space alone
            # failed on every FITS bracket, so _epoch returned None for all of
            # them and the lunar track fell back to frame index -- which is a
            # different quantity with the same units and no error anywhere.
            d, tm = str(ts).replace("T", " ").split(" ", 1)
            Y, Mo, D = (int(x) for x in d.replace("-", ":").split(":"))
            h, mi, se = (int(float(x)) for x in tm.split(":")[:3])
            return (((Y * 12 + Mo) * 31 + D) * 24 + h) * 3600.0 + mi * 60.0 + se
        except Exception:
            return None
    tier_time = {}
    for s_ in secs:
        es = [e for e in (_epoch(meta[p_]["ts"]) for p_ in tiers[s_]) if e is not None]
        tier_time[s_] = float(np.mean(es)) if es else None
    _tt_real = not any(v is None for v in tier_time.values())
    if any(v is None for v in tier_time.values()):
        # no usable timestamps: order the tiers by cumulative frame count, which
        # is the shooting order and close enough to a time axis
        cum, acc_n = {}, 0
        for s_ in secs:
            cum[s_] = acc_n + len(tiers[s_]) / 2.0
            acc_n += len(tiers[s_])
        tier_time = cum
    else:
        t0 = min(tier_time.values())
        tier_time = {kk: vv - t0 for kk, vv in tier_time.items()}
    # THE TIME ZERO of the tiers' times (the Moon track): the earliest tier's mean
    # time, on the same clock as _epoch; kept to tell the report how far it lies
    # from its named zero, the first stacked frame (shot_first)
    _tt_zero = t0 if _tt_real else None

    progress.log(f"{len(secs)} exposure tiers: " +
                 ", ".join(f"{s:g}s x{len(tiers[s])}" for s in secs), 0.03)
    _bracket_of = None
    # REPEATED BRACKETS (2026-10-14): which frames were shot together, found
    # from the time stamps and the exposure order (brackets.py). Recorded and
    # reported only; the per-bracket steps build on it.
    try:
        from .brackets import find_brackets as _fb, describe as _fbd
        _bp = [p_ for s_ in secs for p_ in tiers[s_]]
        _bres = _fb(_bp, {p_: meta[p_]["sec"] for p_ in _bp},
                    {p_: _epoch(meta[p_]["ts"]) for p_ in _bp})
        stats["brackets"] = {
            "repeated": bool(_bres["repeated"]), "n": int(_bres["n"]),
            "span_s": _bres["span_s"], "list": _bres["brackets"],
            "reason": _bres["reason"],
            "of": {os.path.basename(k): int(v) for k, v in _bres["of"].items()}}
        progress.log(_fbd(_bres), None)
        _bracket_of = dict(_bres["of"]) if _bres.get("repeated") else None
    except Exception as _e:
        progress.log(f"[warn] bracket detection failed ({_e})", None)
    # FITS is stored bottom-up and every other format is not, so say which way
    # up these were read. The first FITS run came out mirrored and the log gave
    # no hint why -- there was nothing about orientation in it at all.
    try:
        from .fits import is_fits as _isf, row_order as _row
        if paths and _isf(paths[0]):
            _ro = _row(paths[0])
            stats["fits_row_order"] = _ro
            progress.log(f"FITS row order: {_ro}, flipped to top-down"
                         if not _ro.startswith("TOP") else
                         f"FITS row order: {_ro}, used as stored", None)
    except Exception:
        pass

    # --- per-tier: decode, quality, intra-align, stack (half-res + full-res bayer) ---
    _edge = {}          # per tier: invalid border (top, bottom, left, right), full-res px
    # Exposure exponent in the merge weight. 1.0 is the historical behaviour and
    # stays unless _pick_weight_alpha measures something better on this data.
    _walpha = 1.0
    sat_half = {}
    stacks_half = {}
    stacks_bayer = {}
    quality = {}
    color_info = None
    n_done = 0
    hot = None
    # Per-tier combine. 'clip' keeps every aligned frame of a tier in memory at
    # once, which is why it is a choice: the peak working set goes up by roughly
    # (frames - 1) x one tier's worth of arrays.
    _clip_stack = str(stack_combine or "mean").strip().lower() == "clip"
    # PER-FRAME MOON (2026-10-14): on by itself for repeated brackets,
    # ECLIPSEFORGE_PERFRAME_MOON=0 switches it off, =1 forces it on any set.
    _pfm_env = os.environ.get("ECLIPSEFORGE_PERFRAME_MOON", "").strip()
    _pfm_on = (_pfm_env == "1" or (_pfm_env == ""
               and bool((stats.get("brackets") or {}).get("repeated"))))
    _pfm_ep = {p_: _epoch(meta[p_]["ts"]) for s_ in secs for p_ in tiers[s_]}
    # APERTURES COMPARED ACROSS THE FRAME (2026-12-06; see _aperture_curve).
    # Only with Tiers: By camera settings and more than one f-number in the
    # set. The curve is measured and logged; with a camera re-pointed by hand
    # the log says what to expect of those frames (rings where they take
    # over) and what removes them (switching them off).
    # NOT APPLIED BY DEFAULT. ECLIPSEFORGE_APERTURE_LEVEL=1 divides the other
    # aperture's frames, as they are read, by the curve over its value at the
    # frame's centre (re-pointed sets only). On the test set that made each
    # f/4 exposure flat against the f/5.6 ones to 1-2 % (3-35 % before), but
    # the picture's rings stayed: those exposures are also 4-6 % off in scale
    # after the calibration and one of them is misregistered (frames clipped
    # round the Moon in different pointings). Without the f/4 frames the
    # merge is clean.
    _apfix, _apmap = {}, {}
    _ap_apply = os.environ.get("ECLIPSEFORGE_APERTURE_LEVEL", "").strip() == "1"
    if _tm == "settings" and not _sub:
        try:
            _fl = {p_: (round(_fnum[p_], 1) if _fnum.get(p_) else None) for s_ in secs for p_ in tiers[s_]}
            _fs = sorted({v_ for v_ in _fl.values() if v_})
            if len(_fs) >= 2 and _fref in _fs:
                _expo = {p_: float(meta[p_]["sec"]) * float(_isov[p_] or 1.0) for p_ in _fl if meta[p_]["sec"]}
                _refp = [p_ for p_, v_ in _fl.items() if v_ == _fref]
                for _fa in _fs:
                    if _fa == _fref:
                        continue
                    _cf, _ci = _aperture_curve([p_ for p_, v_ in _fl.items() if v_ == _fa], _refp, _pfm_ep, _expo)
                    if _cf is None:
                        progress.log(f"aperture f/{_fa:g} against f/{_fref:g}: not compared across the frame ({_ci})", None)
                        continue
                    stats.setdefault("aperture_curve", {})[f"{_fa:g}"] = dict(_ci, ref=f"{_fref:g}",
                                                                              applied=bool(_ap_apply and _ci["repointed"]))
                    _msg = (f"aperture f/{_fa:g} against f/{_fref:g}, from {_ci['pairs']} pairs of frames shot "
                            f"within {_AP_PAIR_DT:.0f} s: {_ci['centre']:.2f}x the light at the frame's centre, "
                            f"{_ci['corner']:.2f}x in its corners ({(_fref / _fa) ** 2:.2f}x by the f-numbers; "
                            f"the pairs agree to {100 * _ci['spread']:.1f} %)")
                    if _ci["repointed"] and _ap_apply:
                        _apfix[_fa] = _cf
                        progress.log(_msg + f"; the f/{_fa:g} frames are levelled to their centre "
                                            f"(ECLIPSEFORGE_APERTURE_LEVEL=1, a test)", None)
                    elif _ci["repointed"]:
                        progress.log("[warn] " + _msg + f". The camera was re-pointed, so this difference lies at "
                                     f"another place of the picture in each pointing and one factor per exposure "
                                     f"cannot follow it: expect rings and steps where the f/{_fa:g} exposures take "
                                     f"over. Switching the f/{_fa:g} frames off removes them (Frames, Show: bracket "
                                     f"frames not at f/{_fref:g})", None)
                    else:
                        progress.log(_msg, None)
        except Exception as _e:
            _apfix = {}
            progress.log(f"[warn] apertures not compared across the frame ({_e})", None)
    _pfm_t = [v for v in _pfm_ep.values() if v is not None]
    _pfm_tref = 0.5 * (min(_pfm_t) + max(_pfm_t)) if _pfm_t else None
    # WHERE THE SHOOT SITS IN TOTALITY (0.28.1): with the site known, C2,
    # mid-totality and C3 relative to the first frame (contacts.py), for the
    # report and the timeline; and the Moon's instant becomes mid-totality
    # when the shoot spans it (the symmetric choice, see contacts.py)
    _ct = None
    try:
        from . import observer as _obs_c, contacts as _ctm
        _st_c = _obs_c.load(folder)
        _ct = _ctm.shoot_contacts(_st_c, [meta[p_]["ts"] for s_ in secs for p_ in tiers[s_]],
                                  contacts=_ctm.contact_stamps(folder, wd))
    except Exception:
        _ct = None
    if _ct:
        stats["contacts"] = dict(_ct)
        _t0c = min(_pfm_t) if _pfm_t else 0.0
        _mid_ep = _t0c + float(_ct["mid_s"])
        _ct_line = (f"totality at the site: C2 {_ct['c2_s']:+.0f} s, mid {_ct['mid_s']:+.0f} s, "
                    f"C3 {_ct['c3_s']:+.0f} s from the first frame ({_ct['duration_s']:.0f} s; "
                    f"{_ctm.offset_text(_ct)})")
        if _pfm_t and min(_pfm_t) <= _mid_ep <= max(_pfm_t):
            _pfm_tref = _mid_ep
            stats["contacts"]["moon_instant"] = "mid-totality"
        else:
            stats["contacts"]["moon_instant"] = "middle of the shoot"
        progress.log(_ct_line, None)
        if float(_ct.get("outside_s") or 0) > 10.0:
            progress.log(f"[warn] frames up to {_ct['outside_s']:.0f} s outside the predicted totality: "
                         f"the camera clock or the site's time is off by about that much", None)
    if _pfm_tref is None:
        _pfm_on = False
    _pfm_tiers = {}
    _pfm_v = None
    _pfm_vinfo = {}
    _steady_series = {}      # per measured exposure: {frame: (time, relative brightness)}
    _steady_inner = {}       # per measured exposure: innermost ring measured (Moon radii)
    if _pfm_on:
        progress.log(f"Moon placed per frame: every tier stacked with the Moon of "
                     f"{_pfm_tref - min(_pfm_t):.0f} s into the {np.ptp(_pfm_t):.0f} s shoot"
                     + (" (mid-totality)" if (stats.get("contacts") or {}).get("moon_instant") == "mid-totality"
                        else ""), None)
        try:
            # up to three middle tiers, combined by the median: one tier's
            # error is ~0.01-0.02 px/s, which over six minutes is 4-7 px
            _cand = [s_ for s_ in secs if len(tiers[s_]) >= 3]
            # ONLY TIERS THAT SPAN TIME (0.32.0). A velocity is a distance over a
            # time; a burst of three frames shot within 1 s gives a direction
            # that is noise (measured on a test set: dy +0.93, dx -0.26 px/s from
            # 1 s, against dy +0.27, dx -0.86 from 27 s and 70 s). The middle
            # tiers are taken among those spanning at least half the longest span
            # (and 10 s); the old choice stands when none does.
            def _span(s_):
                _e = [_pfm_ep.get(p_) for p_ in tiers[s_]]
                _e = [e for e in _e if e is not None]
                return (max(_e) - min(_e)) if len(_e) >= 2 else 0.0
            _spmax = max((_span(s_) for s_ in _cand), default=0.0)
            _long = [s_ for s_ in _cand if _span(s_) >= max(10.0, 0.5 * _spmax)]
            if _long:
                _cand = _long
            _k = len(_cand) // 2
            _vt = _cand[max(0, _k - 1):_k + 2] if len(_cand) >= 3 else _cand
            _got = []
            for _vs in _vt:
                _steady_series[_vs] = {}
                _steady_inner[_vs] = {}
                _v1, _i1 = _pfm_rate_prepass(tiers[_vs], _pfm_ep, bright=_steady_series[_vs],
                                             bright_info=_steady_inner[_vs])
                if _v1 is None:
                    progress.log(f"Moon velocity not measured on the {_exp_name(_vs)} tier ({_i1})", None)
                    continue
                _got.append((_vs, _v1, _i1))
                progress.log(f"Moon against the corona on the {_exp_name(_vs)} tier: "
                             f"{2 * np.hypot(*_v1):.3f} px/s (dy {2 * _v1[0]:+.3f}, dx {2 * _v1[1]:+.3f}), "
                             f"{_i1['n']} frames over {_i1['span_s']:.0f} s, "
                             f"{2 * _i1['rms']:.2f} px about the line", None)
            if _got:
                _pfm_v = (float(np.median([g[1][0] for g in _got])),
                          float(np.median([g[1][1] for g in _got])))
                _pfm_vinfo = {"tiers": [float(g[0]) for g in _got],
                              "each": [[round(2 * g[1][0], 4), round(2 * g[1][1], 4)] for g in _got]}
                # the rate the eclipse elements give at the site, for comparison
                # (synthetic 6-min test 2026-10-18: the measured rate came out
                # 12 % under the injected one; said, not corrected)
                _vel = ""
                try:
                    from . import observer as _obs_v, eclipses as _ecl_v
                    _st_v = _obs_v.load(folder)
                    if _st_v and "lat" in _st_v and _st_v.get("date"):
                        _rr = _ecl_v.moon_rate(_st_v["date"], _st_v["lat"], _st_v["lon"], _st_v.get("height_m") or 0.0)
                        _Rh = float(np.median([g[2].get("R", 0) for g in _got]))
                        if _rr and _Rh > 0:
                            _vel = f"; the eclipse elements at the site give {2 * _rr * _Rh:.3f} px/s"
                            _pfm_vinfo["elements_px_s"] = round(2 * _rr * _Rh, 4)
                except Exception:
                    _vel = ""
                progress.log(f"Moon against the corona: {2 * np.hypot(*_pfm_v):.3f} px/s "
                             f"(median of {len(_got)} tier(s)); every tier placed with it{_vel}", None)
            else:
                # A CAMERA RE-POINTED BY HAND (2026-12-05): the other frames,
                # cut out at the reference frame's place, show another part of
                # the sky in a 1200 px window (the "Moon positions" scattered by
                # 380-430 px on a test set) and each exposure then fitted a rate of
                # its own, 0.09 to 0.88 px/s where the eclipse elements give 0.25.
                # With the whole frame as the window the corona is found wherever
                # it lies (the same set at half size: 0.27, 0.22, 0.28 px/s).
                # Only when the Moons lie off one drift line; a set that failed
                # for another reason is treated as before.
                for _vs in _vt:
                    _v1, _i1 = _pfm_rate_prepass(tiers[_vs], _pfm_ep, sz=10 ** 6, repointed_only=True)
                    if _v1 is None:
                        progress.log(f"Moon velocity, whole frame as the window, {_exp_name(_vs)} tier: "
                                     f"not measured ({_i1})", None)
                        continue
                    _got.append((_vs, _v1, _i1))
                    progress.log(f"Moon against the corona on the {_exp_name(_vs)} tier (whole frame as the window): "
                                 f"{2 * np.hypot(*_v1):.3f} px/s (dy {2 * _v1[0]:+.3f}, dx {2 * _v1[1]:+.3f}), "
                                 f"{_i1['n']} frames over {_i1['span_s']:.0f} s, "
                                 f"{2 * _i1['rms']:.2f} px about the line", None)
                if _got:
                    _pfm_v = (float(np.median([g[1][0] for g in _got])),
                              float(np.median([g[1][1] for g in _got])))
                    _pfm_vinfo = {"tiers": [float(g[0]) for g in _got], "whole_frame_window": True,
                                  "each": [[round(2 * g[1][0], 4), round(2 * g[1][1], 4)] for g in _got]}
                    progress.log(f"Moon against the corona: {2 * np.hypot(*_pfm_v):.3f} px/s (camera re-pointed: "
                                 f"median of {len(_got)} tier(s)); every tier placed with it", None)
                else:
                    progress.log("Moon velocity not measured: each tier fits its own", None)
        except Exception as _e:
            progress.log(f"[warn] Moon velocity pre-pass failed ({_e}): each tier fits its own", None)
            _pfm_v = None
    # ONE STEADY SKY FOR ALL EXPOSURES (2026-11-27). When the brightness of
    # the frames changes over the shoot (cloud passing), the rule further
    # down leaves frames out exposure by exposure, each against its own
    # median: on a 120 mm wide-field set (4 min of repeated brackets, thin
    # cloud for the first 2 min 15 s) it left out 46 of 81 and 40 of 75 short
    # frames and none of the long ones, so every exposure held another mix of
    # cloudy and clear sky. Cloud is not a factor on the whole frame (it dims
    # the inner corona and spreads light outward), so the exposures then
    # disagreed where one takes over from the next: by 9-21 % round the Moon,
    # and rings showed. With the frames of the clear 1 min 45 s alone, in
    # every exposure: 0.7 %, and no rings. The frames' brightness is measured
    # in the pre-pass above (they are decoded there anyway); when it is not
    # steady, the longest stretch in which every measured exposure is steady
    # is kept for ALL exposures. Frames forced in by hand stay. Sets whose
    # brightness is steady are not touched. ECLIPSEFORGE_NO_STEADY=1 switches
    # it off.
    if (_pfm_on and not _sub and _steady_series
            and os.environ.get("ECLIPSEFORGE_NO_STEADY", "") in ("", "0")):
        try:
            _st0, _st1, _sti = _steady_window({k: list(v.values()) for k, v in _steady_series.items()})
            _st_blind = {("%g" % k): v["inner_R"] for k, v in _steady_inner.items()
                      if v.get("inner_R") is not None and v["inner_R"] > STEADY_INNER_MAX
                      and ("%g" % k) in _sti.get("off_share", {})}
            if _st_blind:
                _sti["inner_clipped_R"] = _st_blind
            stats["steady_sky"] = dict(_sti)
            if _st0 is not None:
                _new, _out = {}, []
                for s_ in secs:
                    _kp = [p_ for p_ in tiers[s_]
                           if p_ in _forced or _pfm_ep.get(p_) is None
                           or (_st0 - 0.6 <= _pfm_ep[p_] <= _st1 + 0.6)]
                    if not _kp:
                        _kp = list(tiers[s_])      # an exposure shot only outside it stays whole
                    _out += [p_ for p_ in tiers[s_] if p_ not in _kp]
                    _new[s_] = _kp
                if _out:
                    _tb0 = min(_pfm_t)
                    for s_ in secs:
                        tiers[s_] = _new[s_]
                    stats["steady_sky"].update(
                        t0_s=round(_st0 - _tb0, 1), t1_s=round(_st1 - _tb0, 1),
                        left_out=sorted(os.path.basename(p_) for p_ in _out))
                    _pfm_t = [_pfm_ep[p_] for s_ in secs for p_ in tiers[s_] if _pfm_ep.get(p_) is not None]
                    # the Moon's instant: mid-totality when the kept frames span it, else their middle
                    _mid_k = (_tb0 + float(_ct["mid_s"])) if _ct else None
                    if _mid_k is not None and min(_pfm_t) <= _mid_k <= max(_pfm_t):
                        _pfm_tref = _mid_k
                    else:
                        _pfm_tref = 0.5 * (min(_pfm_t) + max(_pfm_t))
                        if _ct:
                            stats["contacts"]["moon_instant"] = "middle of the frames used"
                    progress.log(
                        f"[warn] brightness not steady over the shoot (frames beyond {100 * STEADY_DROP:.0f}% of "
                        "their exposure's median: "
                        + ", ".join((f"{_exp_name(float(k))} {100 * v:.0f}%" if k not in _st_blind else
                                     f"{_exp_name(float(k))} {100 * v:.0f}% (inner corona clipped, measured "
                                     f"from {_st_blind[k]:.2f} R: cannot see thin cloud)")
                                    for k, v in _sti["off_share"].items())
                        + f"): only the steady part is stacked, {_st0 - _tb0:.0f} s to {_st1 - _tb0:.0f} s after "
                        f"the first frame, in every exposure; {len(_out)} frame(s) outside it left out "
                        f"(force frames in 1 Images to keep them); the Moon is placed for "
                        f"{_pfm_tref - _tb0:.0f} s", None)
        except Exception as _e:
            progress.log(f"[warn] steady-sky choice skipped ({_e})", None)
    if _clip_stack:
        progress.log(f"per-tier combine: kappa-sigma clipped mean "
                     f"(kappa {STACK_KAPPA:g})", None)
    # Master flat, built once and divided out of every frame of every tier.
    # Built BEFORE any light frame is decoded: the build itself holds four
    # frame-sized accumulators, and overlapping that with a tier's worth of
    # decoded frames would double the peak working set for no reason.
    flat_master = None
    stats["flat"] = {"dir": _flat_dir}
    if _flat_dir:
        try:
            flat_master, _fi = _flat.load_or_build(folder, _flat_dir, None,
                                                   progress, _mwd)
            stats["flat"] = dict(_fi, dir=_flat_dir)
        except Exception as e:
            progress.log(f"[warn] flat correction skipped: master flat not built ({e})", None)
            stats["flat"] = {"dir": _flat_dir, "error": str(e)}
            flat_master = None
        if flat_master is None:
            progress.log("continuing without flat correction", None)
    # Master bias and per-second dark rate, built here for the same reason the
    # flat is: the build holds frame-sized accumulators and must not overlap
    # with a tier's worth of decoded lights.
    #
    # ORDER OF OPERATIONS. These are ADDITIVE and the flat is MULTIPLICATIVE,
    # so they come off first: (light - bias - rate*t) / F, not light/F - bias.
    # Applied after the clipping test, which has to see the sensor's own
    # response, and before the flat divides -- the two lines below the test.
    bias_master = dark_rate = None
    #: defects measured on the master dark, and per-Bayer-offset read noise
    #: measured on the master bias. Both stay OUT of `stats`: the first is a
    #: 44-megapixel bool array and report.json is JSON.
    _calib_defects = None
    _calib_read_noise = None
    _warm_logged = False        # the census below sits in the per-tier loop
    _nw = 0
    # Long-exposure hot pixels (see the per-frame test in the tier loop):
    # photosites flagged in any earlier frame, so a defect seen once in a
    # one-frame tier is repaired in every later one.
    _iso_seen = None
    _iso_on = bool(despeckle) and os.environ.get("ECLIPSEFORGE_LONG_HOT") in (None, "", "1")
    _iso_tot = {"repaired": 0, "frames": 0}
    _ISO_STRONG = 15.0
    stats["calib"] = {"bias_dir": _bias_dir, "dark_dir": _dark_dir}
    if _bias_dir or _dark_dir:
        if os.environ.get("ECLIPSEFORGE_NO_DARK") not in (None, "", "0"):
            progress.log("[warn] bias/dark correction disabled (ECLIPSEFORGE_NO_DARK)", None)
            stats["calib"]["error"] = "disabled by switch"
        else:
            try:
                bias_master, dark_rate, _ci = _dark.load_or_build(
                    folder, _bias_dir, _dark_dir, None, progress, _mwd,
                    light_iso=(isos[0] if len(isos) == 1 else None),
                    max_light_seconds=(max(secs) if secs else None))
                _calib_defects = _ci.pop("defect_map", None)
                _rn = ((_ci.get("bias") or {}).get("read_noise_cfa")
                       if isinstance(_ci.get("bias"), dict) else None)
                if _rn and len(_rn) == 4 and all(v > 0 for v in _rn):
                    _calib_read_noise = [float(v) for v in _rn]
                stats["calib"] = dict(_ci, bias_dir=_bias_dir,
                                      dark_dir=_dark_dir)
            except Exception as e:
                progress.log(f"[warn] bias/dark correction skipped: masters not built ({e})", None)
                stats["calib"] = {"bias_dir": _bias_dir, "dark_dir": _dark_dir,
                                  "error": str(e)}
                bias_master = dark_rate = None
    # A FITS THAT REPORTS NO BLACK LEVEL (2026-10-13): measured from the
    # frames and taken off as a bias, before the flat, as a reported one would
    # be -- see measure_black_from_tiers. Only when no master bias is given
    # and every frame is a FITS.
    _black_meas = None
    if bias_master is None and paths and all(
            os.path.splitext(p)[1].lower() in (".fit", ".fits", ".fts") for p in paths):
        try:
            _rf0 = open_frame(paths[0])
            _rep = bool(getattr(_rf0, "black_level_reported", True))
            _shape0 = tuple(_rf0.bayer.shape)
            del _rf0
            if not _rep and os.environ.get("ECLIPSEFORGE_NO_BLACK_MEASURE") in (None, "", "0"):
                _black_meas, _bi = measure_black_from_tiers(tiers, secs)
                stats["black_measured"] = dict(_bi, black=_black_meas)
                if _black_meas is not None:
                    bias_master = np.empty(_shape0, np.float32)
                    bias_master[0::2, 0::2] = _black_meas[0]
                    bias_master[0::2, 1::2] = _black_meas[1]
                    bias_master[1::2, 0::2] = _black_meas[1]
                    bias_master[1::2, 1::2] = _black_meas[2]
                    progress.log(
                        "[ok] no black level in file: measured from the frames, "
                        "R %.1f G %.1f B %.1f ADU (spread %s over %d tier pairs), "
                        "taken off before the flat"
                        % (_black_meas[0], _black_meas[1], _black_meas[2],
                           "/".join("%.0f" % v for v in _bi["spread"]), len(_bi["pairs"])), None)
                else:
                    progress.log(f"no black level in file and not measurable "
                                 f"({_bi.get('why')}): the pedestal fits below "
                                 f"estimate it", None)
        except Exception as _e:
            _black_meas = None
            progress.log(f"[warn] black level measurement skipped ({_e})", None)
    _set_discs = []      # (cy, cx, R) half-res of frames whose disc agreed, all tiers so far
    _ref_anchor = None   # the first exposure's reference frame: its time, the frames' drift, the Moon's radius
    # FRAME ROTATION (2026-11-25, see rotation.py): turns measured within each
    # tier (rows: dt, theta, err) and the time of each tier's reference frame,
    # for the rate across tiers further down
    from . import rotation as _rotm
    _rot_on = _rotm.enabled() and not _sub
    # (2026-11-27, lab) a file "no_rotation" in the work folder switches the
    # turn correction off for one set, as ECLIPSEFORGE_NO_ROTATION does
    if _rot_on and os.path.exists(os.path.join(workdir(folder), "no_rotation")):
        _rot_on = False
        progress.log("frame rotation check off for this set (no_rotation file)", None)
    # a turn refused because the other exposures do not turn (rotation_veto.json,
    # written by the first run when rotation.contradicted found one): read once
    _rot_veto = set()
    _rot_vf = os.path.join(workdir(folder), "rotation_veto.json")
    if _rot_on and not _sub and os.path.exists(_rot_vf):
        try:
            with open(_rot_vf) as _f:
                _rot_veto = {float(x) for x in json.load(_f).get("tiers", [])}
        except Exception:
            _rot_veto = set()
        try:
            os.remove(_rot_vf)
        except OSError:
            pass
    _rot_rows, _rot_tbest, _rot_intra = [], {}, {}
    _repointed = set()      # exposures whose frames lie off a straight drift line (camera re-pointed by hand)
    _cov_tiers = set()      # exposures stacked with each frame counted only where it has data (_cov_on)
    _roll = {}              # frame -> its roll (rad), on one scale across the exposures (re-pointed sets)
    _roll_meas = set()      # frames whose roll comes from their own measured turn (not the default 0, not lent)
    _fpos = {}              # frame -> (time s, Moon y, Moon x) in its own raw frame, half-res

    def _roll_like(q, R_half):
        """The roll of the frame shot closest in time to q in the SAME pointing,
        among the frames whose roll is known; None when there is none. Same
        pointing: no further apart than the sky drifts in the time between
        them (a fixed camera: the Moon's radius every 64 s) plus a little."""
        if q not in _fpos:
            return None
        t0, y0, x0 = _fpos[q]
        best_ = None
        for k_, rl_ in _roll.items():
            if k_ == q or k_ not in _fpos:
                continue
            t1, y1, x1 = _fpos[k_]
            dt_ = abs(t1 - t0)
            if dt_ > 30.0:
                continue
            if float(np.hypot(y1 - y0, x1 - x0)) > 1.3 * (R_half / 63.8) * dt_ + 0.06 * R_half:
                continue
            if best_ is None or dt_ < best_[0]:
                best_ = (dt_, rl_)
        return None if best_ is None else best_[1]
    # HOW FAR A FRAME CAN MOVE INSIDE AN EXPOSURE (2026-12-05): the
    # largest frame shift of the exposures whose frames were placed by their
    # own Moons (full-res px), one entry per exposure; see _shift_of
    _moved_moon = []
    _rot_bench = _rotm.bench_rate() if not _sub else None
    _rot_t0 = min(_pfm_t) if _pfm_t else None
    if _rot_bench:
        progress.log(f"[odd] frames turned for a test: {_rot_bench:+.3f} deg per minute", None)
    for s in secs:
        files = tiers[s]
        lums, sats, bayers = {}, {}, {}
        raw_bayers = []
        _clipfull = {}
        # the frames of this tier are decoded in parallel (LibRaw releases
        # the GIL); the loop below then runs over the decoded frames in order
        from .parallel import tmap as _tmap
        _rfs = _tmap(open_frame, files)
        for p, rf in zip(files, _rfs):
            if color_info is None:
                from .raw import pick_wb
                _wb, _wbname = pick_wb(rf, wb_source)
                color_info = {"wb": _wb.tolist(),
                              "cam2rgb": rf.cam2rgb.tolist(),
                              "sat_level": rf.sat_level,
                              "shape": list(rf.shape)}
                stats["wb_source"] = str(wb_source)
                stats["wb_used"] = _wbname
                stats["wb_gains"] = [float(x) for x in _wb]
                _dwb = getattr(rf, "daylight_wb", np.ones(3, np.float32))
                progress.log(
                    f"white balance: {_wbname}, R {_wb[0]:.4f} B {_wb[2]:.4f} "
                    f"(daylight R {_dwb[0]:.4f} B {_dwb[2]:.4f})", None)
                progress.log(f"demosaic: "
                             f"{'VNG' if demosaic_method == 'vng' else 'Malvar-He-Cutler'}",
                             None)
                # FITS and TIFF have no white balance to give (see
                # neutralise_corona_colour). Recorded here because this is the
                # only place that still knows which reader produced the frame.
                stats["no_camera_wb"] = bool(
                    np.allclose(rf.daylight_wb, 1.0, atol=1e-6)
                    and np.allclose(rf.cam2rgb, np.eye(3), atol=1e-6))
                # WHERE THE PER-CHANNEL BLACK LEVEL COMES FROM.
                #
                # A camera raw carries `black_level_per_channel` and `raw.py`
                # subtracts it per Bayer position at load, with a comment on
                # why: a leftover per-channel offset gets multiplied by the
                # white-balance gain and lands on the outer corona, where the
                # signal is weakest. Measured residue after that, from the
                # per-channel check on three real raw brackets: 0.14, 0.26 and
                # 2.14 ADU. So on raw the metadata has already answered this
                # and refitting it from the data would replace a measurement
                # with an inference.
                #
                # FITS has no such header. `fits.py` re-mosaics a 3-plane cube
                # into a CFA, so each plane's own floor survives as a
                # per-Bayer-position offset and nothing downstream removes it.
                # On a FITS test set the three floors are 102.7, 116.2 and
                # 222.8 ADU against one shared scalar of 111.8 -- 107 ADU left
                # in blue, which is nothing against the inner corona and is
                # the entire signal in the outer field. That is the colour
                # cast that changes with radius.
                stats["fit_channel_floors"] = bool(stats["no_camera_wb"])
                # DID THE FILE REPORT A BLACK LEVEL, or did we default to zero?
                # LibRaw always reports one, so on a camera raw the metadata has
                # already answered it. A FITS usually does not -- and since
                # 0.23.3 fits.py no longer accepts the OFFSET card as one,
                # because there OFFSET is the sensor GAIN OFFSET SETTING and is
                # normally 0. The difference decides how far the shared pedestal
                # fit below may travel: a few ADU of residue after a known black
                # level, or a whole unknown one.
                stats["black_level_reported"] = bool(
                    getattr(rf, "black_level_reported", True))
                # A FITS MOSAIC WITH A PEDESTAL IS A RAW (0.32.1). The floors
                # above come from re-mosaicking a 3-plane cube, or from a file
                # that gives no black level at all. A 2-D CFA FITS whose header
                # reports PEDESTAL has answered the question the way LibRaw
                # does for a raw, and the fit then only finds something else:
                # on the sample dataset (binned from raws, per-site black
                # subtracted exactly) it subtracted R +36.6 G -43.4 B +6.8 ADU,
                # while the bias and dark frames of the same set sit within
                # 1.7 ADU of the pedestal at every Bayer site. Raws never fit
                # these floors; neither does this.
                if (stats["fit_channel_floors"] and stats["black_level_reported"]
                        and not str(getattr(rf, "pattern", "")).startswith("RGB")):
                    stats["fit_channel_floors"] = False
                if _black_meas is not None:
                    # measured above and taken off: what is left is a residue,
                    # as after a reported black level -- the pedestal fits keep
                    # their small range and the per-channel floors are not
                    # refitted from the ladder
                    stats["black_level_reported"] = True
                    stats["fit_channel_floors"] = False
                # Say out loud where the saturation level came from. Getting
                # this wrong is silent and catastrophic -- see RawFile: a body
                # that reports the 14-bit container ceiling rather than its
                # linearity limit put the threshold ABOVE the real clip and fed
                # the flat tops of blown highlights into the merge at full
                # weight. Now it is in the log of every run.
                _lm = getattr(rf, "linear_max", None)
                _ss = getattr(rf, "sat_source", "white_level")
                stats["sat_level"] = float(rf.sat_level)
                stats["sat_from_linear_max"] = _lm is not None
                stats["sat_source"] = _ss
                # Three sources, named apart. 0.22.36 printed "the reported
                # white level" on a run whose number had in fact come from the
                # observed maximum -- literally true, since that is where the
                # chain started, and wrong about the thing the line exists to
                # tell you.
                _sw = {
                    "linear_max":
                        f"sensor linearity limit ({_lm:.0f})"
                        if _lm is not None else "sensor linearity limit",
                    "observed":
                        "frame maximum (no usable linearity limit)",
                    "container":
                        "container range (not a raw file)",
                    # ... and the two a FITS frame can report (0.22.78). Both
                    # fell through to "the reported white level", which is not
                    # what happened and hid the one that is a guess.
                    "SATURATE keyword":
                        "FITS SATURATE keyword",
                }.get(_ss, ("FITS header " + _ss) if "plateau" in _ss
                      else (_ss if _ss.startswith("bit depth")
                            else "reported white level "
                                 "(no linearity limit)"))
                progress.log(
                    ("[odd] " if _ss == "observed" else "")
                    + f"saturation level {rf.sat_level:.0f} ADU above black, from "
                    + _sw, None)
            # THE OBSERVED CEILING FROM THE WHOLE BRACKET (TODO 0-c, 0.24).
            # color_info comes from the FIRST frame opened, the shortest
            # exposure -- the one least likely to reach saturation, so the
            # observed-ceiling cross-check in RawFile could never fire there.
            # A later frame whose own data sits above the reported ceiling
            # raises it for the run (it can only ever raise it).
            if (getattr(rf, "sat_source", "") == "observed"
                    and float(rf.sat_level) > float(color_info["sat_level"]) * 1.001):
                progress.log(f"[odd] saturation level raised to {rf.sat_level:.0f} ADU from "
                             f"{os.path.basename(p)} ({_exp_name(s)}): data above reported ceiling", None)
                color_info["sat_level"] = float(rf.sat_level)
                stats["sat_level"] = float(rf.sat_level)
                stats["sat_source"] = "observed (" + os.path.basename(p) + ")"
            raw_bayers.append((p, rf.bayer, rf.sat_level))
            del rf
        del _rfs
        # A flat from another body, another crop mode or another orientation is
        # not a flat for these frames. Checked against the frames of THIS tier,
        # so a bracket that changes size partway disables the flat with a
        # sentence instead of raising a broadcast error at the division.
        _lshape = raw_bayers[0][1].shape if raw_bayers else tuple(color_info["shape"])
        if flat_master is not None and flat_master.shape != tuple(_lshape):
            progress.log(f"[warn] flat correction disabled: master "
                         f"{flat_master.shape[1]}x{flat_master.shape[0]} px, "
                         f"{_exp_name(s)} frames {_lshape[1]}x{_lshape[0]} px", None)
            stats["flat"]["error"] = "flat/light frame size mismatch"
            flat_master = None
        stats["flat"]["applied"] = flat_master is not None
        # Same guard, same reason: a bias or dark from another body or another
        # crop mode is not one for these frames, and a sentence here beats a
        # broadcast error at the subtraction.
        for _nm, _arr in (("bias", bias_master), ("dark", dark_rate)):
            if _arr is not None and _arr.shape != tuple(_lshape):
                progress.log(f"[warn] {_nm} correction disabled: master "
                             f"{_arr.shape[1]}x{_arr.shape[0]} px, "
                             f"{_exp_name(s)} frames {_lshape[1]}x{_lshape[0]} px",
                             None)
                stats["calib"][f"{_nm}_error"] = f"{_nm}/light size mismatch"
                if _nm == "bias":
                    bias_master = None
                else:
                    dark_rate = None
        stats["calib"]["bias_applied"] = bias_master is not None
        if _black_meas is not None:
            stats["calib"]["black_measured"] = list(_black_meas)
        stats["calib"]["dark_applied"] = dark_rate is not None
        # sensor defects: map them once, on the shortest tier (darkest sky, so
        # real sky objects cannot be mistaken for hot pixels), then repair every
        # frame of every tier with it
        # THE DARK'S WARM PIXELS ARE NOT THE LIGHT FRAME'S DEFECTS, and this
        # census exists to say so rather than to replace anything.
        #
        # It was briefly the other way round -- the dark's map preferred, on
        # the reasoning that a dark sees a defect with no sky in the way. That
        # reasoning is wrong twice over, and the arithmetic is not close:
        #
        #  * At 1/500 s the worst photosite on the reference sensor, 122.9
        #    ADU/s, contributes 0.25 ADU. Dark current cannot make a
        #    detectable outlier in a 2 ms frame. So the pixels the light tier
        #    flags are NOT warm pixels -- they are offset or stuck-response
        #    defects, which is precisely the population that subtracting a
        #    dark does not fix.
        #  * A warm pixel, conversely, is already corrected: its own rate is
        #    subtracted per photosite. Replacing it with a neighbour median
        #    would discard real data to repair something already repaired.
        #
        # And there is no defect population in a real dark to threshold for.
        # The rate distribution is a continuum with a heavy tail -- p50 0.234,
        # p90 0.942, p99 1.862, p99.9 9.77, max 122.9 ADU/s -- so a cut at six
        # times the read noise takes 0.31% of the sensor, 138907 photosites,
        # and trips the implausibility guard. It was right to trip.
        # ONCE, not once per tier. This sits inside the per-tier loop, and
        # without the guard it printed fourteen identical lines and took
        # fourteen slots in the slowest-steps table -- where a log call is
        # credited with whatever ran before it, so it read as if counting warm
        # pixels cost two minutes. The flag also skips the .sum(), which is a
        # full pass over 44 megapixels, not just the print.
        if _calib_defects is not None and not _warm_logged:
            _warm_logged = True
            _nw = int(_calib_defects.sum())
            stats["warm_pixels"] = _nw
            progress.log(
                f"dark: {_nw} warm photosites ({100.0 * _nw / _calib_defects.size:.3f}%), "
                f"corrected by their own dark rate", None)
        if hot is None and despeckle:
            # ... but only if this tier can actually show a defect. A hot pixel
            # is a pixel far above its neighbours, and in a saturated frame
            # there is no "above": every photosite sits at the clip. One stray
            # overexposed file whose EXIF puts it at the short end becomes the
            # shortest tier, and the map built from it found ZERO defects on a
            # sensor with 434 -- silently turning off hot-pixel repair for the
            # whole run. Measured on a synthetic bracket: 434 -> 0. So a tier
            # that is mostly clipped is skipped and the next one is tried.
            _sf = float(np.mean([float((b >= sl).mean())
                                 for _, b, sl in raw_bayers[:4]]))
            if _sf > 0.5:
                progress.log(f"sensor defect map: {_exp_name(s)} tier {100 * _sf:.0f}% "
                             f"saturated, trying the next tier",
                             None)
            else:
                hot = hot_pixel_map([b for _, b, _ in raw_bayers[:4]],
                                    read_noise=_calib_read_noise)
                nhot = int(hot.sum()) if hot is not None else 0
                progress.log(f"[ok] sensor defect map: {nhot} hot/dead photosites "
                             f"({100.0 * nhot / max(hot.size, 1):.4f}%)"
                             + (f", threshold from bias read noise "
                                f"{min(_calib_read_noise):.2f}-{max(_calib_read_noise):.2f} ADU"
                                if _calib_read_noise else ""), None)
                # BOTH NUMBERS, because the bench cannot say which is right on
                # a given sensor. A synthetic tier makes the single-frame fit
                # read HIGH (pinning the intercept found 97 planted defects
                # against 80); this bracket made it read LOW enough to halve
                # the count. Same failure, opposite sign. Printing the two
                # side by side is the only thing that tells us which happened
                # here, and by how much.
                if _calib_read_noise:
                    _ff = getattr(hot_pixel_map.__globals__["_outlier_flags"],
                                  "last_fit_rn", None)
                    if _ff and all(np.isfinite(v) for v in _ff):
                        progress.log(
                            "  read noise: bias "
                            + "/".join(f"{v:.2f}" for v in _calib_read_noise)
                            + " ADU, single-frame fit " + "/".join(f"{v:.2f}" for v in _ff)
                            + " ADU", None)
                        stats["read_noise_fitted"] = [round(float(v), 3)
                                                      for v in _ff]
                        stats["read_noise_measured"] = [round(float(v), 3)
                                                        for v in _calib_read_noise]
                stats["hot_pixel_source"] = (
                    "shortest light tier, read noise from the bias"
                    if _calib_read_noise else "shortest light tier")
                if nhot > 0.002 * hot.size:  # implausible -> distrust and disable
                    progress.log("[warn] defect count implausibly high, repair skipped",
                                 None)
                    hot = np.zeros_like(hot)
                    nhot = 0
                stats["hot_pixels"] = nhot
        # PER-TIER CALIBRATION (2026-10-28): what this tier gets, said once
        # per tier, and how far the dark is scaled to reach it. Scaling down
        # is safe; scaling up multiplies the master's own noise too, so beyond
        # DARK_EXTRAP_MAX times the darks' exposure the tier gets the bias only.
        _dk_use = dark_rate is not None
        if bias_master is not None or dark_rate is not None:
            _dci = (stats["calib"].get("dark") or {}) if isinstance(stats.get("calib"), dict) else {}
            _dref = float(_dci.get("seconds_max") or _dci.get("seconds") or 0.0)
            _tn = _exp_name(s)
            if dark_rate is None:
                _msg = f"calibration {_tn}: bias only (no dark frames)"
            elif _dref <= 0:
                _msg = f"calibration {_tn}: bias + dark"
            else:
                _fx = float(s) / _dref
                _src = (f"fitted over {', '.join(f'{x:g}' for x in _dci.get('exposures', []))} s"
                        if _dci.get("fitted") else f"from {_dref:g} s")
                _bp = "bias + " if bias_master is not None else ""
                if _fx > _dark.DARK_EXTRAP_MAX:
                    _dk_use = False
                    _msg = (f"[warn] calibration {_tn}: "
                            + ("bias only" if bias_master is not None else "no dark")
                            + f" -- the dark ({_src}) would be scaled up {_fx:.1f}x, "
                            f"more than {_dark.DARK_EXTRAP_MAX:g}x")
                elif _fx > _dark.DARK_EXTRAP_WARN:
                    _msg = (f"[warn] calibration {_tn}: {_bp}dark scaled up {_fx:.1f}x "
                            f"({_src}) -- its noise is scaled with it")
                else:
                    _msg = (f"calibration {_tn}: {_bp}dark {_src} (x{_fx:.3g})"
                            + (" -- negligible at this exposure" if _fx < 0.01 else ""))
            progress.log(_msg, None)
            if isinstance(stats.get("calib"), dict):
                stats["calib"].setdefault("tiers", {})[_tn] = {
                    "bias": bias_master is not None, "dark": bool(_dk_use),
                    "dark_scale": (round(float(s) / _dref, 6) if (_dref > 0 and dark_rate is not None) else None)}
        for p, bay, sat_level in raw_bayers:
            if hot is not None:
                repair_hot(bay, hot)
            # The clipping test has to be made BEFORE the flat is divided out.
            # A vignetted corner is brightened by the correction, and a pixel
            # measured against the scalar saturation level afterwards would be
            # declared clipped at a fraction of the well it actually filled.
            h2, w2 = bay.shape[0] // 2, bay.shape[1] // 2
            b = bay[: h2 * 2, : w2 * 2].reshape(h2, 2, w2, 2)
            sats[p] = (b >= sat_level).any(axis=(1, 3))
            del b
            if _iso_on:
                # kept so a repaired hot photosite stops marking its block as
                # clipped (below); otherwise a saturated hot pixel would drop
                # its whole tier there and let the next tier's copy through
                _clipfull[p] = bay >= sat_level
            # Additive corrections, before the multiplicative one. `bias` is
            # the residue left after the black level the raw file reported
            # (raw.py already took that off per Bayer position); `rate` is dark
            # current in ADU per second, so it is scaled by THIS tier's
            # exposure. On the short tiers that term is a small fraction of an
            # ADU and does nothing; on the long ones it is the whole point.
            if bias_master is not None:
                bay -= bias_master
            if _dk_use:
                # the frame's own header time: with tiers by measured
                # brightness the tier key is a measured, not a stated, time
                bay -= dark_rate * np.float32(meta[p]["sec"] if (meta.get(p, {}).get("sec") or 0) > 0 else s)
        # LONG-EXPOSURE HOT PIXELS. The defect map above is built on the
        # shortest tier, where the sky is black -- and where a warm photosite
        # is still below the noise. In the long tiers it is not: on the
        # reference test set some 250 single photosites per 1.6 s frame stood clear
        # of their neighbours after that map, and once the frames are aligned
        # on the corona (which drifts on the sensor) each one became a pair
        # of white specks 7 px apart that partial convolution then enlarged.
        # Each frame is tested on its own for single-photosite outliers (raw
        # isolated_hot: above all four same-colour neighbours, nothing in the
        # eight adjacent photosites, so a star -- spread over several
        # photosites of every colour -- never qualifies). A hit is repaired
        # only when it is PERSISTENT: flagged in another frame of this tier at
        # the same photosite, or in any earlier frame. A defect sits still on
        # the sensor; noise does not repeat at the same photosite. A hit of
        # _ISO_STRONG sigma or more is repaired even when it is seen once: that
        # is a cosmic ray or a flickering photosite, never noise. One test
        # set (one frame per tier) had one in the 1 s frame, 9 R out,
        # left as a white speck by the persistence rule alone; on the long
        # tiers of the reference test set such hits number 0-1 per frame, all
        # beyond 3.8 R.
        if _iso_on and raw_bayers:
            try:
                def _iso_one(_rb):
                    _inf = {}
                    _m = isolated_hot(_rb[1], float(_rb[2]),
                                      read_noise=_calib_read_noise, info=_inf)
                    _st = np.zeros(_m.shape, bool)
                    if _inf.get("cand"):
                        _k = _inf["keep"] & (_inf["z"] >= _ISO_STRONG)
                        _st[_inf["yx"][_k, 0], _inf["yx"][_k, 1]] = True
                    return _m, _st
                from .parallel import tmap as _tmap2
                _im, _strong = [], []
                for _m, _st in _tmap2(_iso_one, raw_bayers):   # one frame per thread
                    _im.append(_m)
                    _strong.append(_st)
                _shp = _im[0].shape
                if all(m.shape == _shp for m in _im):
                    _cnt = np.zeros(_shp, np.uint8)
                    for m in _im:
                        _cnt += m
                    if _iso_seen is None or _iso_seen.shape != _shp:
                        _iso_seen = np.zeros(_shp, bool)
                    _rep = []
                    for (p, bay, _sl), m, _st in zip(raw_bayers, _im, _strong):
                        mm = m & ((_cnt >= 2) | _iso_seen | _st)
                        repair_at(bay, mm)
                        _rep.append(int(mm.sum()))
                        _cf = _clipfull.get(p)
                        if _cf is not None and mm.any():
                            _ry, _rx = np.nonzero(mm & _cf)
                            if len(_ry):
                                _cf[_ry, _rx] = False
                                _by, _bx = _ry // 2, _rx // 2
                                _ok = (_by < sats[p].shape[0]) & (_bx < sats[p].shape[1])
                                _by, _bx = _by[_ok], _bx[_ok]
                                sats[p][_by, _bx] = (_cf[2 * _by, 2 * _bx] | _cf[2 * _by + 1, 2 * _bx]
                                                     | _cf[2 * _by, 2 * _bx + 1]
                                                     | _cf[2 * _by + 1, 2 * _bx + 1])
                    _iso_seen |= _cnt > 0
                    _iso_tot["repaired"] += sum(_rep)
                    _iso_tot["frames"] += len(_rep)
                    progress.log(f"long-exposure hot pixels, {_exp_name(s)}: "
                                 f"{'/'.join(str(v) for v in _rep)} photosites repaired "
                                 f"(single photosite, seen in more than one frame "
                                 f"or {_ISO_STRONG:.0f} sigma)", None)
                    stats["hot_pixels_long"] = dict(_iso_tot, positions=int(_iso_seen.sum()))
                del _im
            except Exception as e:      # never let a repair stop a stack
                progress.log(f"[warn] long-exposure hot-pixel test skipped on "
                             f"{_exp_name(s)}: {e}", None)
        _clipfull = {}
        for p, bay, sat_level in raw_bayers:
            if flat_master is not None:
                bay /= flat_master
            if _apfix:
                _fa = round(_fnum[p], 1) if _fnum.get(p) else None
                if _fa in _apfix:
                    _key = (_fa, bay.shape)
                    if _key not in _apmap:
                        _c0, _c1, _c2 = _apfix[_fa]
                        _hh, _ww = bay.shape
                        _r2 = (((np.arange(_hh, dtype=np.float32) - (_hh - 1) / 2.0) ** 2)[:, None]
                               + ((np.arange(_ww, dtype=np.float32) - (_ww - 1) / 2.0) ** 2)[None, :]) \
                            / np.float32((0.5 * np.hypot(_hh, _ww)) ** 2)
                        _apmap[_key] = (np.float32(_c0) / (np.float32(_c0) + np.float32(_c1) * _r2
                                                         + np.float32(_c2) * _r2 * _r2)).astype(np.float32)
                        del _r2
                    bay *= _apmap[_key]
            if _rot_bench and _rot_t0 is not None and _pfm_ep.get(p) is not None:
                # bench only: the frame turned about its centre as an alt-az
                # mount would turn it, by its clock time
                _bt = np.radians(_rot_bench / 60.0 * (_pfm_ep[p] - _rot_t0))
                _bh, _bw = bay.shape
                bay = _rotm.rotate_bayer(bay, -_bt, _bh / 2.0, _bw / 2.0)
                sats[p] = _rotm.rotate(sats[p].astype(np.float32), -_bt, _bh / 4.0 - 0.25,
                                       _bw / 4.0 - 0.25, order=0, mode="nearest") > 0.5
            lums[p] = half_luma(bay)
            bayers[p] = bay
        del raw_bayers
        # quality
        scores = {}
        centers = {}
        _radii = {}
        for p in files:
            _d = find_disc(lums[p])
            if _d is not None:
                cy, cx = _d[0], _d[1]
                _radii[p] = float(_d[2])
            else:
                cy, cx = find_center(lums[p])
            crop, y0, x0 = crop_around(lums[p], cy, cx,
                                       _intra_window(lums[p].shape, _radii.get(p)))
            scrop = sats[p][y0:y0 + crop.shape[0], x0:x0 + crop.shape[1]]
            scores[p] = sharpness(crop, scrop)
            centers[p] = (cy, cx)
        # ONE DISC PER TIER (0.32.0). Every frame of a tier shows the same Moon at
        # the same size. find_disc seeds from the brightest pixels; with the Moon
        # filling most of the frame and one limb brighter (frames near a
        # contact), it can settle on a smaller circle: R 410-490 instead of 630
        # half-res on a test set, the centre 200 px off. A frame whose radius
        # disagrees with the others is refitted on the limb from their disc.
        _fix = _disc_consensus(lums, _radii, centers, files, _set_discs)
        if _fix:
            progress.log(f"{_exp_name(s)}: disc refitted on {len(_fix)} frame(s) whose first "
                         f"estimate did not match the other frames' disc", None)
        # --- drop frames that are not totality ---
        #
        # A partial-phase or diamond-ring frame is a different scene: the
        # photosphere is visible and saturates over a large area, where a
        # totality frame at the same shutter speed saturates only on the
        # chromosphere and prominences, if at all. That crescent is then the
        # brightest thing in the frame, so find_center locks onto it instead of
        # the disc, and every geometry measurement downstream inherits the
        # error -- a lunar radius that came out 857 px instead of 451, a disc
        # mask twice the right size, and a merge containing two scenes.
        #
        # Saturated AREA separates them cleanly and needs no threshold tuned to
        # a camera: it is judged against the other frames of the same tier,
        # which were shot seconds apart at the same exposure.
        _sf = {p: float(sats[p].mean()) for p in files}
        _med = float(np.median(list(_sf.values())))
        _lim = max(3.0 * _med, _med + 0.002)
        _drop = [p for p in files if _sf[p] > _lim]
        for p in [q for q in _drop if q in _forced]:
            progress.log(f"{_exp_name(s)}: {os.path.basename(p)} kept, forced in by you "
                         f"({100 * _sf[p]:.2f}% saturated vs {100 * _med:.2f}% tier median)", None)
        _drop = [p for p in _drop if p not in _forced]
        if _drop and len(_drop) < len(files):
            for p in _drop:
                progress.log(f"[warn] {_exp_name(s)}: {os.path.basename(p)} dropped, "
                             f"{100 * _sf[p]:.2f}% saturated vs {100 * _med:.2f}% tier median", None)
            files = [p for p in files if p not in _drop]
            for p in _drop:
                scores.pop(p, None); centers.pop(p, None)
        elif _drop:
            progress.log(f"[warn] {_exp_name(s)}: every frame looks like partial phase "
                         f"({100 * _med:.2f}% saturated), kept, geometry unreliable", None)

        ranked = sorted(scores, key=scores.get, reverse=True)
        best = ranked[0]
        # REFERENCE FRAMES FROM THE SAME MOMENT (2026-11-27). Each exposure is
        # stacked onto its sharpest frame. Without tracking the picture drifts
        # across the sensor (a 120 mm test set: about 1 px/s half-res), and
        # the sharpest frames of two exposures can lie minutes apart: 3.5 min
        # there, the stacks more than 400 px (three Moon radii) from each
        # other, where the links between the exposures failed (0 of 3 on the
        # corona alone, 5 px network residual). The first exposure's reference
        # frame sets the moment; a later exposure whose sharpest frame would
        # lie more than half a Moon radius of drift from it takes its
        # sharpest frame within that distance instead. With tracking the
        # drift is small and nothing changes.
        try:
            _te = {q: _pfm_ep.get(q) for q in ranked}
            _tq = [q for q in ranked if _te[q] is not None]
            if _ref_anchor is None:
                if len(_tq) >= 3 and _te.get(best) is not None and _radii:
                    _ta = np.array([_te[q] for q in _tq], float)
                    if np.ptp(_ta) > 0:
                        _ly, _ = _robust_line(_ta - _ta.mean(), np.array([centers[q][0] for q in _tq], float))
                        _lx, _ = _robust_line(_ta - _ta.mean(), np.array([centers[q][1] for q in _tq], float))
                        _ref_anchor = {"t": float(_te[best]), "v": float(np.hypot(_ly[0], _lx[0])),
                                       "R": float(np.median(list(_radii.values()))), "sec": s}
            elif (_te.get(best) is not None and best not in _forced
                  and _ref_anchor["v"] * abs(_te[best] - _ref_anchor["t"]) > 0.5 * _ref_anchor["R"]):
                _tl = 0.5 * _ref_anchor["R"] / max(_ref_anchor["v"], 1e-9)
                _near = [q for q in ranked if _te[q] is not None and abs(_te[q] - _ref_anchor["t"]) <= _tl]
                _nb = _near[0] if _near else min(_tq, key=lambda q: abs(_te[q] - _ref_anchor["t"]))
                if _nb != best:
                    progress.log(
                        f"{_exp_name(s)}: reference frame {os.path.basename(_nb)} taken near the "
                        f"{_exp_name(_ref_anchor['sec'])} exposure's in time ({abs(_te[_nb] - _ref_anchor['t']):.0f} s "
                        f"from it; the sharpest, {os.path.basename(best)}, lies "
                        f"{abs(_te[best] - _ref_anchor['t']):.0f} s away, about "
                        f"{2 * _ref_anchor['v'] * abs(_te[best] - _ref_anchor['t']):.0f} px of drift)", None)
                    best = _nb
        except Exception as _e:
            progress.log(f"[warn] {_exp_name(s)}: reference frame near the first exposure's not chosen ({_e})", None)
        if frames == "best":
            use = [best]
        elif frames == "best50":
            use = ranked[:max(1, (len(ranked) + 1) // 2)]
            if best not in use:
                use = [best] + use
        else:
            use = ranked
        use = use + [q for q in ranked if q in _forced and q not in use]
        sc = [scores[q] for q in ranked]
        quality[s] = {"scores": {os.path.basename(k): v for k, v in scores.items()},
                      "best": os.path.basename(best),
                      "used": [os.path.basename(q) for q in use],
                      "spread": float(sc[0] / max(sc[-1], 1e-9))}
        if any(q in _forced for q in files):
            quality[s]["forced"] = sorted(os.path.basename(q) for q in files if q in _forced)
        # intra-tier align to best (half-res), stack half & full-res bayer (even shifts)
        # Crop each frame around ITS OWN disc, not around the best frame's.
        #
        # The window used to be fixed at the best frame's centre and reused for
        # every frame in the tier. A frame that moved between captures then sat
        # off-centre inside it, under a Hanning taper that fades the edges to
        # nothing -- so the correlation weakened with offset and finally failed,
        # silently, blurring the tier average. find_center already knows where
        # each frame's disc is; using it makes the residual offset a few px no
        # matter how far the frame jumped, which is what phase correlation is
        # good at. The coarse part comes from the centres, the fine part from
        # the correlation, and the two are simply added.
        cy, cx = centers[best]
        _rt = [_radii[q] for q in use if q in _radii]
        _rt = float(np.median(_rt)) if _rt else None
        _sz = _intra_window(lums[best].shape, _rt)
        # how far a frame's corona can sit from where its own disc says: the
        # Moon's motion against the Sun over the tier's time span, plus slack
        # for the disc measurement (see _intra_guard)
        _tsp = [_pfm_ep.get(q) for q in use]
        _tsp = [t for t in _tsp if t is not None]
        _tsp = (max(_tsp) - min(_tsp)) if len(_tsp) >= 2 else 0.0
        _glim = _intra_guard_limit(_rt, _tsp, _sz)
        _guarded = []
        _far = []
        ref_crop, y0, x0 = crop_around(lums[best], cy, cx, _sz)
        acc_h = lums[best].copy()
        acc_b = bayers[best].copy()
        sat_u = sats[best].copy()
        # KEPT ALIGNED COPIES, only when the combine needs them all at once.
        _clip_h = [acc_h.copy()] if _clip_stack else None
        _clip_b = [acc_b.copy()] if _clip_stack else None
        _intra = []
        _intra_res = []
        _lock = {"corona": 0, "moon": 0, "kept": 0}
        _edge.setdefault(s, [0.0, 0.0, 0.0, 0.0])
        # Same rule as the cross-tier window: leave it alone unless the frames
        # genuinely move too far for it. Within a tier the exposure is constant,
        # so find_center is at least CONSISTENT here even though it is not a
        # disc locator -- it drifts with exposure, and there is no exposure
        # change inside a tier.
        _fdev = max((np.hypot(centers[p][0] - cy, centers[p][1] - cx)
                     for p in use), default=0.0)
        _fpc = _fdev > 0.15 * _sz

        def _shift_of(p):
            if _keep_reg:
                return 0.0, 0.0, "kept"
            if _fpc:
                crop, yp, xp = crop_around(lums[p], centers[p][0], centers[p][1], _sz)
                crop = crop[:ref_crop.shape[0], :ref_crop.shape[1]]
            else:
                crop = lums[p][y0:y0 + ref_crop.shape[0], x0:x0 + ref_crop.shape[1]]
                yp, xp = y0, x0
            _sref = sats[best][y0:y0 + ref_crop.shape[0], x0:x0 + ref_crop.shape[1]]
            _smov = sats[p][yp:yp + ref_crop.shape[0], xp:xp + ref_crop.shape[1]]
            (dy, dx), err, _mode = corona_shift(ref_crop, crop, _sref, _smov,
                                                lock=_intra_lock)
            # put the coarse re-centring back in
            dy, dx = dy + y0 - yp, dx + x0 - xp
            # PLAUSIBILITY GUARD (0.32.0). The corona can only sit as far from
            # where the frame's own disc puts it as the Moon moves against the
            # Sun in the tier's time span. A correlation far outside that has
            # locked on nothing: on a test set with the Moon filling most of
            # the frame, two frames came back 425 px off while their discs
            # agreed to 22 px, and were stacked there -- several Moons. Such a
            # frame is placed on the lunar edge instead, then on the disc.
            _ey, _ex = cy - centers[p][0], cx - centers[p][1]
            # only where both discs are trustworthy: each frame's radius within
            # 2 % of the tier's (a disc found on something else must not
            # overrule the corona)
            _trust = (_rt is not None and _radii.get(p) is not None and _radii.get(best) is not None
                      and abs(_radii[p] - _rt) <= 0.02 * _rt and abs(_radii[best] - _rt) <= 0.02 * _rt)
            if _trust and _glim is not None and np.hypot(dy - _ey, dx - _ex) > _glim:
                _bad = float(np.hypot(dy - _ey, dx - _ex))
                (my, mx), _e2 = pc_shift(ref_crop, crop)
                my, mx = my + y0 - yp, mx + x0 - xp
                if np.hypot(my - _ey, mx - _ex) <= _glim:
                    dy, dx = my, mx
                else:
                    dy, dx = _ey, _ex
                _guarded.append((os.path.basename(p), 2 * _bad))
                return dy, dx, "moon"
            # BEYOND WHAT THE OTHER EXPOSURES MOVED (2026-12-05). A long
            # frame without a Moon fit can lock on nothing: on a tripod test set
            # one 2 s ISO 800 frame came out 1182 px from its reference and one
            # 2 s ISO 400 frame 244 px, where every frame placed by its Moon
            # moved at most 164 px over the whole shoot. With three exposures or
            # more placed by their Moons, a frame moving more than 1.25 x their
            # largest shift + 20 px is placed where its own disc (or brightness
            # centre) puts it. A tracked set, whose frames hardly move, never
            # reaches this in its exposures: they move as little as the others.
            if len(_moved_moon) >= 3 and not _keep_reg:
                _lim = 1.25 * max(_moved_moon) + 20.0
                if 2.0 * float(np.hypot(dy, dx)) > _lim:
                    _far.append((os.path.basename(p), 2.0 * float(np.hypot(dy, dx)),
                                 2.0 * float(np.hypot(_ey, _ex)), _lim))
                    if 2.0 * float(np.hypot(_ey, _ex)) <= _lim:
                        return _ey, _ex, "moon"
            return dy, dx, _mode

        # FRAME BRIGHTNESS (transparency), 0.24. Haze or thin cloud passing,
        # extinction changing with a low Sun, a bracket cycled across totality:
        # one frame of a tier can come out dimmer than the others, and the
        # tier-to-tier solve only sees the tier's average. Every frame is
        # measured on the bright, unclipped corona of the reference (its 60th-
        # 99th percentile there) after alignment, against the tier's MEDIAN
        # frame -- not the sharpness reference, which a dimmed frame can itself
        # become -- corrected, and reported. A frame more than 15 % off the
        # median is left out while at least two others remain: that is cloud,
        # and cloud scatters as well as dims.
        _fg_on = os.environ.get("ECLIPSEFORGE_NO_FRAMEGAIN", "") in ("", "0")
        _shifts, _gain, _drop, _shifted = {}, {}, set(), {}
        _pfm = None
        _mf_n = [0, 0]
        _stop_tier = None
        if _pfm_on and len(use) >= 2:
            try:
                _mfit = {p: _frame_moon_fit(lums[p]) for p in use}
                _bm = _mfit.get(best)
                for p in use:
                    if p == best or p in _shifts:
                        continue
                    _sh_mf = None
                    if _bm is not None and _mfit.get(p) is not None and not _keep_reg:
                        # same windows as _shift_of
                        if _fpc:
                            _c2, _yp, _xp = crop_around(lums[p], centers[p][0], centers[p][1], _sz)
                            _c2 = _c2[:ref_crop.shape[0], :ref_crop.shape[1]]
                        else:
                            _yp, _xp = y0, x0
                            _c2 = lums[p][y0:y0 + ref_crop.shape[0], x0:x0 + ref_crop.shape[1]]
                        if _c2.shape == ref_crop.shape:
                            _r = corona_shift_moonfree(
                                ref_crop, _c2,
                                sats[best][y0:y0 + ref_crop.shape[0], x0:x0 + ref_crop.shape[1]],
                                sats[p][_yp:_yp + ref_crop.shape[0], _xp:_xp + ref_crop.shape[1]],
                                (_bm[0] - y0, _bm[1] - x0),
                                (_mfit[p][0] - _yp, _mfit[p][1] - _xp), _bm[2])
                            if _r is not None:
                                _sh_mf = (_r[0] + y0 - _yp, _r[1] + x0 - _xp, "corona")
                    if _sh_mf is None:
                        _shifts[p] = _shift_of(p)
                        _mf_n[1] += 1
                    else:
                        _shifts[p] = _sh_mf
                        _mf_n[0] += 1
                if _mf_n[1]:
                    progress.log(f"{_exp_name(s)}: {_mf_n[1]} of {sum(_mf_n)} frames had too little "
                                 f"corona clear of the Moons, aligned the usual way", None)
                _pfm, _why = _frame_moon_track(_mfit, use, best, _shifts, _pfm_ep,
                                               strict=_pfm_v is None)
                if _pfm is None:
                    progress.log(f"{_exp_name(s)}: Moon not placed per frame ({_why})", None)
                else:
                    # THE CORONA IS PLACED FROM THE MOON (the lunar track). In
                    # corona coordinates the Moon moves on a straight line at
                    # one rate -- orbital motion, it cannot jitter -- and each
                    # frame's Moon is measured to ~0.1 px on its limb. So once
                    # the rate is known, a frame's corona shift follows from its
                    # own Moon: shift = rate x (t - t_ref frame) - (Moon - ref
                    # Moon). The correlations above serve only to measure the
                    # rate, all frames of the tier together; one bad
                    # correlation can tug the line but no longer misplaces its
                    # own frame. Mount drift, wind, periodic error move Moon
                    # and corona together and are taken out by the Moon fit.
                    _vy, _vx = float(_pfm["ly"][0]), float(_pfm["lx"][0])
                    _pfm["own_v"] = (_vy, _vx)
                    if _pfm_v is not None:
                        _vy, _vx = _pfm_v
                    _mb = _mfit.get(best)
                    if _mb is not None:
                        _tb = _pfm_ep[best]
                        _dmax = 0.0
                        for p in use:
                            if p == best or _mfit.get(p) is None or p not in _shifts:
                                continue
                            _dt = _pfm_ep[p] - _tb
                            _ny = _vy * _dt - (_mfit[p][0] - _mb[0])
                            _nx = _vx * _dt - (_mfit[p][1] - _mb[1])
                            _dmax = max(_dmax, float(np.hypot(_ny - _shifts[p][0], _nx - _shifts[p][1])))
                            _shifts[p] = (_ny, _nx, _shifts[p][2])
                        _pfm["c"] = {p: (_mb[0] + _vy * (_pfm_ep[p] - _tb),
                                         _mb[1] + _vx * (_pfm_ep[p] - _tb)) for p in use}
                        _pfm["ty"] = _mb[0] + _vy * (_pfm_tref - _tb)
                        _pfm["tx"] = _mb[1] + _vx * (_pfm_tref - _tb)
                        _pfm["track_dmax"] = _dmax
                    else:
                        _pfm["ty"] = float(np.polyval(_pfm["ly"], _pfm_tref))
                        _pfm["tx"] = float(np.polyval(_pfm["lx"], _pfm_tref))
                        _pfm["c"] = {p: (float(np.polyval(_pfm["ly"], _pfm_ep[p])),
                                         float(np.polyval(_pfm["lx"], _pfm_ep[p]))) for p in use}
                    _pfm["m"] = max(4.0, 0.02 * _pfm["R"])
                    _cc = list(_pfm["c"].values())
                    _mv = max(float(np.hypot(a[0] - b[0], a[1] - b[1])) for a in _cc for b in _cc)
                    _pfm["move"] = _mv
                    if _mv < 1.0:
                        # nothing moved: the plain mean is the same
                        progress.log(f"{_exp_name(s)}: Moon within {2 * _mv:.1f} px across the tier "
                                     f"(rate {2 * _pfm['rate']:.3f} px/s), plain mean", None)
                        _pfm = None
                    elif _mv > _pfm_move_limit(_pfm, use, _pfm_ep):
                        # IMPOSSIBLE MOTION: STOP (2026-11-14). The Moon can only move as
                        # fast as it moves against the Sun. Far more than that within one
                        # tier means the tier's frames do not show one scene -- on a test
                        # set, Tiers "By measured brightness" (left on from another
                        # folder) had put frames of two brackets into one tier, and the
                        # run carried on to a doubled Moon and corona with only a log
                        # line to show for it.
                        _stop_tier = (s, 2 * _mv, 2 * _pfm_move_limit(_pfm, use, _pfm_ep))
                        _pfm = None
                    else:
                        _pfm_tiers[s] = {"move_px": round(2 * _mv, 1),
                                         "rate_px_s": round(2 * _pfm["rate"], 3),
                                         "own_vy_vx_px_s": [round(2 * float(_pfm["ly"][0]), 3),
                                                            round(2 * float(_pfm["lx"][0]), 3)],
                                         "rms_px": round(2 * _pfm["rms"], 2),
                                         "track_change_px": round(2 * _pfm.get("track_dmax", 0.0), 2),
                                         "R_px": round(2 * _pfm["R"], 1),
                                         "n": len(_pfm["pts"])}
                        progress.log(f"{_exp_name(s)}: Moon moves {2 * _mv:.0f} px against the corona "
                                     f"across the tier (this tier alone: {2 * _pfm['rate']:.3f} px/s, "
                                     f"{2 * _pfm['rms']:.1f} px about the line); frames placed on "
                                     f"the lunar track (moved up to {2 * _pfm.get('track_dmax', 0.0):.1f} px "
                                     f"from their own correlation), limb zone taken from the "
                                     f"frames where it was uncovered", None)
            except Exception as _e:
                progress.log(f"[warn] {_exp_name(s)}: per-frame Moon skipped ({_e})", None)
                _pfm = None
            if _stop_tier is not None:
                raise RunStopped(_stop_message(*_stop_tier, tier_mode=tier_mode))
        if _fg_on and len(use) >= 2:
            _ref_l = lums[best]
            _ref_ok = ~sats[best]
            if _pfm is not None:
                # transparency only: nothing the Moon covers in ANY frame
                _mg = max(12.0, 0.05 * _pfm["R"])
                _H, _W = _ref_ok.shape
                _yy, _xx = np.ogrid[0:_H, 0:_W]
                for _c in _pfm["c"].values():
                    _ref_ok &= ((_yy - _c[0]) ** 2 + (_xx - _c[1]) ** 2) > (_pfm["R"] + _mg) ** 2
                del _yy, _xx
            if _ref_ok.sum() > 1000:
                # THE SELECTION MUST BE SYMMETRIC (audit 2026-10-10). Pixels were
                # chosen where the REFERENCE lay in its own 60-99th percentile;
                # on a noise-dominated short tier that picks the reference's
                # upward noise, every sibling then reads low, the reference
                # reads high (+15 % at 1/100 s, +31 % simulated at peak/sigma 3)
                # and was dropped as "cloud" on the two shortest tiers of the reference
                # set -- the sharpest frame each time, since the reference is
                # the sharpest by construction. Now: pixels where the SMOOTHED
                # MEAN of both frames carries signal (above the frame's own
                # noise floor and its 60th percentile), the gain as a
                # signal-weighted ratio of sums. Unbiased on identical noisy
                # frames (1.000 at every SNR), exact on a true 10 % difference.
                _hp = _ref_l - ndimage.uniform_filter(_ref_l, 3)
                _sig = 1.4826 * float(np.median(np.abs(_hp[_ref_ok]))) + 1e-9
                del _hp
                _kk = {best: 1.0}
                _nok = {}
                for p in use:
                    if p == best:
                        continue
                    if p not in _shifts:
                        _shifts[p] = _shift_of(p)
                    _dy, _dx = _shifts[p][0], _shifts[p][1]
                    _sh = ndimage.shift(lums[p], (_dy, _dx), order=3, mode="nearest")
                    _shifted[p] = _sh            # reused by the stacking loop below
                    _m = _pgauss(0.5 * (_sh + _ref_l), 3.0)
                    _thr = max(float(np.percentile(_m[_ref_ok], 60)), 5.0 * _sig)
                    _ok = (_ref_ok & (_m > _thr)
                           & ~(ndimage.shift(sats[p].astype(np.float32), (_dy, _dx), order=0,
                                             mode="nearest") > 0.5))
                    _nok[p] = int(_ok.sum())
                    if _nok[p] >= 20000:
                        _w = _m[_ok]
                        _den = float(np.sum(_w * _ref_l[_ok]))
                        _kk[p] = float(np.sum(_w * _sh[_ok]) / _den) if _den > 0 else 1.0
                    else:
                        _kk[p] = 1.0
                    del _m, _ok
                _med = float(np.median(list(_kk.values())))
                _gain = {p: _kk[p] / _med for p in _kk}
                for p in sorted(_gain, key=lambda q: -abs(np.log(_gain[q]))):
                    # a frame is left out only on a measurement with enough
                    # signal pixels behind it (never the reference: its gain
                    # is the median's complement, not a measurement of its own)
                    if (p in _forced and p != best and _nok.get(p, 0) >= 50000
                            and abs(np.log(_gain[p])) > np.log(1.15)):
                        progress.log(f"{_exp_name(s)}: {os.path.basename(p)} "
                                     f"{100 * (_gain[p] - 1):+.0f}% brightness vs tier median, "
                                     f"kept, forced in by you (brightness corrected)", None)
                        continue
                    if (p != best and _nok.get(p, 0) >= 50000
                            and abs(np.log(_gain[p])) > np.log(1.15) and len(use) - len(_drop) - 1 >= 2):
                        _drop.add(p)
                        progress.log(f"[warn] {_exp_name(s)}: {os.path.basename(p)} "
                                     f"{100 * (_gain[p] - 1):+.0f}% brightness vs tier median "
                                     f"({'darker' if _gain[p] < 1 else 'brighter'} frame, cause not known: "
                                     f"cloud, haze, dew, a mistimed exposure...), left out", None)
                _vals = [g for q, g in _gain.items() if q not in _drop]
                _spr = 100 * (max(_vals) / min(_vals) - 1) if _vals else 0.0
                quality[s]["frame_gain"] = {os.path.basename(q): (None if q in _drop else round(g, 4))
                                            for q, g in _gain.items()}
                if _drop:
                    # what a left-out frame measured, for the timeline's tooltip
                    quality[s]["frame_gain_left_out"] = {os.path.basename(q): round(_gain[q], 4)
                                                         for q in _drop if q in _gain}
                if _spr > 1.0:
                    progress.log(f"{_exp_name(s)}: frame brightness spread {_spr:.1f}%, "
                                 f"corrected per frame", None)
        # FRAME ROTATION WITHIN THE TIER (2026-11-25). Only where the tier
        # spans enough time for a turn to matter at all (a burst of 0.3 s
        # cannot turn by anything); measured against the reference frame on
        # the corona, fitted as one rate through the clock times, applied only
        # when rotation.decide() says it is there. Otherwise nothing changes.
        _rot_p = {}
        _cov_on = False     # re-pointed camera: each frame counts only where it has real data
        _rcy, _rcx = centers[best]
        for q_ in files:    # where each frame's Moon lay, and when (for _roll_like)
            if q_ in centers and _pfm_ep.get(q_) is not None:
                _fpos[q_] = (_pfm_ep[q_], centers[q_][0], centers[q_][1])
        if _rot_on and len(use) >= 2 and not _keep_reg and _rt:
            try:
                _tb_ = _pfm_ep.get(best)
                _rot_tbest[s] = _tb_
                _dts = {p: (_pfm_ep[p] - _tb_) for p in use
                        if p != best and p not in _drop and _pfm_ep.get(p) is not None and _tb_ is not None}
                _need = [p for p in use if p != best and p not in _drop]
                if _dts and len(_dts) == len(_need):
                    _span = max(abs(v) for v in _dts.values())
                    if math.radians(_rotm.RATE_MAX_DEG_MIN / 60.0) * _span * 2 * _rt >= _rotm.ROT_MIN_LIMB_PX:
                        _okb, _ = _rotm.valid_mask(lums[best], sats[best], _rcy, _rcx, _rt)
                        _rows, _rows_p, _rshift = [], [], {}
                        for p in _need:
                            if p not in _shifts:
                                _shifts[p] = _shift_of(p)
                            _dy, _dx = _shifts[p][0], _shifts[p][1]
                            _mv = _shifted.get(p)
                            if _mv is None:
                                _mv = ndimage.shift(lums[p], (_dy, _dx), order=3, mode="nearest")
                                _shifted[p] = _mv
                            _sm = ndimage.shift(sats[p].astype(np.float32), (_dy, _dx), order=0,
                                                mode="nearest") > 0.5
                            _okm, _ = _rotm.valid_mask(_mv, _sm, _rcy, _rcx, _rt)
                            _r = _rotm.measure(lums[best], _mv, _okb, _okm, _rcy, _rcx, _rt)
                            if _r is not None:
                                _rows.append((_dts[p], _r["theta"], _r["err"]))
                                _rows_p.append((p, _dts[p], _r["theta"], _r["err"]))
                                _rshift[p] = (_r.get("ty", 0.0), _r.get("tx", 0.0))
                        # A CAMERA RE-POINTED BY HAND (2026-12-05): its
                        # frames lie off a straight drift line, and its roll
                        # changes in steps with the pointing. Such an exposure
                        # may turn its frames one by one (rotation.frame_turns);
                        # an exposure of two frames goes by what the exposures
                        # before it showed.
                        _rpx = _rotm.repoint_px([(0.0, 0.0, 0.0)] + [(_dts[p], _shifts[p][0], _shifts[p][1])
                                                                     for p in _need])
                        if _rpx is not None:
                            _rep_here = 2.0 * _rpx > _rotm.REPOINT_FRAC * 2.0 * max(lums[best].shape)
                            if _rep_here:
                                _repointed.add(s)
                        else:
                            _rep_here = bool(_repointed)
                        _fit = _rotm.fit_rate(_rows)
                        _ft, _ftwhy, _nlent = None, "", 0
                        if _rep_here:
                            # THE ROLL OF A POINTING IS ONE (2026-12-05): a frame whose
                            # own turn cannot be measured (a long exposure, its corona
                            # clipped: 0.2-0.6 deg of error where 0.03 is needed) takes the
                            # roll of the frame shot closest in time in the same pointing,
                            # from an exposure already stacked (_roll, _roll_like). Two
                            # stars showed the roll constant to 0.02 deg within a pointing.
                            _rb_ = 0.0 if not _roll else _roll_like(best, _rt)
                            _meas = {q_: (th_, er_) for q_, _d2, th_, er_ in _rows_p
                                     if er_ <= math.radians(_ROT_LINK_ERR_MAX_DEG)}
                            if _rb_ is None:
                                # the reference frame stands alone in its pointing: its roll
                                # through this exposure's own frames whose pointing is known
                                _via = [_roll_like(q_, _rt) + _meas[q_][0] for q_ in _meas
                                        if _roll_like(q_, _rt) is not None]
                                if _via:
                                    _rb_ = float(np.median(_via))
                            # a frame's own turn against the roll of its pointing, where
                            # that is known: a clipped 1/2 s frame read +2.64 deg with a
                            # small error where its pointing's roll (and two stars) gave
                            # +0.91. More than 0.3 deg apart: the pointing's roll stands.
                            _nover = 0
                            if _rb_ is not None and _roll:
                                for q_ in list(_meas):
                                    _rl_ = _roll_like(q_, _rt)
                                    if _rl_ is not None and abs((_rb_ - _rl_) - _meas[q_][0]) > 10.0 * _rotm.FRAME_ERR_FLOOR:
                                        del _meas[q_]
                                        _nover += 1
                            _rows_u = []
                            for q_ in _need:
                                if q_ in _meas:
                                    _rows_u.append((q_, _dts[q_], _meas[q_][0], _meas[q_][1]))
                                elif _rb_ is not None:
                                    _rl_ = _roll_like(q_, _rt)
                                    if _rl_ is not None:
                                        _rows_u.append((q_, _dts[q_], _rb_ - _rl_, _rotm.FRAME_ERR_FLOOR))
                                        _nlent += 1
                            if _rows_u:
                                _ft, _ftwhy = _rotm.frame_turns(_rows_u, _fit, 2 * _rt)
                                if _ft is not None:
                                    for q_ in _need:
                                        _ft.setdefault(q_, 0.0)
                            if _rb_ is not None:
                                _roll[best] = _rb_
                                for q_, (th_, er_) in _meas.items():
                                    _roll[q_] = _rb_ - th_
                                    _roll_meas.add(q_)
                        if _ft is not None and any(abs(float(s) - v_) < 1e-9 for v_ in _rot_veto):
                            _ft = None
                        if _ft is not None:
                            # the rows of this exposure follow no rate: they stay out of the rate across the exposures
                            _rot_intra[s] = {"rate_deg_min": None, "err_deg_min": None, "applied": True,
                                             "per_frame": True, "why": _ftwhy, "n_frames": len(_rows),
                                             "frames_deg": {os.path.basename(p): round(math.degrees(v), 3)
                                                            for p, v in _ft.items()}}
                            quality[s]["rotation"] = _rot_intra[s]
                            _rot_p = {p: v for p, v in _ft.items() if v}
                            # THE SHIFT FITTED WITH THE TURN (2026-12-05). Between two
                            # frames of different roll a correlation is pulled toward the
                            # Moon, and the lunar track then stands on a wrong rate (one
                            # exposure read 0.09 px/s, another 0.88, where the eclipse
                            # elements give 0.25): the frames lay 10-20 px off each other
                            # at the stars. The fit that measures a frame's turn fits its
                            # shift with it, on the corona alone; a frame whose turn was
                            # measured (not lent) is placed by that.
                            _nfix, _mfix = 0, 0.0
                            for q_ in _need:
                                if q_ in _meas and q_ in _rshift and q_ in _shifts:
                                    _ty, _tx = _rshift[q_]
                                    if not (np.isfinite(_ty) and np.isfinite(_tx)) or (_ty == 0.0 and _tx == 0.0):
                                        continue
                                    _shifts[q_] = (_shifts[q_][0] - _ty, _shifts[q_][1] - _tx, _shifts[q_][2])
                                    _shifted.pop(q_, None)
                                    if _pfm is not None and _mfit.get(q_) is not None and "c" in _pfm:
                                        _pfm["c"][q_] = (_mfit[q_][0] + _shifts[q_][0], _mfit[q_][1] + _shifts[q_][1])
                                    _nfix += 1
                                    _mfix = max(_mfix, float(np.hypot(_ty, _tx)))
                            if _nfix:
                                progress.log(f"{_exp_name(s)}: {_nfix} frame(s) placed by the shift fitted with "
                                             f"their turn (up to {2 * _mfix:.1f} px from the lunar track)", None)
                            if not any(abs(v_) >= 1e-4 for v_ in _ft.values()):
                                # NOTHING TO TURN (2026-12-07): the frames lie off one rate, but no
                                # frame's own angle stood against its pointing's (a compact
                                # camera's 1/320 s read "turned in steps ... +0.00, +0.00 deg")
                                progress.log(f"{_exp_name(s)}: " + _ftwhy.replace(": turned in steps", "")
                                             + " (camera re-pointed), but no frame's own turn is measurable "
                                             "against its pointing: left alone", None)
                            else:
                                progress.log(f"{_exp_name(s)}: {_ftwhy} (camera re-pointed), each frame by its own "
                                             f"measured angle: "
                                             + ", ".join(f"{math.degrees(v):+.2f}" for v in _ft.values()) + " deg"
                                             + (f"; {_nlent} of them taken from the frame shot next to it in the same "
                                                f"pointing (its own turn is not measurable"
                                                + (f", or, for {_nover}, far from its pointing's" if _nover else "") + ")"
                                                if _nlent else ""), None)
                        else:
                            _rot_rows.extend(_rows)
                            _go, _why = _rotm.decide(_fit, list(_dts.values()), 2 * _rt)
                            if _go and any(abs(float(s) - v_) < 1e-9 for v_ in _rot_veto):
                                _go = False
                                _why += "; refused: the other exposures do not turn, and a real turn is the camera's"
                            _rot_intra[s] = {"rate_deg_min": (round(math.degrees(_fit["rate"]) * 60, 4)
                                                              if _fit else None),
                                             "err_deg_min": (round(math.degrees(_fit["err"]) * 60, 4)
                                                             if _fit else None),
                                             "applied": _go, "why": _why, "n_frames": len(_rows)}
                            quality[s]["rotation"] = _rot_intra[s]
                            if _go:
                                _rot_p = {p: _fit["rate"] * _dts[p] for p in _need}
                            progress.log(f"{_exp_name(s)}: frames turn {_why}"
                                         + ("; turned back" if _go else ""), None)
            except Exception as _e:
                progress.log(f"[warn] {_exp_name(s)}: frame rotation not measured ({_e})", None)
                _rot_p = {}
        elif _rot_on and _pfm_ep.get(best) is not None:
            _rot_tbest[s] = _pfm_ep.get(best)
        _n_added = 1
        _gb = _gain.get(best, 1.0)
        if best in _drop:
            acc_h *= 0; acc_b *= 0; _n_added = 0
            if _clip_stack:
                _clip_h = []; _clip_b = []
        elif abs(_gb - 1.0) > 0.002:
            acc_h /= np.float32(_gb); acc_b /= np.float32(_gb)
            if _clip_stack:
                _clip_h = [acc_h.copy()]; _clip_b = [acc_b.copy()]
        # the noise map's two halves: the frames in turn, A, B, A, B ...
        # (unweighted, after the per-frame brightness correction)
        _hsA = _hsB = None
        _hsn = [0, 0]
        if _halfstack:
            _hsA = acc_b.copy() if best not in _drop else np.zeros_like(acc_b)
            _hsn[0] = 0 if best in _drop else 1
            _hsB = np.zeros_like(acc_b)
        _wsum_h = _wsum_b = None
        if _pfm is not None:
            def _pfm_w(q):
                return _pfm_weight(acc_h.shape, _pfm["c"][q][0], _pfm["c"][q][1],
                                   _pfm["ty"], _pfm["tx"], _pfm["R"], _pfm["m"])
            _wsum_h = _pfm_w(best)
            if best in _drop:
                _wsum_h *= 0
            _wsum_b = _up2(_wsum_h, acc_b.shape)
            acc_h *= _wsum_h
            acc_b *= _wsum_b
        # EACH FRAME COUNTS WHERE IT HAS DATA (2026-12-05). A frame moved
        # onto the reference frame is filled out to the frame's edge with its
        # own last row or column. With a camera re-pointed by hand the frames
        # of one exposure lie up to a quarter of the frame apart (1549 px on a
        # test set), and those fillings were averaged in as data: streaks, and
        # blocks of the wrong brightness and colour. Here a frame's weight
        # runs from 0 at its own edge to 1 over _COV_RAMP of the long side, 0
        # outside it; the reference frame covers everything, so every pixel
        # of the stack is real data. Only for an exposure whose frames lie
        # more than _COV_FRAC of the long side apart (_cov_on); every other
        # stack is made exactly as before.
        _cov_ramp = None
        if not _keep_reg and len(use) >= 2 and not _sub:
            for q_ in use:
                if q_ != best and q_ not in _drop and q_ not in _shifts:
                    _shifts[q_] = _shift_of(q_)
            _mxs = max([float(np.hypot(_shifts[q_][0], _shifts[q_][1])) for q_ in use
                        if q_ != best and q_ not in _drop] or [0.0])
            _cov_on = _mxs > _COV_FRAC * max(acc_h.shape)
        if _cov_on:
            _cov_tiers.add(s)
            _hh, _ww = acc_h.shape
            _rw = max(4.0, _COV_RAMP * max(_hh, _ww))
            _yy = np.arange(_hh, dtype=np.float32)[:, None]; _xx = np.arange(_ww, dtype=np.float32)[None, :]
            _cov_ramp = np.clip((np.minimum(np.minimum(_yy, _hh - 1 - _yy), np.minimum(_xx, _ww - 1 - _xx)) + 1.0) / _rw,
                                0.0, 1.0).astype(np.float32)
            del _yy, _xx
            if _wsum_h is None:
                _wsum_h = np.ones(acc_h.shape, np.float32)
                if best in _drop:
                    _wsum_h *= 0
                _wsum_b = _up2(_wsum_h, acc_b.shape)
            quality[s]["coverage"] = True
        for p in use:
            if p == best or p in _drop:
                continue
            dy, dx, _mode = _shifts[p] if p in _shifts else _shift_of(p)
            _lock[_mode] += 1
            _intra.append(float(np.hypot(dy, dx)) * 2.0)
            _sh = _shifted.pop(p, None)
            _th = _rot_p.get(p)
            if _th:
                # shift and turn in one resample, about the reference frame's
                # Sun; the mosaic plane by plane (rotation.rotate_bayer)
                _sh = _rotm.rotate(lums[p], _th, _rcy, _rcx, dy, dx)
                _kp = _sat_keep(sats[p], bayers[p].shape, 0.0, 0.0)
                _sb = _rotm.rotate_bayer(bayers[p], _th, 2 * _rcy + 0.5, 2 * _rcx + 0.5,
                                         2 * dy, 2 * dx, keep=(None if _kp is None else
                                         _rotm.rotate(_kp.astype(np.float32), _th, 2 * _rcy + 0.5,
                                                      2 * _rcx + 0.5, 2 * dy, 2 * dx, order=0) > 0.5))
                # the turn moves the frame's corners by up to |theta| x half
                # its diagonal: that much more of every edge is replicated
                _rm = abs(_th) * 0.5 * float(np.hypot(*bayers[p].shape))
                _edge[s] = [max(_edge[s][0], max(0.0, dy * 2) + _rm),
                            max(_edge[s][1], max(0.0, -dy * 2) + _rm),
                            max(_edge[s][2], max(0.0, dx * 2) + _rm),
                            max(_edge[s][3], max(0.0, -dx * 2) + _rm)]
            elif _sh is None:
                _sh = ndimage.shift(lums[p], (dy, dx), order=3, mode="nearest")
            if _th:
                pass                    # placed to the sub-pixel by the turn already
            elif INTRA_SUBPIXEL:
                _sb, _rr = shift_bayer_subpixel(bayers[p], dy * 2, dx * 2,
                                                keep=_sat_keep(sats[p], bayers[p].shape,
                                                               dy * 2, dx * 2))
                _intra_res.append(round(float(np.hypot(*_rr)), 2))
            else:
                _sb = shift_bayer_even(bayers[p], dy * 2, dx * 2)
            _g = _gain.get(p, 1.0)
            if abs(_g - 1.0) > 0.002:
                _sh /= np.float32(_g); _sb /= np.float32(_g)
            _n_added += 1
            if _hsA is not None:
                if (_hsn[0] + _hsn[1]) % 2 == 0:
                    _hsA += _sb
                    _hsn[0] += 1
                else:
                    _hsB += _sb
                    _hsn[1] += 1
            if _pfm is not None or _cov_ramp is not None:
                _wq = _pfm_w(p) if _pfm is not None else None
                if _cov_ramp is not None:
                    # this frame's own footprint, moved (and turned) as the frame was
                    _cq = (_rotm.rotate(_cov_ramp, _th, _rcy, _rcx, dy, dx, order=1, mode="constant", cval=0.0)
                           if _th else ndimage.shift(_cov_ramp, (dy, dx), order=1, mode="constant", cval=0.0))
                    _wq = _cq if _wq is None else _wq * _cq
                    del _cq
                _wqb = _up2(_wq, _sb.shape)
                acc_h += _sh * _wq
                acc_b += _sb * _wqb
                _wsum_h += _wq
                _wsum_b += _wqb
                del _wq, _wqb
            else:
                acc_h += _sh
                acc_b += _sb
            if _clip_stack:
                _clip_h.append(_sh)
                _clip_b.append(_sb)
            del _sh, _sb
            _edge[s] = [max(_edge[s][0], max(0.0, dy * 2)),
                        max(_edge[s][1], max(0.0, -dy * 2)),
                        max(_edge[s][2], max(0.0, dx * 2)),
                        max(_edge[s][3], max(0.0, -dx * 2))]
            # THE FLAGS MOVE WITH THE FRAME (audit 2026-10-10): the union was
            # taken of the UNSHIFTED masks although frames move up to 23 px,
            # so the tier's clipped region sat up to 12 half-res px off where
            # the clipped data is; the merge then tested the averaged mosaic
            # and let a photosite clipped in one frame of four through,
            # biased low. The merge now also invalidates this union.
            if _th:
                sat_u |= _rotm.rotate(sats[p].astype(np.float32), _th, _rcy, _rcx, dy, dx,
                                      order=0, mode="constant") > 0.5
            else:
                sat_u |= ndimage.shift(sats[p].astype(np.float32), (dy, dx), order=0,
                                       mode="constant", cval=0.0) > 0.5
        if _cov_on:
            _edge[s] = [0.0, 0.0, 0.0, 0.0]     # every pixel of this stack is some frame's own data
        if _intra_res:
            quality[s]["intra_subpixel_px"] = _intra_res
            progress.log(f"{_exp_name(s)}: frames placed to the sub-pixel, "
                         f"{len(_intra_res)} moved by a further "
                         f"{min(_intra_res):.2f}-{max(_intra_res):.2f} px that "
                         f"even-pixel stacking rounded away", None)
        # each frame's disc as found (half-res; diagnostics for the guard)
        quality[s]["frame_discs"] = {os.path.basename(q): [round(float(centers[q][0]), 1),
                                                           round(float(centers[q][1]), 1),
                                                           (round(float(_radii[q]), 1) if q in _radii else None)]
                                     for q in files if q in centers}
        if _far:
            quality[s]["intra_far"] = {n: [round(v, 1), round(e, 1)] for n, v, e, _ in _far}
            progress.log(f"[warn] {_exp_name(s)}: " + "; ".join(
                f"{n} came out {v:.0f} px from its reference frame, more than the {lim_:.0f} px frames "
                f"move in the exposures placed by their Moons: "
                + (f"placed by its disc ({e:.0f} px)" if e <= lim_ else "kept, its disc is no help")
                for n, v, e, lim_ in _far), None)
        if _pfm is not None and _intra:
            _moved_moon.append(max(_intra))
        if _guarded:
            quality[s]["intra_guarded"] = {n: round(v, 1) for n, v in _guarded}
            progress.log(f"[warn] {_exp_name(s)}: {len(_guarded)} frame(s) did not lock on the corona "
                         f"(came out up to {max(v for _, v in _guarded):.0f} px from where their disc "
                         f"puts them, at most {2 * _glim:.0f} px is possible), placed on the lunar "
                         f"edge instead", None)
        if _intra:
            quality[s]["intra_shift_px"] = [round(v, 1) for v in _intra]
            quality[s]["intra_lock"] = dict(_lock)
            if _lock["moon"]:
                progress.log(f"{_exp_name(s)}: {_lock['moon']} of "
                             f"{_lock['moon'] + _lock['corona']} frames aligned on the lunar "
                             f"edge (too little corona)", None)
            # _intra is full-res (x2 at the point it is appended), _sz is the
            # half-res window, so this used to fire at half the intended motion
            if max(_intra) > 0.5 * _sz:
                progress.log(f"[warn] {_exp_name(s)}: frames move up to {max(_intra):.0f} px, "
                             f"beyond the {_sz * 2} px alignment window",
                             None)
            elif max(_intra) > 40:
                progress.log(f"{_exp_name(s)}: frames move up to {max(_intra):.0f} px", None)
        # PER-PIXEL REJECTION, OR NONE AT ALL.
        #
        # Up to 0.23.1 this was `acc / len(use)` and nothing else: every frame
        # that passed the SHARPNESS cut was added and the sum divided. Frame
        # level rejection, no pixel-level rejection whatsoever, so a cosmic ray
        # or an uncaught hot pixel in one frame of six survives at 1/6 amplitude
        # in that tier alone -- and then gets amplified by MGN and read as
        # structure, or perturbs one FNRGF ring and prints as a circle.
        #
        # Druckmullerova's thesis sec. 4.1.2 p.38 lists four combines and says
        # exactly this about ours: the arithmetic mean is "the best in noise
        # reduction and is computationally the fastest, but is strongly affected
        # by outliers, i.e. impulse noise present especially in longer exposures
        # caused by hot pixels or when high-energy cosmic particles hit the
        # chip."
        #
        # WHY NOT A MEDIAN, which is the obvious answer and the wrong one here.
        # From the same page: the median "does nothing to smooth out the
        # quantization effects" when combining integer values. Our frames ARE
        # integers out of the raw and the short tiers sit a few ADU above the
        # floor, and contouring is the artifact a tester already reports when
        # several frames are stacked in one tier. A median would make the one
        # thing being complained about worse. Kappa-sigma ends in a MEAN of the
        # survivors, so it keeps the quantisation smoothing and drops the
        # outlier.
        #
        # Kappa is deliberately loose. With two or three frames the sample sigma
        # is a poor estimate and a tight kappa starts rejecting signal; the
        # point here is to catch a particle strike, not to trim a distribution.
        if _clip_stack and _n_added >= 3:
            _n0 = 0
            for _frames, _tag in ((_clip_h, "h"), (_clip_b, "b")):
                _out, _nrej = _clipped_mean(_frames, STACK_KAPPA)
                _n0 += _nrej
                if _tag == "h":
                    stacks_half[s] = _out
                else:
                    stacks_bayer[s] = _out
                del _out
            # acc_h is HALF resolution and acc_b is the full-res mosaic, so
            # the two are not the same size -- counting both as acc_h.size
            # under-counted the denominator by 2.5x and printed a rejection
            # rate 2.5x too high. On the reference bracket that read 0.67%
            # where the cut is calibrated to reject 0.27%, which is the number
            # that made this look wrong when it was right.
            if _wsum_h is not None:
                # the rejection compares frames that show the same thing; in
                # the zone the Moon crossed they do not, so there the weighted
                # mean stands (it is a small ring, a few % of the frame); the
                # same where a frame has no data (_cov_on)
                _aff = _wsum_h < (_n_added - 0.01)
                stacks_half[s] = np.where(_aff, acc_h / np.maximum(_wsum_h, _PFM_EPS),
                                          stacks_half[s]).astype(np.float32)
                _affb = _wsum_b < (_n_added - 0.01)
                stacks_bayer[s] = np.where(_affb, acc_b / np.maximum(_wsum_b, _PFM_EPS),
                                           stacks_bayer[s]).astype(np.float32)
                del _aff, _affb
            _tot = _n_added * (acc_h.size + acc_b.size)
            quality[s]["clipped_frac"] = float(_n0) / max(_tot, 1)
            if _n0:
                progress.log(f"{_exp_name(s)}: clipped mean removed "
                             f"{100.0 * _n0 / max(_tot, 1):.5f}% of frame-pixels ({_n0} of {_tot})", None)
        elif _wsum_h is not None:
            stacks_half[s] = (acc_h / np.maximum(_wsum_h, _PFM_EPS)).astype(np.float32)
            stacks_bayer[s] = (acc_b / np.maximum(_wsum_b, _PFM_EPS)).astype(np.float32)
        else:
            stacks_half[s] = acc_h / max(_n_added, 1)
            stacks_bayer[s] = acc_b / max(_n_added, 1)
        if _pfm is not None:
            quality[s]["perframe_moon"] = _pfm_tiers.get(s)
        _wsum_h = _wsum_b = None
        _cov_ramp = None
        if _clip_stack:
            _clip_h = _clip_b = None
        sat_half[s] = sat_u
        if _hsA is not None:
            # (mean A - mean B) * sqrt(nA nB) / n has the noise of the mean of
            # all n frames and no signal; a tier of one frame has no second
            # half and no measurement
            _nA, _nB = _hsn
            if _nA >= 1 and _nB >= 1:
                noise_bayer[s] = ((_hsA / np.float32(_nA) - _hsB / np.float32(_nB))
                                  * np.float32(np.sqrt(_nA * _nB) / (_nA + _nB))).astype(np.float16)
            else:
                noise_bayer[s] = None
            quality[s]["noise_halves"] = [int(_nA), int(_nB)]
            _hsA = _hsB = None
        n_done += 1
        quality[s]["n_stacked"] = int(_n_added)
        if _drop:
            quality[s]["used"] = [os.path.basename(q) for q in use if q not in _drop]
            if best in _drop:
                quality[s]["best"] = os.path.basename(next((q for q in use if q not in _drop), best))
        progress.log(f"tier {s:g}s: best {quality[s]['best']}, {_n_added}/{len(files)} "
                     f"frames stacked (sharpness spread x{quality[s]['spread']:.2f})",
                     0.03 + 0.37 * n_done / len(secs))
        lums = sats = bayers = None      # freed; the names stay for the closures above

    if _pfm_tiers:
        # a tier stacked per frame holds the Moon of _pfm_tref, not of its own
        # mean time: tell the lunar track so
        _tmeans = []
        for s_ in secs:
            _es = [e for e in (_epoch(meta[p_]["ts"]) for p_ in tiers[s_]) if e is not None]
            if _es:
                _tmeans.append(float(np.mean(_es)))
        _tt0 = min(_tmeans) if _tmeans else min(_pfm_t)
        for s_ in _pfm_tiers:
            tier_time[s_] = _pfm_tref - _tt0
        stats["perframe_moon"] = {"t_ref_s": round(_pfm_tref - min(_pfm_t), 1),
                                  "v_px_s": ([round(2 * _pfm_v[0], 4), round(2 * _pfm_v[1], 4)]
                                             if _pfm_v is not None else None),
                                  "v_from": _pfm_vinfo,
                                  "tiers": {("%g" % k): v for k, v in _pfm_tiers.items()},
                                  "all": len(_pfm_tiers) == len(secs)}
    # The shot span and the ISO list were taken from every FILE in the folder,
    # before any frame was rejected -- so one stray file dropped as "not a
    # totality frame" still set them. A test frame shot 20 days after the
    # eclipse made the report say the bracket ran
    # "2026:08:12 21:30:12 .. 2026:09:01 13:35:30": three weeks of totality.
    # Recompute from the frames actually stacked.
    _used = {q for s_ in quality for q in quality[s_]["used"]}
    _um = [p for p in paths if os.path.basename(p) in _used]
    if _um:
        _ts = sorted(x for x in (meta[p]["ts"] for p in _um) if x)
        if _ts:
            stats["shot_first"], stats["shot_last"] = _ts[0], _ts[-1]
        _is = sorted({meta[p]["iso"] for p in _um if meta[p]["iso"]})
        stats["iso"] = ", ".join(str(i) for i in _is) if _is else None

    json.dump({str(k): v for k, v in quality.items()},
              open(os.path.join(wd, "quality.json"), "w"), indent=1)

    # BRIGHTNESS PER BRACKET (2026-10-14). The frame gains measured inside each
    # tier, regrouped by bracket: the long tiers show transparency (low Sun,
    # haze, cloud), the short tiers also show the limb changing as the Moon
    # moves. Reported, not applied; the frame gains already were.
    try:
        _bk = stats.get("brackets") or {}
        if _bk.get("repeated"):
            _bof = _bk.get("of") or {}
            _ss = sorted(secs)
            _short = set(_ss[:max(1, len(_ss) // 3)])
            _long = set(_ss[-max(1, len(_ss) // 3):])
            _per = {}
            for s_ in secs:
                for _nm, _g in ((quality.get(s_) or {}).get("frame_gain") or {}).items():
                    if _g is None or _nm not in _bof:
                        continue
                    _d = _per.setdefault(_bof[_nm], {"short": [], "long": []})
                    if s_ in _short:
                        _d["short"].append(float(_g))
                    elif s_ in _long:
                        _d["long"].append(float(_g))
            def _md(v):
                v = sorted(v)
                return round(v[len(v) // 2], 3) if v else None
            _rows = [{"bracket": b_ + 1, "long": _md(_per[b_]["long"]),
                      "short": _md(_per[b_]["short"])} for b_ in sorted(_per)]
            _bk["brightness"] = _rows
            if _rows:
                _f = lambda x: "-" if x is None else f"{x:.2f}"
                progress.log("brightness per bracket, long / short tiers: " + ", ".join(
                    f"{r_['bracket']}: {_f(r_['long'])}/{_f(r_['short'])}" for r_ in _rows),
                    None)
    except Exception as _e:
        progress.log(f"[warn] brightness per bracket not measured ({_e})", None)

    # --- cross-tier alignment: lag-1 + lag-2 phase correlation, global LS ---
    # (2026-11-27) or a file "dump_tiers" in the work folder: the lab app
    # cannot take an environment switch, a file can be set for one set
    if (os.environ.get("ECLIPSEFORGE_DUMP_TIERS", "") not in ("", "0")
            or os.path.exists(os.path.join(wd, "dump_tiers"))):
        # lab diagnostics: the tiers as the cross-tier alignment receives them
        try:
            np.savez(os.path.join(wd, "tiers_dump.npz"),
                     secs=np.array(secs, float),
                     times=np.array([float(tier_time.get(s_, np.nan)) if isinstance(tier_time, dict)
                                     else np.nan for s_ in secs]),
                     **{f"lum_{i}": stacks_half[s_].astype(np.float32) for i, s_ in enumerate(secs)},
                     **{f"sat_{i}": np.asarray(sat_half[s_], bool) for i, s_ in enumerate(secs)})
            progress.log("tiers written to tiers_dump.npz (ECLIPSEFORGE_DUMP_TIERS)", None)
        except Exception as _e:
            progress.log(f"[warn] tiers dump failed ({_e})", None)
    progress.log("cross-tier alignment...", 0.42)
    mid = secs[len(secs) // 2]
    # Measure the disc ONCE, here, and use its radius as the seed everywhere
    # below. Every one of those seeds used to be a fraction of the frame, which
    # only works while the Moon is a particular size in the frame.
    _dm = find_disc(stacks_half[mid])
    if _dm is not None:
        cym, cxm, _Rseed = _dm
        progress.log(f"disc found on the {_exp_name(mid)} tier: "
                     f"R={_Rseed * 2:.0f}px full-res", None)
        # kept so the alignment-residual check further down has a scale: a shift
        # error only means anything relative to the size of the subject
        stats["R_seed_half"] = float(_Rseed)
    else:
        cym, cxm = find_center(stacks_half[mid])
        _Rseed = 0.10 * min(stacks_half[mid].shape)
        progress.log("[warn] disc edge not detected: brightness centroid and "
                     "frame-fraction radius used", None)
    S = min(crop_pc, min(stacks_half[mid].shape))
    # LARGE MOON (0.32.0). With the Moon filling most of the frame there is
    # little corona, and it is faint: on a test set (diameter 63 % of the short
    # side, exposures shot in bursts over two passes) the fine-band links read
    # the sensor instead. Measured on that run's tier stacks: three long
    # exposures were tied to each other at (0, 0) by patch links although the
    # coarse corona puts them 2-5 px apart, and as a group they had no link to
    # the other exposures at all (only five cross-bracket pairs are measured),
    # so they sat about 10 px (half-res) from where they belong. The coarse,
    # Moon-masked link (bracket_link) on the same pairs closes its loops to
    # 0-1 px. So from LARGE_MOON_FRAC on, every pair is linked with it, the
    # patch links are not used, and nothing else changes. Below it this code
    # is not entered. ECLIPSEFORGE_LARGE_MOON=off / on overrides the size test.
    _lm_env = os.environ.get("ECLIPSEFORGE_LARGE_MOON", "").strip().lower()
    _lm_frac = (2.0 * float(_Rseed) / float(min(stacks_half[mid].shape))) if _dm is not None else 0.0
    _bigmoon = (not _keep_reg and _lm_env != "off"
                and (_lm_env == "on" or _lm_frac > LARGE_MOON_FRAC))
    if _bigmoon:
        progress.log(f"large Moon: its diameter is {100 * _lm_frac:.0f} % of the frame's short side "
                     f"(the special handling starts at {100 * LARGE_MOON_FRAC:.0f} %): every pair of "
                     "exposures is linked on the coarse corona clear of both Moons", None)
    stats["large_moon"] = {"diameter_frac": round(_lm_frac, 3), "on": bool(_bigmoon),
                           "switch": _lm_env or None}
    _, y0, x0 = crop_around(stacks_half[mid], cym, cxm, S)

    # Where to put each tier's correlation window.
    #
    # Normally: nowhere special. One window at the middle tier's position, used
    # for every tier, so the phase correlation sees the full relative offset and
    # measures it to a fraction of a pixel. That is what it is good at.
    #
    # Only when the tiers are so far apart that they would fall outside that
    # window is each one re-centred first. That trade is worth making only at
    # large offsets: the crop origin is an integer, so pre-centring quantises
    # away the sub-pixel accuracy. Measured on the reference set, where the
    # tiers sit 22 px apart, the fixed window gives a 0.58 px network residual
    # and pre-centring gives 1.86 px. At 1000 px apart the fixed window fails
    # outright.
    #
    # The coarse position comes from the LIMB FIT, never from find_center.
    # find_center returns the centroid of the brightest 0.05% of pixels, which
    # is a part of the inner corona and moves with exposure -- 197 px of spread
    # across this bracket, on tiers genuinely 22 px apart. Pre-centring on that
    # injected the error it was meant to remove and took the residual to 20 px.
    # EACH TIER'S LIMB FIT SEEDED ON ITS OWN DISC WHEN IT SITS ELSEWHERE
    # (2026-11-27). The per-tier fits were all seeded with the middle tier's
    # Moon, in each tier's own frame. On an untracked wide-field set (120 mm)
    # the tiers' own frames lie far apart: the reference frames of the three
    # tiers put the Moon about 400 px (full-res) apart, three Moon radii, so
    # the fit started outside the other tiers' Moons and landed on something
    # else (1/60 s 20 px, 1 s 54 px against 133 px and 129-132 px in every
    # single frame), and the run stopped as "mixed scenes". The half-level fit
    # tolerates a seed up to about 0.8 R off (find_disc's note). Now each
    # tier's own disc is found as the middle tier's was; it replaces the seed
    # only when it lies more than half a radius from it, so tiers that sit
    # together (every tracked set) keep exactly the seed they had.
    _own_disc = {}

    def _tier_seed(s_, cy0, cx0):
        if s_ == mid:
            return cy0, cx0
        if s_ not in _own_disc:
            try:
                _own_disc[s_] = find_disc(stacks_half[s_])
            except Exception:
                _own_disc[s_] = None
        d_ = _own_disc[s_]
        if d_ is None or abs(d_[2] - _Rseed) > 0.15 * _Rseed:
            return cy0, cx0
        if np.hypot(d_[0] - cy0, d_[1] - cx0) > 0.5 * _Rseed:
            return float(d_[0]), float(d_[1])
        return cy0, cx0

    _seeded_own = [s_ for s_ in secs if _tier_seed(s_, cym, cxm) != (cym, cxm)]
    if _seeded_own:
        progress.log("limb fit seeded on the tier's own disc (more than half a Moon radius from the "
                     f"{_exp_name(mid)} tier's): " + ", ".join(
                         f"{_exp_name(s_)} {2 * np.hypot(_own_disc[s_][0] - cym, _own_disc[s_][1] - cxm):.0f} px"
                         for s_ in _seeded_own), None)
    _tc = {}
    _tcm = {}
    for _s in secs:
        try:
            _f = fit_limb_rays(stacks_half[_s], *_tier_seed(_s, cym, cxm),
                               _Rseed, decim=1)
        except Exception:
            _f = None
        if _f is not None and _f[3] < 0.05 * _f[2]:
            _tcm[_s] = (float(_f[0]), float(_f[1]), float(_f[2]))   # the tier's own Moon (limb fit)
        _tc[_s] = (_f[0], _f[1]) if (_f is not None and _f[3] < 0.05 * _f[2]) \
            else find_center(stacks_half[_s])
    _dev = max(np.hypot(_tc[x][0] - _tc[mid][0], _tc[x][1] - _tc[mid][1])
               for x in secs)
    _percentre = _dev > 0.15 * S
    _org = {}
    for _s in secs:
        if _percentre:
            _, _oy, _ox = crop_around(stacks_half[_s], _tc[_s][0], _tc[_s][1], S)
        else:
            _oy, _ox = y0, x0
        _org[_s] = (_oy, _ox)
    if _percentre:
        progress.log(f"tiers spread {2 * _dev:.0f} px (full-res), beyond the {2 * S} px "
                     f"window: one window per tier", None)
    else:
        progress.log(f"tiers within {2 * _dev:.0f} px (full-res): one shared "
                     f"correlation window", None)

    # ---- THE THREE ALIGNMENT SELECTORS, and what each measured.
    #
    # All three come from Druckmullerova's registration work and none of them
    # existed here before 0.23.2. Benched on tiers built from the reference set's merged
    # corona and its own master flat, so the lunar edge, the per-tier saturation
    # edge and the sensor's dust and PRNU are all present, with the shift
    # injected by an exact FFT phase ramp. Two numbers: rms error on a known
    # shift, and the ZERO-PULL -- the shift reported for a pair with no real
    # shift, which is the estimator being dragged by whatever both frames share.
    #
    #     pre-filter   window   correlation     rms err   zero-pull
    #     isotropic    same     cross            1.524      0.200    <- 0.23.1
    #     isotropic    diff     cross            1.523      0.208
    #     tangential   same     cross            1.338      0.196
    #     tangential   diff     cross            1.341      0.190
    #     isotropic    same     semi             1.187      0.041    <- now
    #     tangential   diff     semi             1.161      0.054
    #     isotropic    same     phase (skimage)  1.307      0.193
    #
    # SEMI-PHASE CORRELATION IS THE WIN: 22% off the error and 80% off the
    # zero-pull, which is the predicted mechanism -- an additive p is a noise
    # floor on the whitening, so the fixed pattern that sits in the same place in
    # both frames stops dragging the peak to (0,0). Of that 22%, a control puts
    # 7% on the sub-pixel method rather than the whitening: our parabolic peak
    # fit scores 1.414 against skimage's 20x upsampling at 1.524 on the same
    # correlation surface. The remaining 15% is p and q.
    #
    # THE TANGENTIAL PRE-FILTER IS REAL BUT SMALL ONCE SEMI IS ON: 12% against
    # plain cross-correlation, 2% against semi, which is inside the spread of 33
    # samples. It stays a selector rather than a default -- it is the right tool
    # when the lunar edge or a moving saturation edge dominates, which is a
    # property of the dataset, not of the method.
    #
    # DIFFERENT WINDOWS DO NOTHING HERE; see ASYM_WINDOW.
    _tangential = str(align_filter or "isotropic").strip().lower() == "tangential"
    _corr = str(align_corr or "semi").strip().lower()
    # BETWEEN-TIER LINKS STAY ON THE LUNAR-EDGE PREP. 0.23.8 moved them to the
    # corona prep as well and it FAILED on the reference test set: network residual
    # 1.17 -> 83 px (half-res), the long tiers thrown 55-236 px, output
    # unusable. The evidence for the move was synthetic and the synthetics had
    # no tier whose inner corona is SATURATED OUT TO A LARGE RADIUS, which is
    # what a 0.5 s or 1.6 s tier is -- and that is the case prep_corona cannot
    # handle: its fill is a 20 px normalized convolution, so a hole a thousand
    # pixels across fills with nothing, and what is left for the correlation is
    # each tier's own saturation boundary. Exactly the failure the 0.22.28
    # note above describes: a synthetic test that cannot fail the way the real
    # thing fails is not evidence. See TODO: a corona prep for cross-tier links
    # has to treat the saturated region as missing data, not as a hole to fill,
    # and be benched on a real bracket's long tiers before it goes back in.

    def _arc_blur(x, sigma, org):
        """T_sigma's blur: a Gaussian along a Sun-centred ARC, not a disc.

        Thesis eq. 4.14 / master's thesis eq. 4.1. Subtracting this leaves only
        structure that VARIES ALONG THE ARC. Anything constant around a circle
        -- the lunar limb, the saturation boundary whose radius moves with
        exposure time, a vignette, the radial gradient itself -- cancels by
        construction. That is the point: those are the two features she names as
        hijacking a corona registration, and an isotropic high-pass keeps both.

        Implemented by resampling to polar about the disc centre, blurring along
        the azimuth axis with a kernel whose width in SAMPLES varies as 1/r so
        that its ARC LENGTH is constant (the mistake an earlier polar attempt
        here made was a constant kernel in grid units, i.e. an arc growing with
        radius), then resampling back. Only the BLUR makes the round trip, so
        interpolation error cannot contaminate the residual.
        """
        h, w = x.shape
        _cy = cym - org[0]
        _cx = cxm - org[1]
        rmax = float(np.hypot(max(_cy, h - _cy), max(_cx, w - _cx))) + 2
        nr = int(max(rmax, 8))
        nphi = 1024
        rr = np.linspace(0.0, rmax, nr, dtype=np.float32)
        ph = np.linspace(0, 2 * np.pi, nphi, endpoint=False, dtype=np.float32)
        ys = _cy + rr[:, None] * np.sin(ph)[None, :]
        xs = _cx + rr[:, None] * np.cos(ph)[None, :]
        P = ndimage.map_coordinates(x, [np.clip(ys, 0, h - 1).ravel(),
                                        np.clip(xs, 0, w - 1).ravel()],
                                    order=1, mode="nearest").reshape(nr, nphi)
        # CONSTANT ARC LENGTH: sigma in samples is sigma_px / (r * dphi), so it
        # falls as 1/r. Applied in BANDS of rings whose sigma agrees to 12%,
        # which turns ~850 single-ring calls into ~30 block calls -- 0.29 s for
        # a 1200 px window instead of tens of seconds, for the same result to
        # far under a tenth of a pixel.
        dphi = 2 * np.pi / nphi
        B = np.empty_like(P)
        s_all = sigma / np.maximum(rr * dphi, 1e-3)
        _i = 0
        while _i < nr:
            _s = float(s_all[_i])
            if _s < 0.4:                       # narrower than a sample
                _j = max(int(np.searchsorted(-s_all, -0.4)), _i + 1)
                B[_i:_j] = P[_i:_j]
            elif _s > nphi / 6.0:              # wider than the ring
                _j = max(int(np.searchsorted(-s_all, -(nphi / 6.0))), _i + 1)
                B[_i:_j] = P[_i:_j].mean(axis=1, keepdims=True)
            else:
                _j = max(int(np.searchsorted(-s_all, -(_s * 0.88))), _i + 1)
                B[_i:_j] = ndimage.gaussian_filter1d(P[_i:_j], _s, axis=1,
                                                     mode="wrap")
            _i = _j
        del P
        yy = np.arange(h, dtype=np.float32)[:, None] - _cy
        xx = np.arange(w, dtype=np.float32)[None, :] - _cx
        rq = np.hypot(yy, xx) / max(rmax / (nr - 1), 1e-6)
        tq = (np.arctan2(yy, xx) % (2 * np.pi)) / dphi
        return ndimage.map_coordinates(
            B, [np.clip(rq, 0, nr - 1).ravel(), tq.ravel()],
            order=1, mode="nearest").reshape(h, w).astype(np.float32)

    # TWO DIFFERENT WINDOWS, WHICH LOOKS WRONG AND IS NOT.
    #
    # Master's thesis sec. 4.2.2 p.57: "It is not necessary to apply the same
    # window function on both images to be registered ... If the window
    # functions are different (i.e. in the best case one is rectangular and the
    # other is circular), it assures that they do not bring about similar
    # structures in the images which might lead to incorrect registration."
    #
    # An identical window is a feature BOTH frames carry, in the SAME place, so
    # it correlates with itself and pulls the peak toward zero shift -- the same
    # failure mode as the sensor's fixed pattern, from a source we introduced
    # ourselves. Separable Hann on one, circular Hann on the other.
    _hn = np.hanning(S).astype(np.float32)
    _win_rect = (_hn[:, None] * _hn[None, :])
    _rg = (np.arange(S, dtype=np.float32) - (S - 1) / 2.0) / ((S - 1) / 2.0)
    _rad = np.hypot(_rg[:, None], _rg[None, :])
    _win_circ = np.where(_rad < 1.0,
                         0.5 * (1.0 + np.cos(np.pi * np.clip(_rad, 0, 1))),
                         0.0).astype(np.float32)
    _win = (_win_rect, _win_circ) if ASYM_WINDOW else (_win_rect, _win_rect)

    _pair_old = os.environ.get("ECLIPSEFORGE_PAIR_OLD", "") not in ("", "0")

    def prep_pair(s1, s2, corona=False):
        p1y, p1x = _org[s1]
        p2y, p2x = _org[s2]
        a = stacks_half[s1][p1y:p1y + S, p1x:p1x + S] / s1
        b = stacks_half[s2][p2y:p2y + S, p2x:p2x + S] / s2
        if corona:
            # THE MOON TAKEN OUT, AS WITHIN A TIER (audit 2026-10-10). The
            # weight below ramps 0 -> 1 exactly across the limb and nothing
            # removed the limb step before the correlation, so the cross-tier
            # links were part Moon: on the reference set the Moon crossed the stack at
            # 0.23 px/s where a reference render measured 0.45 px/s on the same frames
            # (and the code's own expectation was 0.32 px/s half-res). Tiers
            # were registered about half-way to the Moon, ~0.6 px off on the
            # corona between neighbours and ~4 px between the fast and the
            # 1/30 s tier, in the 1.0-1.3 R hand-over band. prep_corona fills
            # the disc with the corona's own continuation and subtracts the
            # azimuthal mean about it; the weight is the COMMON good mask, as
            # corona_shift uses it (a per-frame weight pulls toward its Moon).
            # Returns None when the two tiers share too little corona. The
            # caller checks the answer against the Moon-included link below
            # and keeps that one when the two disagree by more than the Moon
            # can have moved (PAIR_CORONA_TOL): on one test set the
            # corona-only link 1/30 s <-> 1/8 s was 20 px out while the rest
            # agreed to a pixel.
            sa = sat_half[s1][p1y:p1y + S, p1x:p1x + S]
            sb = sat_half[s2][p2y:p2y + S, p2x:p2x + S]
            xa, ga = prep_corona(np.ascontiguousarray(a), np.ascontiguousarray(sa))
            xb, gb = prep_corona(np.ascontiguousarray(b), np.ascontiguousarray(sb))
            if xa is not None and xb is not None and (ga & gb).mean() > INTRA_LOCK_MIN_WEIGHT:
                wgt = _pgauss((ga & gb).astype(np.float32), 5)
                return [xa * wgt * _win[0], xb * wgt * _win[1]]
            return None
        sat2 = ndimage.binary_dilation(sat_half[s2][p2y:p2y + S, p2x:p2x + S], iterations=4)
        med = np.median(a); sig = 1.4826 * np.median(np.abs(a - med))
        good = (~sat2) & (_pgauss(a, 3) > med + 5 * sig)
        wgt = _pgauss(good.astype(np.float32), 5)
        # HOW HARD TO HIGH-PASS BEFORE CORRELATING ACROSS EXPOSURES.
        #
        # This was a flat 25 px, which is aggressive: at the reference set's
        # geometry that is 0.08 R, so almost everything the corona actually
        # looks like is removed and the correlation is left with fine texture
        # -- which is where a 1/2000 s tier has nothing but noise.
        #
        # MEASURED. Two aligned tiers are taken from the exported set (so their
        # true relative shift is zero), a known sub-pixel shift is injected into
        # one by an exact FFT phase ramp, and the estimator has to recover it.
        # Adjacent tier pairs only, which is what the network actually links.
        # RMS error in px, over 6 random shifts x 4 pairs:
        #
        #   sigma        0.05R  0.10R  0.20R  0.32R  0.50R  0.75R   none
        #   ref +/-3      3.01   2.64   2.40   2.35   2.42   2.54   2.18
        #   ref +/-12     2.99   2.61   2.36   2.31   2.38   2.48   2.15
        #   B +/-3        1.01   0.90   0.77   0.72   0.71   0.71   0.71
        #
        # The old 25 px sits at the left end of that. 0.5 R is at the flat
        # optimum on both sets and at both shift magnitudes, and is 18-22%
        # better. Dropping the high-pass entirely is very slightly better again
        # on one set, and is NOT taken: with no high-pass the correlation is
        # driven by the overall brightness distribution, which is exactly what
        # differs between exposures when there is thin cloud or a different
        # distribution of diffuse light -- the case Druckmullerova's thesis
        # names as the hard one. A large but finite high-pass keeps almost all
        # of the gain without that exposure.
        #
        # REVERTED IN 0.22.28. On the real reference run the network residual
        # went 1.17 -> 2.67 px (half-res), per-tier limb spread 8 -> 12 px,
        # track scatter 1/2 -> 2/4 px, and the step took 1m25s instead of 13s.
        # The table above is real but it was measured on the wrong thing:
        #
        #   * it used the EXPORTED tiers, which are the OUTPUT of alignment --
        #     already registered, resampled and mean-stacked. Their low
        #     frequencies match almost perfectly, which is exactly what a weak
        #     high-pass needs and exactly what the aligner never gets.
        #   * both crops came from the same origin. Real pairs are windowed on
        #     their own per-tier origins with up to ~50 px between them.
        #   * it had no signal-weight mask; prep_pair multiplies by `wgt`.
        #
        # So the harness measured sub-pixel refinement on an easy pair and
        # called it alignment. A synthetic test that cannot fail the way the
        # real thing fails is not evidence. Back to 25 px, which is what
        # produced the 1.17 px residual.
        _hp = 25.0
        out = []
        for _k, img in enumerate((a, b)):
            x = np.log1p(np.clip(img, 0, None) / max(med + 5 * sig, 1e-3))
            if _tangential:
                x = x - _arc_blur(x, _hp, (p1y, p1x) if _k == 0 else (p2y, p2x))
            else:
                x -= _pgauss(x, _hp)
            out.append(x * wgt * _win[_k])
        return out

    # A tier whose correlation window carries no usable signal produces an
    # all-zero prepped image -- prep_pair masks out saturated pixels, and when
    # the whole window is saturated the weight map is zero everywhere. Phase
    # correlation on a zero image returns a finite but meaningless shift and an
    # err of NaN, so the weight 1/(err+0.05) is NaN, and ONE such weight poisons
    # a whole row of the design matrix below: LAPACK then reports "DLASCL
    # parameter number 4 had an illegal value" and numpy raises "SVD did not
    # converge in Linear Least Squares". That was a hard crash on any bracket
    # wide enough to blow its longest tier -- 14.3 EV in the report that found
    # it -- and the message named none of it.
    def _usable(x):
        return np.isfinite(x).all() and float(np.abs(x).max()) > 0

    def _corr_pair(p1, p2):
        if _corr == "semi":
            sh, err = _semi_phase_shift(p1, p2)
        elif _corr == "phase":
            sh, err, _ = phase_cross_correlation(p1, p2, upsample_factor=20)
        else:
            sh, err, _ = phase_cross_correlation(p1, p2, upsample_factor=20,
                                                 normalization=None)
        return sh, err

    if _keep_reg:
        # the writer registered the frames: every tier stays where it is
        n = len(secs)
        ref = n // 2
        stats["prom_align"] = {}
        A = np.zeros((1, n)); by = [0.0]; bx = [0.0]
        ay = np.zeros(n); ax = np.zeros(n)
        abs_shift = {s: (0.0, 0.0) for s in secs}
        progress.log("cross-tier alignment: none, the frames are kept as their "
                     "writer registered them", None)
    else:
        pairs = []
        _dead = {}
        _pc_used, _pc_fell, _pc_diff = 0, 0, []
        # OPT-IN (ECLIPSEFORGE_PAIR_CORONA=1), measured and not adopted: on
        # one long-focal-length test set the Moon-included links agree to 0.1 px with
        # err 0.01-0.03, the corona-only links to the same tiers scatter by
        # 0.5-2.8 px with err 3-20x larger and are inconsistent round the
        # triangles (1/500<->1/250<->1/125 closes 1.5 px off). On the fast tiers
        # the corona is the weaker signal and taking the Moon out leaves noise;
        # the Moon's own travel between adjacent tiers there is 0.3 px. Kept for
        # a set with a long bracket, where the lock error is larger than this.
        _pc_on = (not _tangential and not _pair_old
                  and os.environ.get("ECLIPSEFORGE_PAIR_CORONA", "") not in ("", "0"))
        # THE MOON-FREE LINK (2026-10-15). On the reference test set -- one
        # pass, twelve tiers over 62 s -- the network followed the Moon: the
        # lunar track came out at 0.11 px/s where the corona says 0.42-0.44
        # (and a reference render measured 0.45 on the same frames), and matched directly
        # on the band-passed corona, the 1/60 s and 1.6 s tiers were placed
        # 8.5 half-res px off. The opt-in corona link above uses prep_corona,
        # whose disc fill and per-radius mean about each tier's own Moon still
        # carry the Moon. corona_shift_moonfree takes each tier's Moon (its own
        # limb fit) and its saturation out BEFORE the high-pass, as missing
        # data -- the long tiers' clipped inner corona is exactly what the
        # 0.23.8 attempt filled and failed on -- and weights only what both
        # tiers see clear of BOTH Moons. A link is kept when it agrees with the
        # Moon-included one to within twice what the Moon can have moved between
        # the two tiers (+3 px) and its correlation peak is clear
        # (MOONFREE_MIN_Q); otherwise the Moon-included link stands.
        # ECLIPSEFORGE_PAIR_MOONFREE=0 switches it off.
        _mf_on = (not _pc_on and not _pair_old
                  and os.environ.get("ECLIPSEFORGE_PAIR_MOONFREE", "").strip() != "0")
        _mf_used, _mf_fell, _mf_none, _mf_weak, _mf_diff = 0, 0, 0, 0, []
        _mf_tiers = set()       # tiers holding at least one moon-free link
        _vexp = 1.5 * float(_Rseed) / 1920.0      # px/s half-res, generous (measured 1.5x the nominal)
        _tt = {x: (tier_time.get(x) if isinstance(tier_time, dict) else None) for x in secs}

        def _moonfree_link(s1, s2):
            if s1 not in _tcm or s2 not in _tcm:
                return None
            p1y, p1x = _org[s1]
            p2y, p2x = _org[s2]
            a = np.ascontiguousarray(stacks_half[s1][p1y:p1y + S, p1x:p1x + S])
            b = np.ascontiguousarray(stacks_half[s2][p2y:p2y + S, p2x:p2x + S])
            if a.shape != b.shape:
                return None
            sa = sat_half[s1][p1y:p1y + S, p1x:p1x + S]
            sb = sat_half[s2][p2y:p2y + S, p2x:p2x + S]
            # THE RADIUS FROM THE LIMB FITS, not _Rseed: find_disc's seed
            # came out 349 px on the reference set where the limb is at 308, and
            # 1.15 x 349 masked the bright inner corona away -- what was left
            # locked to the window (0.0 px where the pair is 2.2 px apart)
            r = corona_shift_moonfree(a, b, sa, sb,
                                      (_tcm[s1][0] - p1y, _tcm[s1][1] - p1x),
                                      (_tcm[s2][0] - p2y, _tcm[s2][1] - p2x),
                                      max(_tcm[s1][2], _tcm[s2][2]), with_q=True)
            if r is None:
                return None
            return np.array(r[:2], float), float(r[2])
        _wide_used = []

        def _wide_link(s1, s2):
            """The pair from patches over the whole frame (patch_link):
            (shift, worst spread, patches) or None."""
            try:
                r = patch_link(stacks_half[s1], stacks_half[s2], sat_half[s1], sat_half[s2],
                               cym, cxm, _Rseed)
            except Exception as _e:
                progress.log(f"[warn] patch link {_exp_name(s1)}<->{_exp_name(s2)} "
                             f"failed ({_e})", None)
                return None
            if r is None:
                return None
            return np.array(r[0], float), float(np.max(r[1])), int(r[2])

        # PATCHES FIRST, FOR EVERY PAIR (0.30.2, 2026-11-12). On a tightly
        # framed test stack the window links between the short tiers left
        # them 1.05-1.70 half-res px apart, measured on the exported aligned
        # tiers with 135-191 patches agreeing to 0.1 px -- and the composite
        # printed the hand-over as a ring at 2.9 R. patch_link measures on
        # the corona itself across the whole frame, clear of the Moon and of
        # either tier's clipping; where it holds (12 patches or more,
        # spread under 1 px) it is the link, and the window path below runs
        # only where it does not. ECLIPSEFORGE_PATCH_LINKS=0 restores the
        # window-first order (patches then only for pairs the window cannot link).
        _patch_all = os.environ.get("ECLIPSEFORGE_PATCH_LINKS", "").strip() != "0"
        _patch_tried = set()
        # TIERS FROM DIFFERENT BRACKETS (2026-11-13): shot more than
        # CROSS_BRACKET_GAP_S apart, the framing may have moved, and every
        # fine-band link (patches, window) reads the sensor instead -- see
        # bracket_link. Such pairs are linked by bracket_link only, on the
        # CROSS_BRACKET_MAX_PAIRS pairs of closest exposure; the others are
        # left out, so each bracket stays tied by its own pairs.
        # ECLIPSEFORGE_BRACKET_LINKS=0 switches this off.
        _xb_on = (_tt_real and os.environ.get("ECLIPSEFORGE_BRACKET_LINKS", "").strip() != "0")
        _xb_pairs = set()
        if _xb_on:
            _cand = []
            for lag in (1, 2):
                for i in range(len(secs) - lag):
                    _a, _b = secs[i], secs[i + lag]
                    if (_tt.get(_a) is not None and _tt.get(_b) is not None
                            and abs(_tt[_b] - _tt[_a]) > CROSS_BRACKET_GAP_S):
                        _cand.append((abs(np.log(float(_b) / float(_a))), _a, _b))
            _cand.sort()
            _xb_pairs = {(x, y) for _, x, y in _cand[:CROSS_BRACKET_MAX_PAIRS]}
            _xb_all = {(x, y) for _, x, y in _cand}
        else:
            _xb_all = set()
        _xb_used, _xb_failed = [], []
        _lm_used, _lm_failed = [], []
        _xb_gap = set(_xb_all)          # pairs shot far apart in time
        if _bigmoon:
            _xb_all, _xb_pairs = set(), set()       # handled pair by pair below

        def _moon_of(t):
            if t in _tcm:
                return _tcm[t][0], _tcm[t][1], _tcm[t][2] * 1.05
            return cym, cxm, float(_Rseed) * 1.25          # unknown: a wider mask about the seed
        for lag in (1, 2):
            for i in range(len(secs) - lag):
                _a, _b = secs[i], secs[i + lag]
                if _bigmoon:
                    try:
                        _xl = bracket_link(stacks_half[_a], stacks_half[_b], sat_half[_a], sat_half[_b],
                                           _moon_of(_a), _moon_of(_b))
                    except Exception as _e:
                        progress.log(f"[warn] large-Moon link {_exp_name(_a)}<->{_exp_name(_b)} "
                                     f"failed ({_e})", None)
                        _xl = None
                    if _xl is not None:
                        _lm_used.append((_a, _b, _xl[0], _xl[1]))
                        pairs.append((i, i + lag, _xl[0], 1.0 / (_xl[1] + 0.25)))
                        continue
                    _lm_failed.append((_a, _b))
                    if (_a, _b) in _xb_gap:
                        continue        # shot far apart: no other link can be trusted
                if (_a, _b) in _xb_all:
                    if (_a, _b) not in _xb_pairs:
                        continue
                    try:
                        _xl = bracket_link(stacks_half[_a], stacks_half[_b], sat_half[_a], sat_half[_b],
                                           _moon_of(_a), _moon_of(_b))
                    except Exception as _e:
                        progress.log(f"[warn] bracket link {_exp_name(_a)}<->{_exp_name(_b)} "
                                     f"failed ({_e})", None)
                        _xl = None
                    if _xl is None:
                        _xb_failed.append((_a, _b))
                        continue
                    _xb_used.append((_a, _b, _xl[0], _xl[1]))
                    pairs.append((i, i + lag, _xl[0], 1.0 / (_xl[1] + 0.25)))
                    continue
                if _patch_all and not _bigmoon:
                    _patch_tried.add((_a, _b))
                    _wl = _wide_link(_a, _b)
                    if _wl is not None:
                        _wide_used.append((_a, _b, _wl[1], _wl[2]))
                        pairs.append((i, i + lag, _wl[0], 1.0 / (_wl[1] + 0.05)))
                        continue
                p1, p2 = prep_pair(_a, _b)
                if not _usable(p1) or not _usable(p2):
                    # NOTHING USABLE IN THE WINDOW (0.30.2, 2026-11-12): on a frame
                    # the corona fills, the window's signal threshold admits only
                    # the inner corona, which a long tier has clipped -- the tier
                    # was then placed with a neighbour's shift and its clipping
                    # contour printed as a ring. Linked from patches over the
                    # whole frame instead (patch_link).
                    _wl = None if ((_a, _b) in _patch_tried or _bigmoon) else _wide_link(_a, _b)
                    if _wl is not None:
                        _wide_used.append((_a, _b, _wl[1], _wl[2]))
                        pairs.append((i, i + lag, _wl[0], 1.0 / (_wl[1] + 0.05)))
                        del p1, p2
                        continue
                    for _t, _p in ((_a, p1), (_b, p2)):
                        if not _usable(_p):
                            _dead[_t] = _dead.get(_t, 0) + 1
                    del p1, p2
                    continue
                sh, err = _corr_pair(p1, p2)
                if not (np.isfinite(sh).all() and np.isfinite(err)):
                    continue
                if _pc_on:
                    # the Moon-free link, kept when it agrees with the
                    # Moon-included one to within the Moon's own possible travel
                    _pp = prep_pair(_a, _b, corona=True)
                    if _pp is not None and _usable(_pp[0]) and _usable(_pp[1]):
                        _shc, _errc = _corr_pair(_pp[0], _pp[1])
                        if np.isfinite(_shc).all() and np.isfinite(_errc):
                            _d = float(np.hypot(*(np.asarray(_shc, float) - np.asarray(sh, float))))
                            if os.environ.get("ECLIPSEFORGE_PAIR_DEBUG"):
                                progress.log(f"  pair {_exp_name(_a)}<->{_exp_name(_b)}: moon-incl "
                                             f"({sh[0]:+.2f},{sh[1]:+.2f}) err {err:.3f}; corona-only "
                                             f"({_shc[0]:+.2f},{_shc[1]:+.2f}) err {_errc:.3f}; d {_d:.2f}", None)
                            if _d <= PAIR_CORONA_TOL:
                                _pc_diff.append(_d)
                                sh, err = _shc, _errc
                                _pc_used += 1
                            else:
                                _pc_fell += 1
                    del _pp
                if _mf_on:
                    _rm = _moonfree_link(_a, _b)
                    _shm, _qm = (None, 0.0) if _rm is None else _rm
                    if _shm is None or not np.isfinite(_shm).all():
                        _mf_none += 1
                    elif _qm < MOONFREE_MIN_Q:
                        _mf_weak += 1
                        if os.environ.get("ECLIPSEFORGE_PAIR_DEBUG"):
                            progress.log(f"  pair {_exp_name(_a)}<->{_exp_name(_b)}: moon-free "
                                         f"({_shm[0]:+.2f},{_shm[1]:+.2f}) peak {_qm:.0f} too weak", None)
                    else:
                        _dt = (abs(_tt[_b] - _tt[_a]) if (_tt.get(_a) is not None
                                                          and _tt.get(_b) is not None) else 30.0)
                        # the Moon-included link is itself pulled by up to the Moon's travel,
                        # and on a long tier also by its saturation edge: twice the travel, +3
                        _tol = 3.0 + 2.0 * _vexp * _dt
                        _d = float(np.hypot(*(_shm - np.asarray(sh, float))))
                        if os.environ.get("ECLIPSEFORGE_PAIR_DEBUG"):
                            progress.log(f"  pair {_exp_name(_a)}<->{_exp_name(_b)}: moon-incl "
                                         f"({sh[0]:+.2f},{sh[1]:+.2f}); moon-free "
                                         f"({_shm[0]:+.2f},{_shm[1]:+.2f}) peak {_qm:.0f}; "
                                         f"d {_d:.2f}, tol {_tol:.1f}", None)
                        if _d <= _tol:
                            sh = _shm
                            _mf_used += 1
                            _mf_diff.append(_d)
                            _mf_tiers.update((_a, _b))
                        else:
                            _mf_fell += 1
                if _percentre:      # add back where the two windows were taken
                    sh = np.array([sh[0] + _org[_a][0] - _org[_b][0],
                                   sh[1] + _org[_a][1] - _org[_b][1]], float)
                pairs.append((i, i + lag, sh, 1.0 / (err + 0.05)))
        if _pc_on and (_pc_used or _pc_fell):
            _md = float(np.median(_pc_diff)) if _pc_diff else float("nan")
            progress.log(
                f"cross-tier links: {_pc_used}/{_pc_used + _pc_fell} on the corona alone "
                f"(Moon taken out), moved a median {_md:.2f} px (half-res) against the "
                f"Moon-included link"
                + (f"; {_pc_fell} disagreed by more than {PAIR_CORONA_TOL:g} px and kept "
                   f"the Moon-included link" if _pc_fell else ""), None)
            stats["align_corona_links"] = {"used": _pc_used, "fell_back": _pc_fell,
                                           "median_shift_px": round(_md, 3) if _pc_diff else None}
        if _mf_on and (_mf_used or _mf_fell or _mf_none or _mf_weak):
            _md = float(np.median(_mf_diff)) if _mf_diff else float("nan")
            progress.log(
                f"cross-tier links: {_mf_used} of {_mf_used + _mf_fell + _mf_none + _mf_weak} measured on the "
                f"corona clear of both Moons, moving them a median {_md:.2f} px (half-res) from the "
                f"Moon-included link"
                + (f"; {_mf_fell} disagreed by more than the Moon can have moved and kept the "
                   f"Moon-included link" if _mf_fell else "")
                + (f"; {_mf_none} had too little corona clear of the Moons" if _mf_none else "")
                + (f"; {_mf_weak} found no clear corona match and kept the Moon-included link"
                   if _mf_weak else ""), None)
            stats["align_moonfree_links"] = {"used": _mf_used, "fell_back": _mf_fell,
                                             "no_corona": _mf_none, "weak": _mf_weak,
                                             "median_shift_px": round(_md, 3) if _mf_diff else None}
        if _bigmoon:
            _np = sum(len(secs) - l for l in (1, 2) if len(secs) > l)
            progress.log(f"large Moon: {len(_lm_used)} of {_np} pairs linked on the coarse corona"
                         + (f"; {len(_lm_failed)} gave no clear match ("
                            + ", ".join(f"{_exp_name(x)}<->{_exp_name(y)}" for x, y in _lm_failed[:6])
                            + (" ..." if len(_lm_failed) > 6 else "") + ")" if _lm_failed else ""), None)
            stats["align_large_moon_links"] = [[_exp_name(x), _exp_name(y), round(float(sh[0]), 2),
                                                round(float(sh[1]), 2), round(float(d_), 2)]
                                               for x, y, sh, d_ in _lm_used]
        if _wide_used:
            progress.log(f"cross-tier links from patches over the whole frame: {len(_wide_used)} of "
                         f"{sum(len(secs) - l for l in (1, 2) if len(secs) > l)} pairs"
                         + ("" if _patch_all else " (nothing usable in the window)") + ": "
                         + ", ".join(f"{_exp_name(x)}<->{_exp_name(y)} ({np_} patches, "
                                     f"spread {q:.2f} px)" for x, y, q, np_ in _wide_used), None)
            stats["align_wide_links"] = [[_exp_name(x), _exp_name(y), round(q, 3), np_]
                                         for x, y, q, np_ in _wide_used]
        if _xb_all:
            progress.log(
                f"cross-bracket links (tiers shot more than {CROSS_BRACKET_GAP_S:g} s apart): "
                f"{len(_xb_used)} of {len(_xb_pairs)} measured on the corona clear of both Moons"
                + (": " + ", ".join(f"{_exp_name(x)}<->{_exp_name(y)} ({sh[0]:+.1f}, {sh[1]:+.1f}) px"
                                    for x, y, sh, _ in _xb_used) if _xb_used else "")
                + (f"; {len(_xb_all) - len(_xb_pairs)} other cross-bracket pairs left out"
                   if len(_xb_all) > len(_xb_pairs) else ""), None)
            if not _xb_used:
                progress.log("[warn] no cross-bracket link held: the brackets are tied only "
                             "through the prominences, if at all -- check the alignment", None)
            stats["align_bracket_links"] = [[_exp_name(x), _exp_name(y), round(float(sh[0]), 2),
                                             round(float(sh[1]), 2), round(d_, 2)]
                                            for x, y, sh, d_ in _xb_used]
        _wl_tiers = {x for x, _, _, _ in _wide_used} | {y for _, y, _, _ in _wide_used}
        _dead = {t: c for t, c in _dead.items() if t not in _wl_tiers}
        for _t in sorted(_dead):
            progress.log(f"[warn] {_exp_name(_t)}: no usable signal in the correlation "
                         f"window, not aligned by correlation", None)
        if _dead:
            stats["align_dead_tiers"] = [_exp_name(t) for t in sorted(_dead)]
        n = len(secs)
        ref = n // 2

        # --- prominence links -------------------------------------------------
        # Phase correlation ties tiers together through the corona, which is what
        # the fastest tiers do not have: at 1/4000 s there is a chromosphere ring,
        # a couple of prominences and almost nothing else, so the correlation has
        # little to lock onto and its answer for those tiers is the least reliable
        # one in the network. The prominences are the only high-SNR features those
        # frames share with the rest of the sequence -- and unlike the lunar limb
        # they are SOLAR, so they do not drift against the corona during totality.
        #
        # These go in as extra links in the same weighted least-squares solve
        # rather than overriding the correlation result, so where both are good
        # they average and where one is bad its weight carries the fact.
        _mtrack_line = None
        prom_links, prom_info = [], {}
        try:
            _pl_tiers = set(_wl_tiers)          # tiers tied by a patch link
        except NameError:
            _pl_tiers = set()
        if _bigmoon:
            # tied on the corona clear of the Moon: no prominence link either
            _pl_tiers |= {x for x, _, _, _ in _lm_used} | {y for _, y, _, _ in _lm_used}
        try:
            cov = {s: align.signal_coverage(stacks_half[s], sat_half[s],
                                            (slice(y0, y0 + S), slice(x0, x0 + S)))
                   for s in secs}
            # one limb fit, on the mid tier, reused for every tier's prominence
            # search: the Moon moves only a few px across the sequence and the
            # search band is 13% of R wide, so it tolerates that easily.
            # Try several seed radii, and several tiers, before giving up.
            #
            # A single 0.10 * min(shape) seed assumes the Moon fills about a fifth of
            # the short side. That is true of one telescope and one sensor; on a
            # compact camera at short focal length the same fraction lands somewhere else entirely, and
            # a bracket whose tiers are all short gives find_center a bright ring
            # rather than a disc to centre on. When this returned None the whole
            # prominence path was skipped with one line of log.
            _f = None
            _sd = _Rseed
            _cand = [mid] + [x for x in secs[::max(1, len(secs) // 4)] if x != mid]
            for _tier in _cand:
                for _frac in (1.0, 0.7, 1.4, 2.0):
                    try:
                        _t = fit_limb_rays(stacks_half[_tier], *_tier_seed(_tier, cym, cxm),
                                           _frac * _sd, decim=1)
                    except Exception:
                        _t = None
                    if _t is not None and _t[3] < 0.05 * _t[2]:
                        _f = _t
                        break
                if _f is not None:
                    if _tier != mid:
                        progress.log(f"prominence search: limb found on the "
                                     f"{_exp_name(_tier)} tier (middle tier failed)", None)
                    break
            if _f is None:
                raise RuntimeError(f"no limb fit on any of {len(_cand)} tiers "
                                   f"(seed radii 0.7-2.0x {_sd:.0f}px half-res)")
            cyp, cxp, R_half = _f[0], _f[1], _f[2]
            # anchor tier: the one whose prominences are clearest. Scored on the
            # data rather than fixed by index, so it adapts to how a given
            # sequence was exposed.
            progress.log(f"prominence search: limb cy {cyp:.0f} cx {cxp:.0f} "
                         f"R {R_half:.0f} (half-res), rms {_f[3]:.2f}", None)
            cand = []
            counts = []
            for i, s in enumerate(secs):
                a = align.find_prominences(stacks_half[s], cyp, cxp, R_half, n_max=6)
                counts.append(f"{_exp_name(s)}:{len(a)}")
                if len(a) >= 2:
                    cand.append((len(a), cov[s], i, a))
            progress.log("prominence anchors per tier: " + " ".join(counts), None)
            if not cand:
                progress.log("[warn] no tier with 2+ prominence anchors: corona "
                             "correlation only", None)
            if cand:
                cand.sort(reverse=True)
                _, _, pi, anchors = cand[0]
                p_ref = secs[pi]
                prom_info = {"tier": float(p_ref), "anchors": len(anchors),
                             "links": [], "used": 0}
                raw = []
                for i, s in enumerate(secs):
                    if i == pi:
                        continue
                    r = align.align_on_prominences(stacks_half[p_ref],
                                                   stacks_half[s], anchors,
                                                   R=R_half)
                    if r is None:
                        continue
                    dy, dx, spread, na_ = r
                    prom_info["links"].append(
                        {"sec": float(s), "dy": dy, "dx": dx,
                         "spread": spread, "n": na_})
                    # A prominence buried in inner-corona glare gives anchors that
                    # disagree with each other; that disagreement is the gate.
                    # align_on_prominences(ref, tgt) has the same sense as
                    # phase_cross_correlation(ref, tgt), so the link reads
                    # shift[tgt] - shift[ref], exactly like the correlation pairs.
                    # PROMINENCE LINKS FOLLOW THE MOON (2026-10-15). On the
                    # reference full run, with the tiers placed by moon-free corona
                    # links, every prominence link disagreed with that placement
                    # in proportion to the time between the two tiers: 0.39
                    # full-res px/s along the Moon's track, against a lunar track
                    # of 0.34 -- the anchors sit on the limb, where the Moon
                    # covers and uncovers them, and their windows hold the lunar
                    # edge. The 1/500 s link (25 s from its anchor tier) was the
                    # network's worst residual, 2.52 px half-res. So a tier that
                    # already has a moon-free corona link takes no prominence
                    # link; one without (too little clear corona) still does.
                    # ECLIPSEFORGE_PROM_KEEP=1 keeps them all (A/B).
                    # PATCH LINKS COUNT AS CLEAR OF THE MOON (2026-11-12). On a
                    # test set of two brackets shot a minute apart the patch links
                    # tied every tier from 1/125 s up on the corona (spread 0-0.3 px),
                    # but they did not enter _mf_tiers, so the prominence links went
                    # in as well -- and they read the Moon's travel between the
                    # brackets, 12/25 px half-res: network residual 21.85 px, the
                    # first bracket's tiers placed 2-5 px off the corona and the
                    # composite full of doubled arcs. A tier tied by a patch link
                    # takes no prominence link either.
                    _keep_all = os.environ.get("ECLIPSEFORGE_PROM_KEEP", "").strip() == "1"
                    if (not _keep_all and s in _pl_tiers and p_ref in _pl_tiers) or (
                            not _keep_all and _mf_on and s in _mf_tiers and p_ref in _mf_tiers):
                        prom_info["skipped_moonfree"] = prom_info.get("skipped_moonfree", 0) + 1
                        continue
                    # and none across more Moon travel than the anchors' own
                    # spread allows: the link reads that travel, not the corona
                    _dtp = (abs(_tt[s] - _tt[p_ref]) if (_tt.get(s) is not None
                                                          and _tt.get(p_ref) is not None) else None)
                    if (not _keep_all and _dtp is not None
                            and _dtp * _vexp / 1.5 > PROM_MAX_SPREAD):
                        prom_info["skipped_time"] = prom_info.get("skipped_time", 0) + 1
                        continue
                    if na_ >= 2 and spread <= PROM_MAX_SPREAD:
                        raw.append((pi, i, (dy, dx), 1.0 / (spread + 0.4)))
                if prom_info.get("skipped_time"):
                    progress.log(f"prominence links: {prom_info['skipped_time']} tier(s) too far in "
                                 f"time from the anchor tier take none (the Moon moves more than "
                                 f"{PROM_MAX_SPREAD:.1f} px half-res in between)", None)
                if prom_info.get("skipped_moonfree"):
                    progress.log(f"prominence links: {prom_info['skipped_moonfree']} tier(s) "
                                 f"already tied in on the corona clear of the Moon take none "
                                 f"(prominence links follow the Moon)", None)
                if not raw and not prom_info.get("skipped_moonfree"):
                    progress.log(f"[warn] prominence links rejected (anchor spread > "
                                 f"{PROM_MAX_SPREAD:.1f} px): corona correlation only", None)
                if raw:
                    # put the two weight families on a common scale so neither
                    # silently dominates just because of how its error is defined
                    mp = float(np.median([w for *_, w in raw]))
                    mc = float(np.median([w for *_, w in pairs]))
                    k = (mc / mp) if mp > 0 else 1.0
                    prom_links = [(i, j, sh, w * k * PROM_WEIGHT) for i, j, sh, w in raw]
                    prom_info["used"] = len(prom_links)
                    progress.log(
                        # "N/(n-1) tiers linked by them" read as coverage and was
                        # not: it counts LINKS, not tiers, so one test run
                        # said "11/11 tiers linked" on a bracket where five tiers
                        # had zero anchors. Say what the number is.
                        f"prominence anchors: {len(anchors)} on the "
                        f"{_exp_name(p_ref)} tier, giving {len(prom_links)} of "
                        f"{n - 1} possible links", None)
        except Exception as e:
            progress.log(f"[warn] prominence linking unavailable ({e}): "
                         f"corona correlation only", None)
        stats["prom_align"] = prom_info

        # LINKS CHECKED AGAINST THE MOON (2026-12-05). Every exposure is
        # stacked on its own reference frame, and in the common frame every
        # exposure's Moon has to lie where the Moon's own motion against the
        # corona puts it. So a link a[j] - a[i] must equal Moon_i - Moon_j (each
        # tier's limb fit, _tcm) plus the Moon's travel between the two tiers'
        # Moon moments. On a tripod test set (untracked, 4 brackets in
        # 2 min 47 s) the reference frames of 1/2 s f/5.6 (bracket 1) and of
        # 1/2 s f/4 at ISO 200 and 400 (bracket 2) lay 17 px (half-res) apart by
        # their Moons; the network contradicted itself by exactly 17 px on those
        # pairs and stopped the run; two links of +1168 and -1237 px had tied in
        # the 3 s tier. A link that disagrees with its Moons by more than
        # MOON_LINK_TOL + half the Moon's travel takes the Moons' value; a link
        # to a tier with no Moon fit (long, clipped tiers) is dropped when it is
        # longer than the tiers can lie apart (the Moons' spread + half a Moon
        # radius). Tiers whose links agree with their Moons -- every tracked set,
        # where the two agree to about a pixel -- are not touched.
        def _ref_t(k_):
            """the camera time (s) of exposure k_'s reference frame, or None"""
            try:
                _b = (quality.get(secs[k_]) or {}).get("best")
                _p = next((p_ for p_ in tiers[secs[k_]] if os.path.basename(p_) == _b), None)
                return _epoch(meta[_p]["ts"]) if _p is not None else None
            except Exception:
                return None
        _mchk_log, _mchk_rep, _mchk_drop = [], [], []
        try:
            _vh = np.asarray(_pfm_v, float) if _pfm_v is not None else None
            _vabs = float(np.hypot(*_vh)) if _vh is not None else float(_vexp)
            # each exposure's Moon: the limb fit on its stack, else (
            # 2026-12-05) its reference frame's own disc -- on the tripod set
            # the 0.98 s and 1.96 s stacks gave no limb fit while their
            # reference frames' discs (R 40.4, 37.7) were sound. Within 10 % of
            # the radius: a long exposure's clipped glare makes the Moon look a
            # few per cent smaller, a disc found on the glare itself is 3-6x.
            _Rm = float(np.median([_tcm[x][2] for x in _tcm])) if _tcm else float(_Rseed)
            _mpos, _msrc = {}, {}
            for x in secs:
                if x in _tcm and abs(_tcm[x][2] - _Rm) <= 0.10 * _Rm:
                    _mpos[x], _msrc[x] = _tcm[x], "stack"
                    continue
                _fd = ((quality.get(x) or {}).get("frame_discs") or {}).get((quality.get(x) or {}).get("best"))
                if _fd and _fd[2] and abs(float(_fd[2]) - _Rm) <= 0.10 * _Rm:
                    _mpos[x], _msrc[x] = (float(_fd[0]), float(_fd[1]), float(_fd[2])), "frame"
            _mok = [x for x in secs if x in _mpos]
            _mspread = (max(float(np.hypot(_mpos[x][0] - _mpos[y][0], _mpos[x][1] - _mpos[y][1]))
                            for x in _mok for y in _mok) if len(_mok) >= 2 else None)
            progress.log("Moons for checking the links: "
                         + (", ".join(f"{_exp_name(x)} {_msrc[x]}" for x in _mok) if _mok else "none")
                         + ((" (stack = limb fit on the exposure, frame = its reference frame's disc); none for "
                             + ", ".join(_exp_name(x) for x in secs if x not in _mpos))
                            if len(_mok) < len(secs) else ""), None)
            _mbound = (_mspread + 0.5 * _Rm + MOON_LINK_TOL) if _mspread is not None else None
        except Exception as _e:
            _mok, _mbound, _vh, _vabs = [], None, None, float(_vexp)
            progress.log(f"[odd] links not checked against the Moon ({_e})", None)

        def _moon_pred(i, j):
            a_, b_ = secs[i], secs[j]
            if a_ not in _mok or b_ not in _mok:
                return None, None
            p_ = np.array([_mpos[a_][0] - _mpos[b_][0], _mpos[a_][1] - _mpos[b_][1]], float)
            dt_ = ((_tt[b_] - _tt[a_]) if (_tt.get(a_) is not None and _tt.get(b_) is not None)
                   else None)
            if _vh is not None and dt_ is not None:
                p_ = p_ + _vh * dt_
                tol_ = MOON_LINK_TOL + 0.5 * _vabs * abs(dt_)
            else:
                tol_ = MOON_LINK_TOL + 1.5 * _vabs * (abs(dt_) if dt_ is not None else 60.0)
            # a reference frame's Moon is of that frame's moment, not the
            # exposure's: up to a few px of the Moon's travel more
            tol_ += 2.0 * sum(1 for x_ in (a_, b_) if _msrc.get(x_) == "frame")
            return p_, tol_

        def _check_links(L_, kind):
            out_ = []
            for i, j, sh, w in L_:
                sh = np.asarray(sh, float)
                if not np.isfinite(sh).all():
                    out_.append((i, j, sh, w))
                    continue
                p_, tol_ = _moon_pred(i, j)
                if p_ is not None:
                    d_ = float(np.hypot(*(sh - p_)))
                    _mchk_log.append((i, j, kind, sh, p_, d_, tol_))
                    if d_ > tol_:
                        _mchk_rep.append((i, j, kind, sh, p_, d_))
                        out_.append((i, j, p_, w))
                        continue
                elif _mbound is not None and float(np.hypot(*sh)) > _mbound:
                    _mchk_log.append((i, j, kind, sh, None, None, _mbound))
                    _mchk_drop.append((i, j, kind, sh))
                    continue
                else:
                    _mchk_log.append((i, j, kind, sh, None, None, None))
                out_.append((i, j, sh, w))
            return out_
        if _mok and len(_mok) >= 2:
            pairs = _check_links(pairs, "corona")
            prom_links = _check_links(prom_links, "prominence")
            for i, j, kind, sh, p_, d_ in _mchk_rep:
                progress.log(f"link {_exp_name(secs[i])}<->{_exp_name(secs[j])} ({kind}): measured "
                             f"({sh[0]:+.1f}, {sh[1]:+.1f}) px, the Moons give ({p_[0]:+.1f}, {p_[1]:+.1f}): "
                             f"{d_:.1f} px off, the Moons' value used", None)
            for i, j, kind, sh in _mchk_drop:
                progress.log(f"link {_exp_name(secs[i])}<->{_exp_name(secs[j])} ({kind}): "
                             f"({sh[0]:+.1f}, {sh[1]:+.1f}) px, longer than the exposures can lie apart "
                             f"({_mbound:.0f} px by their Moons): left out", None)
            stats["align_moon_check"] = {"replaced": len(_mchk_rep), "dropped": len(_mchk_drop),
                                         "tiers_with_moon": len(_mok), "bound_px": (round(_mbound, 1)
                                                                                   if _mbound else None)}

        # Every link is checked before it can enter the solve. One non-finite shift
        # or weight makes the whole least-squares problem unsolvable, and the error
        # LAPACK raises names neither the tier nor the reason.
        # A GROUP OF EXPOSURES WITH NO LINK TO THE REST (0.32.0). Least squares
        # hands a group that hangs together but is tied to nothing else its
        # minimum-norm answer -- zero -- which looks like a result and is not: on
        # a test set three long exposures sat about 10 px (half-res) off that
        # way, without a word in the log. Such a group is now tied in with one
        # measured link to the main network (the coarse, Moon-masked link, the
        # nearest exposures first); if none holds it takes the shift of the tier
        # nearest in time, and the log says so. A network that is connected --
        # every set this was checked on -- is not touched.
        _bridges = []
        try:
            def _valid(L_):
                return [(i, j, sh, w) for i, j, sh, w in L_ if np.isfinite(w) and np.isfinite(sh).all()]

            def _comps(L_):
                par = list(range(n))

                def _f(x):
                    while par[x] != x:
                        par[x] = par[par[x]]
                        x = par[x]
                    return x
                for i, j, _, _ in L_:
                    par[_f(i)] = _f(j)
                return [_f(k_) for k_ in range(n)]
            _tried = set()
            for _round in range(n):
                _lk = _valid(pairs + _bridges + prom_links)
                _touch = sorted({i for i, _, _, _ in _lk} | {j for _, j, _, _ in _lk})
                if len(_touch) < 2:
                    break
                _cp = _comps(_lk)
                _sizes = {}
                for k_ in _touch:
                    _sizes[_cp[k_]] = _sizes.get(_cp[k_], 0) + 1
                _main = _cp[ref] if ref in _touch else max(_sizes, key=_sizes.get)
                _grp = {}
                for k_ in _touch:
                    if _cp[k_] != _main:
                        _grp.setdefault(_cp[k_], []).append(k_)
                if not _grp:
                    break
                _made = False
                for _g in _grp.values():
                    _cn = sorted((abs(i - j), i, j) for i in _g for j in _touch if _cp[j] == _main)
                    _got = None
                    for _, i, j in _cn[:6]:
                        lo, hi = min(i, j), max(i, j)
                        if (lo, hi) in _tried:
                            continue
                        _tried.add((lo, hi))
                        try:
                            _xl = bracket_link(stacks_half[secs[lo]], stacks_half[secs[hi]],
                                               sat_half[secs[lo]], sat_half[secs[hi]],
                                               _moon_of(secs[lo]), _moon_of(secs[hi]))
                        except Exception:
                            _xl = None
                        if _xl is not None and np.isfinite(_xl[0]).all():
                            _got = (lo, hi, np.asarray(_xl[0], float), 1.0 / (float(_xl[1]) + 0.25))
                            # checked against the Moons like every other link
                            # (a +1168 px bridge tied in a 3 s tier on a tripod set)
                            _ck = _check_links([_got], "bridge") if (_mok and len(_mok) >= 2) else [_got]
                            if not _ck:
                                progress.log(f"link {_exp_name(secs[lo])}<->{_exp_name(secs[hi])} (bridge): "
                                             f"({_got[2][0]:+.1f}, {_got[2][1]:+.1f}) px, longer than the "
                                             f"exposures can lie apart: left out", None)
                                _got = None
                                continue
                            if not np.allclose(_ck[0][2], _got[2]):
                                progress.log(f"link {_exp_name(secs[lo])}<->{_exp_name(secs[hi])} (bridge): "
                                             f"measured ({_got[2][0]:+.1f}, {_got[2][1]:+.1f}) px, the Moons "
                                             f"give ({_ck[0][2][0]:+.1f}, {_ck[0][2][1]:+.1f}): the Moons' "
                                             f"value used", None)
                            _got = _ck[0]
                            break
                    _names = ", ".join(_exp_name(secs[k_]) for k_ in _g)
                    if _got is not None:
                        _bridges.append(_got)
                        progress.log(f"exposure group {_names} had no link to the other exposures: tied in "
                                     f"through {_exp_name(secs[_got[0]])}<->{_exp_name(secs[_got[1]])} "
                                     f"({_got[2][0]:+.1f}, {_got[2][1]:+.1f}) px", None)
                        stats.setdefault("align_bridged", []).append(
                            [_names, _exp_name(secs[_got[0]]), _exp_name(secs[_got[1]]),
                             round(float(_got[2][0]), 2), round(float(_got[2][1]), 2)])
                        _made = True
                    else:
                        _mn = [k_ for k_ in _touch if _cp[k_] == _main]
                        if _tt_real and all(tier_time.get(secs[t]) is not None for t in _mn + _g):
                            i, j = min(((a_, b_) for a_ in _g for b_ in _mn),
                                       key=lambda q: (abs(tier_time[secs[q[0]]] - tier_time[secs[q[1]]]),
                                                      abs(q[0] - q[1])))
                        else:
                            i, j = min(((a_, b_) for a_ in _g for b_ in _mn), key=lambda q: abs(q[0] - q[1]))
                        _pm, _ = _moon_pred(min(i, j), max(i, j))
                        if _pm is not None:
                            _bridges.append((min(i, j), max(i, j), _pm, 1.0))
                            progress.log(f"[warn] {_names}: no usable alignment link, placed by the Moons "
                                         f"against {_exp_name(secs[j])} (the group had no link to the other "
                                         f"exposures)", None)
                        else:
                            _bridges.append((min(i, j), max(i, j), np.zeros(2), 1.0))
                            progress.log(f"[warn] {_names}: no usable alignment link, shift taken from "
                                         f"{_exp_name(secs[j])} (the group had no link to the other exposures)", None)
                        stats.setdefault("align_floating", []).append(_names)
                        _made = True
                if not _made:
                    break
        except Exception as _e:
            _bridges = []
            progress.log(f"[warn] check for unlinked exposure groups failed ({_e})", None)
        # AN EXPOSURE WITH NO LINK AT ALL, PLACED BY ITS MOON (2026-12-05).
        # The group search above only sees exposures that hold at least one
        # link; one with none took a neighbour's shift below. On a tripod test
        # set re-pointed by hand between brackets, the 3.92 s and 7.84 s
        # exposures (reference frames from the second bracket) took the 0.5 s
        # shift (first bracket): their Moons lay about 680 px (half-res) away
        # and the run stopped on Moon edges 1386 px apart. With its own Moon
        # and a linked exposure's Moon, it is placed by the two Moons.
        try:
            if _mok and len(_mok) >= 2:
                _lk0 = _valid(pairs + _bridges + prom_links)
                _tch = {i for i, _, _, _ in _lk0} | {j for _, j, _, _ in _lk0}
                for i in range(n):
                    if i in _tch or secs[i] not in _mok:
                        continue
                    _cand = [t for t in _tch if secs[t] in _mok]
                    if not _cand:
                        break
                    k = min(_cand, key=lambda t: (abs(_ref_t(t) - _ref_t(i))
                                                  if _ref_t(t) is not None and _ref_t(i) is not None else 0.0,
                                                  abs(t - i)))
                    _pm, _ = _moon_pred(min(i, k), max(i, k))
                    if _pm is None:
                        continue
                    _bridges.append((min(i, k), max(i, k), _pm, 1.0))
                    _tch.add(i)
                    progress.log(f"[warn] {_exp_name(secs[i])}: no alignment link, placed by the Moons "
                                 f"against {_exp_name(secs[k])}", None)
                    stats.setdefault("align_floating", []).append(_exp_name(secs[i]))
        except NameError:
            pass
        except Exception as _e:
            progress.log(f"[odd] exposures without links not placed by the Moons ({_e})", None)
        pairs = pairs + _bridges
        _links = [(i, j, sh, w) for i, j, sh, w in pairs + prom_links
                  if np.isfinite(w) and np.isfinite(sh).all()]
        _drop = len(pairs) + len(prom_links) - len(_links)
        if _drop:
            progress.log(f"[warn] {_drop} alignment link(s) discarded as non-finite", None)
        A, by, bx, ws = [], [], [], []
        for i, j, sh, w in _links:
            row = np.zeros(n); row[j] = 1; row[i] = -1
            A.append(row); by.append(sh[0]); bx.append(sh[1]); ws.append(w)
        row = np.zeros(n); row[ref] = 1
        A.append(row); by.append(0); bx.append(0); ws.append(100.0)
        A = np.array(A); ws = np.array(ws)
        Aw = A * ws[:, None]
        try:
            ay = np.linalg.lstsq(Aw, np.array(by) * ws, rcond=None)[0]
            ax = np.linalg.lstsq(Aw, np.array(bx) * ws, rcond=None)[0]
        except np.linalg.LinAlgError as e:
            progress.log(f"[fail] alignment network not solved ({e}): no cross-tier "
                         f"shift applied", None)
            stats["align_failed"] = str(e)
            raise RunStopped(
                "Stopped: the alignment between the exposures could not be solved, so they would "
                "be merged without being placed on each other. Check the frames in 1 Images "
                "(Frames) for ones that do not belong, then start again.")
        ay = np.nan_to_num(ay, nan=0.0, posinf=0.0, neginf=0.0)
        ax = np.nan_to_num(ax, nan=0.0, posinf=0.0, neginf=0.0)
        # A tier nothing could link to is not solved for -- least squares would hand
        # back a minimum-norm number for it, which looks like an answer and is not.
        # It takes the shift of the nearest tier that WAS linked: the Moon moves a
        # few px across a whole bracket, so a neighbour's shift is right to within
        # far less than the error of inventing one.
        _linked = sorted({i for i, j, _, _ in _links} | {j for i, j, _, _ in _links})
        if _linked and len(_linked) < n:
            for i in range(n):
                if i not in _linked:
                    # nearest in TIME when the stamps are real (a neighbour in exposure
                    # can be another bracket, shot a minute later with the framing moved)
                    # (2026-12-05) nearest by the reference frames' times
                    # first: each exposure is stacked on its reference frame, and
                    # a camera re-pointed between brackets moves with them
                    if _ref_t(i) is not None and all(_ref_t(t) is not None for t in _linked):
                        k = min(_linked, key=lambda t: (abs(_ref_t(t) - _ref_t(i)), abs(t - i)))
                    elif _tt_real and all(tier_time.get(secs[t]) is not None for t in _linked + [i]):
                        k = min(_linked, key=lambda t: (abs(tier_time[secs[t]] - tier_time[secs[i]]),
                                                        abs(t - i)))
                    else:
                        k = min(_linked, key=lambda t: abs(t - i))
                    ay[i], ax[i] = ay[k], ax[k]
                    progress.log(f"[warn] {_exp_name(secs[i])}: no usable alignment link, "
                                 f"shift taken from {_exp_name(secs[k])}",
                                 None)
        elif not _linked:
            progress.log("[fail] no tier linked to any other: tiers merged unshifted", None)
            raise RunStopped(
                "Stopped: no exposure could be aligned to any other, so they would be merged "
                "without being placed on each other. This happens when the frames do not show "
                "the same corona (clouds, another scene) or when there is too little corona in "
                "them. Check the frames in 1 Images (Frames), then start again.")
        abs_shift = {s: (float(ay[i]), float(ax[i])) for i, s in enumerate(secs)}
    # both axes: a network that is perfect in y and 15px inconsistent in x used
    # to report a residual of 0. A[:-1] is empty when every frame shares one
    # shutter speed (no lag pairs, no prominence links), which made .max() raise.
    if len(A) > 1:
        _ry = np.abs(A[:-1] @ ay - np.array(by[:-1]))
        _rx = np.abs(A[:-1] @ ax - np.array(bx[:-1]))
        res = float(np.maximum(_ry, _rx).max())
        if os.environ.get("ECLIPSEFORGE_PAIR_DEBUG"):
          try:
            _np = len(A) - 1
            for _b in range(_np):
                _ix = [k for k in range(n) if abs(A[_b][k]) > 0.5]
                if len(_ix) >= 2:
                    _kind = "corona" if _b < len(_links) - len(prom_links) else "prominence"
                    progress.log(f"  link {_exp_name(secs[_ix[0]])}<->{_exp_name(secs[_ix[-1]])} "
                                 f"({_kind}): residual ({_ry[_b]:.2f}, {_rx[_b]:.2f})", None)
          except Exception:
            pass
    else:
        res = 0.0
    progress.log(f"alignment network residual max {res:.2f}px (half-res)", 0.5)
    stats["align_residual"] = res
    # EVERY LINK IN THE LOG (2026-12-05): measured, what the two Moons
    # give, and what the solve left of it -- so a stop on contradicting links
    # can be read off the log (a tripod set stopped with "inconsistent by 17
    # px" and no link value anywhere).
    try:
        if len(A) > 1:
            _rows = []
            for _b in range(len(A) - 1):
                _ix = [k for k in range(n) if abs(A[_b][k]) > 0.5]
                if len(_ix) != 2:
                    continue
                i_, j_ = (_ix[0], _ix[1]) if A[_b][_ix[1]] > 0 else (_ix[1], _ix[0])
                try:
                    _pm, _ = _moon_pred(i_, j_)
                except NameError:
                    _pm = None
                _rows.append(f"  {_exp_name(secs[i_])}<->{_exp_name(secs[j_])}: ({by[_b]:+.1f}, {bx[_b]:+.1f})"
                             + (f", Moons ({_pm[0]:+.1f}, {_pm[1]:+.1f})" if _pm is not None else ", Moons -")
                             + f", left {max(_ry[_b], _rx[_b]):.1f}")
            if _rows:
                progress.log(f"links between the exposures (half-res px: measured, from the Moons, "
                             f"left after the solve), {len(_rows)}:", None)
                for _r in _rows:
                    progress.log(_r, None)
    except Exception as _e:
        progress.log(f"[odd] link list not written ({_e})", None)
    # THE EXPOSURES LAID ON EACH OTHER ONCE MORE, ON THE CORONA (2026-11-27).
    # Measured on the tier stacks of a 120 mm untracked set whose links had
    # failed (residual 2.66 px above): the 1 s stack lay 5.8 px (full-res)
    # off the 1/8 s stack, the corona's match 0.70 as placed and 0.98 moved
    # there; the exposures then differed by up to 16 % round the Moon where
    # one takes over, 3.5 % re-aligned. Each exposure is compared with its
    # neighbour toward the middle one (_corona_polish) and moved only when the
    # corona fits clearly better at least 1.5 px (half-res) away: a set whose
    # exposures already lie on each other is not touched.
    # ECLIPSEFORGE_NO_POLISH=1 switches it off.
    # NOT FOR FRAMES KEPT AS THEIR WRITER REGISTERED THEM (2026-12-07): a FITS
    # set registered by another program moved by up to 45 px here (five
    # exposures, matches 0.52-0.98), its exposures' Moons then 50 px apart:
    # two Moon edges and rings. "Keep" means no alignment, this one included.
    if (not _sub and not _keep_reg and len(secs) >= 2
            and os.environ.get("ECLIPSEFORGE_NO_POLISH", "") in ("", "0")):
        try:
            _mi = secs.index(mid)
            _pol, _poor = {}, []
            for _i in list(range(_mi + 1, len(secs))) + list(range(_mi - 1, -1, -1)):
                _r = _i - 1 if _i > _mi else _i + 1
                _si, _sr = secs[_i], secs[_r]
                _d0 = (abs_shift[_si][0] - abs_shift[_sr][0], abs_shift[_si][1] - abs_shift[_sr][1])
                _q = _corona_polish(stacks_half[_sr], sat_half[_sr], stacks_half[_si], sat_half[_si],
                                    cym - abs_shift[_sr][0], cxm - abs_shift[_sr][1], _Rseed, _d0)
                if _q is None:
                    continue
                _mv = float(np.hypot(_q["dy"], _q["dx"]))
                if (not _q["border"] and _mv >= 1.5 and _q["c1"] - _q["c0"] >= 0.03 and _q["c1"] >= 0.4):
                    abs_shift[_si] = (abs_shift[_si][0] + _q["dy"], abs_shift[_si][1] + _q["dx"])
                    _pol[_si] = {"dy": round(_q["dy"], 2), "dx": round(_q["dx"], 2),
                                 "match": [round(_q["c0"], 3), round(_q["c1"], 3)]}
                elif max(_q["c0"], _q["c1"]) < 0.3 and res > 1.5:
                    _poor.append((_sr, _si, max(_q["c0"], _q["c1"])))
            if _pol:
                stats["align_polish"] = {("%g" % k): v for k, v in _pol.items()}
                progress.log("exposures re-aligned on the corona: " + ", ".join(
                    f"{_exp_name(k)} by {2 * np.hypot(v['dy'], v['dx']):.1f} px "
                    f"(match {v['match'][0]:.2f} -> {v['match'][1]:.2f})" for k, v in _pol.items()), None)
            for _a, _b, _c in _poor:
                progress.log(f"[warn] the {_exp_name(_a)} and {_exp_name(_b)} exposures match poorly on the "
                             f"corona ({_c:.2f}): they may not lie on each other", None)
        except Exception as _e:
            progress.log(f"[warn] corona re-alignment skipped ({_e})", None)
    # HDR PER BRACKET (2026-10-16): a bracket's own merge goes straight into
    # the main run's frame, so its HDR needs no second resample. The tiers keep
    # this bracket's own placement relative to each other (the network above)
    # and the bracket moves as a whole by ONE offset, measured moon-free
    # against the main run's stacks of the same exposures. cym/cxm are the
    # Moon in the merge frame from here on (the ring samples, LDIC); the
    # per-tier limb fits below are seeded in the tiers' own frame.
    _cym_seed, _cxm_seed = cym, cxm
    if _sub:
        from .bracketmode import bracket_offset as _boff
        _g, _ginfo = _boff(stacks_half, sat_half, abs_shift, secs, _sub["ref"], progress)
        stats["bracket_offset"] = _ginfo
        if _g is None:
            raise RuntimeError("bracket not placed on the main frame: " + str(_ginfo.get("why")))
        abs_shift = {s_: (abs_shift[s_][0] + _g[0], abs_shift[s_][1] + _g[1]) for s_ in secs}
        cym, cxm = _cym_seed + abs_shift[mid][0], _cxm_seed + abs_shift[mid][1]

    # A RESIDUAL THIS LARGE IS A FAILED ALIGNMENT, NOT A STATISTIC.
    #
    # A long-focal-length test set (0.20.1) reported
    #
    #     alignment network residual max 512.09px (half-res)
    #
    # -- 1024 px full-res, about twice the lunar radius -- and the run carried
    # on to "ready" with nothing to say it had failed. Downstream the report
    # then showed a 226 px per-tier limb spread against a 4 px radius spread,
    # a 32.8 px limb-fit rms, a 69 px limb ramp, and shifts of 108 and 118 px on
    # two tiers whose own log lines said they could not be aligned at all.
    #
    # The unlinked-tier fallback above cannot help here: those tiers WERE
    # linked. The links themselves contradict each other, which is what a large
    # residual means -- least squares returns the best compromise between
    # mutually impossible constraints and it looks like an answer.
    #
    # There is no repair to make automatically: which link is wrong is exactly
    # what is unknown. So this says so, unmistakably, and names the worst
    # offenders so the cause is findable. The threshold is a fraction of the
    # lunar radius, because a shift error only matters relative to the subject.
    _rseed = float(stats.get("R_seed_half") or 0.0)
    _tol = max(0.05 * _rseed, 6.0) if _rseed > 0 else 20.0
    if res > _tol and len(A) > 1:
        _bad = np.argsort(np.maximum(_ry, _rx))[::-1][:3]
        _who = []
        for _b in _bad:
            _row = A[int(_b)]
            _ix = [k for k in range(n) if abs(_row[k]) > 0.5]
            if len(_ix) >= 2:
                _who.append("%s<->%s (%.0fpx)"
                            % (_exp_name(secs[_ix[0]]), _exp_name(secs[_ix[-1]]),
                               max(_ry[int(_b)], _rx[int(_b)])))
        progress.log(
            "[fail] cross-tier alignment failed: network inconsistent by "
            "%.0f px (half-res, %.0f px full-res), tolerance %.0f px; "
            "worst: %s"
            % (res, 2 * res, _tol, "; ".join(_who) or "unidentified"), None)
        stats["align_failed"] = round(float(res), 1)
        stats["align_tolerance"] = round(float(_tol), 1)
        # A FAILURE STOPS THE RUN (2026-11-14): carrying on merged tiers at
        # shifts the network itself says are wrong, and the result was a ghost
        # image with a red line in a long log as the only sign.
        raise RunStopped(
            f"Stopped: the exposures could not be aligned to each other. The alignment contradicts "
            f"itself by {2 * res:.0f} px (allowed {2 * _tol:.0f} px), worst between "
            f"{'; '.join(_who) or 'exposures not identified'}. Usually one exposure shows another "
            f"scene or framing: a stray frame, a frame from another bracket or shoot, or frames "
            f"grouped wrongly. Check those exposures in 1 Images (Frames) and switch off what does "
            f"not belong; if Tiers is not \"By shutter speed\", try that. Then start again.")

    # ONLY REGISTER THE RING SAMPLES IF THE SHIFTS ARE WORTH TRUSTING.
    #
    # The pedestal, the per-tier radial check and the LDIC fit read each tier at
    # its own position from 0.22.76 on -- see _ring_sample, which is the right
    # thing to do and measurably so. But it makes those three estimators DEPEND
    # on abs_shift, where before they ignored it, and abs_shift is not always a
    # measurement: when the link network contradicts itself, least squares still
    # returns a number and the warning above is the only sign of it.
    #
    # Found by measuring rather than by reasoning: on a synthetic bracket whose
    # corona is too smooth for the 25 px correlation to lock onto, the network
    # returned 9 px of residual against a true 1.5 px, and feeding those shifts
    # to the LDIC fit made its spurious k spread WORSE than ignoring them. Where
    # the shifts are noise, the old behaviour is the safer one -- every tier
    # sampled in the same place is at least a consistent error.
    #
    # So the registration follows the alignment's own verdict. A run that prints
    # the alignment-failed warning gets the pre-0.22.76 sampling, and says so.
    _reg_shift = dict(abs_shift)
    if os.environ.get("ECLIPSEFORGE_NO_REGSAMPLE") == "1":
        # THE WAY BACK. This is the one switch that reproduces the pre-0.22.76
        # merge exactly: every tier sampled in the same frame, as it was. It
        # exists because "the ring was not there in the last version" is a
        # claim that needs an A/B on the SAME data, not an argument.
        _reg_shift = {s_: (0.0, 0.0) for s_ in secs}
        progress.log("ring sampling unregistered (ECLIPSEFORGE_NO_REGSAMPLE=1)", None)
    elif "align_failed" in stats:
        _reg_shift = {s: (0.0, 0.0) for s in secs}
        progress.log("[warn] ring sampling unregistered: alignment shifts failed "
                     "their consistency check", None)

    # TIERS COMPARED WHERE THEY OVERLAP ON THE SKY (2026-11-27). The links
    # below divide one tier stack by another pixel by pixel, each in its own
    # frame. That holds while the tiers sit together (a tracked mount: 22 px
    # apart on the reference set, a small fraction of the Moon). On an
    # untracked 120 mm set the tiers lie about 210 half-res px apart, three
    # Moon radii: the links compared different parts of the sky and read
    # 0.839 and 0.870 of the exposure ratio, the network disagreed with
    # itself by 10 %, the linear-fit chain set the shortest tier 21 % too
    # bright, and the hand-overs between exposures printed two rings round
    # the Moon (with either merge weight). Measured on that run's own tier
    # stacks, placed by their alignment shifts: 1.011 and 0.941, and the
    # two-step link 0.946 agrees with their product (0.951). When the tiers
    # lie more than 0.15 Moon radii apart, each pair is now compared with the
    # second tier moved onto the first; tiers that sit together are compared
    # exactly as before.
    _link_shift = None
    try:
        _lsd = max(float(np.hypot(_reg_shift[a_][0] - _reg_shift[b_][0], _reg_shift[a_][1] - _reg_shift[b_][1]))
                   for a_ in secs for b_ in secs)
        if _lsd > 0.15 * float(_Rseed):
            _link_shift = {s_: (float(_reg_shift[s_][0]), float(_reg_shift[s_][1])) for s_ in secs}
            progress.log(f"photometric links measured with the tiers placed on each other "
                         f"(up to {2 * _lsd:.0f} px apart, full-res)", None)
    except Exception:
        _link_shift = None

    # --- photometric calibration ---
    cal = {mid: 1.0}
    logf = np.zeros(n)
    ratios = []
    # kept so the per-channel check below can be fitted on exactly these pixels
    _links_good = [None] * (n - 1)
    #: (log ratio, px) per adjacent link, or None where it was rejected.
    #: `ratios` cannot carry that distinction -- a rejected link and a
    #: link that measured exactly 1.000 both land on 0.0 there.
    _lag1 = [None] * (n - 1)
    def _measure_link(i, j, keep_good=True):
        """log(ratio) between two tiers' per-second signal, or None.

        Pulled out of the lag-1 loop so the network solve can ask for
        i -> i+2 as well. The measurement is unchanged; what was
        `ratios.append(0.0); continue` is now `return None`, so a
        caller can tell a rejected link from one that measured 0.
        """
        a = stacks_half[secs[i]] / secs[i]
        b = stacks_half[secs[j]] / secs[j]
        _sj = sat_half[secs[j]]
        if _link_shift:
            # tier j moved onto tier i (see _link_shift above)
            _d = (_link_shift[secs[j]][0] - _link_shift[secs[i]][0],
                  _link_shift[secs[j]][1] - _link_shift[secs[i]][1])
            b = ndimage.shift(b, _d, order=1, mode="nearest")
            _sj = ndimage.shift(_sj.astype(np.float32), _d, order=0, mode="nearest") > 0.5
        m = ~ndimage.binary_dilation(_sj, iterations=6)
        if _link_shift and _repointed:
            # re-pointed camera: only where the moved exposure has data of its own
            m &= _shift_cover(b.shape, _d, 8)

        # Compare the two tiers only where BOTH of them actually detected
        # something, judged against each tier's own sky noise.
        #
        # This used to take the brightest 20% of the frame, which is corona only
        # when the corona fills the frame. On a short bracket whose corona
        # reaches 1.6 R in a 18 MP frame the top 20% is mostly sky, so the
        # median ratio was measured on noise, came out 0.13-0.39, and every link
        # was rejected as implausible -- leaving every tier at exactly 1.000 and
        # the merge relying on shutter speeds alone.
        def _floor(x):
            sk = (x[m] if m.any() else x.ravel())[::7]
            md = float(np.median(sk))
            return md + 5.0 * 1.4826 * float(np.median(np.abs(sk - md)))
        good = m & (a > _floor(a)) & (b > _floor(b))
        if keep_good:
            _links_good[i] = good
        if good.sum() < 1000:
            progress.log(f"[warn] photometric link {_exp_name(secs[i])}->"
                         f"{_exp_name(secs[j])}: only {int(good.sum())} px with signal "
                         f"in both, exposure time used", None)
            return None
        # REVERTED IN 0.16.2. Read this before changing it again.
        #
        # 0.16.0 replaced this median with sum(b[m])/sum(a[m]) -- no
        # data-dependent selection -- because selecting on a tier's own noise
        # biases that tier upward inside the selection, and the error is
        # one-sided so it compounds down a long chain. That reasoning is still
        # correct, and on synthetic tier pairs whose true ratio is 1.000 the
        # sum estimator returned 1.0015 over nine links against this one's
        # 0.785.
        #
        # It was still wrong, because the synthetic scene was not a real frame.
        # On the reference bracket (8100x5357, corona to 4 R, so most of the
        # picture is sky) the sums are dominated by sky area rather than by
        # corona, and at the short end the sky carries no signal to ratio. The
        # first three links flipped from 0.833/0.910/1.009 to
        # 1.307/1.177/1.091 -- an over-correction in the OPPOSITE direction --
        # and the shortest tier's factor fell from 1.273 to 0.571:
        #
        #                       0.14.5    0.16.1
        #     1/4000s            1.273     0.571
        #     1/2000s            1.061     0.746
        #     1/500s             0.965     0.878
        #     ...
        #     1.6s               1.158     1.326
        #
        #     disagreement rim   2 px      128 px
        #     limb variance      0.072     0.255
        #
        # 128 px of tier disagreement outside the limb is the bright rim, and
        # it is visible in MGN, NAFE and FNRGF. So: the old estimator is biased,
        # the new one is worse on real data, and neither is right.
        #
        # WHAT A REPLACEMENT HAS TO DO. Take the ratio over a region chosen
        # GEOMETRICALLY -- an annulus a little outside the limb, where both
        # tiers of a pair have real signal -- so that the selection depends on
        # neither tier's noise and the sky cannot dominate the sum. And it has
        # to be validated on the reference bracket AND on a wide-field FITS set
        # before it ships, not on synthetics alone. That was the actual mistake
        # here: a change to the core merge went out on simulated evidence.
        lr = float(np.log(np.median(b[good] / np.maximum(a[good], 1e-6))))
        if abs(lr) > np.log(2.5):
            # a tier cannot really be 2.5x off its own exposure time; this means
            # the comparison region is noise, not signal (very short tiers) --
            # trust the shutter speed instead of the measurement
            progress.log(f"[warn] photometric link {_exp_name(secs[i])}->"
                         f"{_exp_name(secs[j])} rejected (x{np.exp(lr):.2f} "
                         f"over {int(good.sum())} px), exposure time used", None)
            return None
        return lr, int(good.sum())

    for i in range(n - 1):
        _r = _measure_link(i, i + 1)
        _lag1[i] = _r
        ratios.append(0.0 if _r is None else _r[0])
    # --- chain, or network -------------------------------------------------
    #
    # THE CHAIN is what this has always done: walk out from the middle tier
    # adding one measured link at a time. It uses each link exactly once, so a
    # link that is off by 3% moves every tier beyond it by 3%, and the errors
    # compound in one direction down the ladder. With only adjacent links
    # measured there is nothing else it could do -- there is no redundancy to
    # average over.
    #
    # THE NETWORK measures i -> i+2 as well and solves all of them together by
    # weighted least squares, minimising
    #
    #     sum_k  w_k * (logf[j_k] - logf[i_k] - lr_k)^2
    #
    # with logf[ref] pinned. Now each tier is constrained by up to four links
    # instead of two, and a single bad one is outvoted rather than propagated.
    # Where the lag-2 links are all rejected this reduces to the chain exactly,
    # which is the honest reason it is offered as a SETTING and not forced: on
    # a bracket with no redundancy the two are the same computation, and on one
    # where the solve misbehaves the chain is a known-good fallback.
    #
    # Same shape as the alignment network above, and for the same reason.
    _solve = str(photo_solve or "chain").strip().lower()
    if _solve not in ("chain", "network"):
        _solve = "chain"
    _net = None
    if _solve == "network" and n >= 3:
        _lag2 = []
        for i in range(n - 2):
            _r = _measure_link(i, i + 2, keep_good=False)
            if _r is not None:
                _lag2.append((i, i + 2, _r[0], _r[1]))
        _all = [(i, i + 1, v[0], v[1]) for i, v in enumerate(_lag1)
                if v is not None] + _lag2
        _sol, _res = _solve_photo_network(n, _all, ref)
        if _sol is None:
            progress.log("[warn] photometric network not solvable, chain used", None)
        else:
            logf = _sol
            _net = {"links": len(_all), "lag2": len(_lag2),
                    "resid_pct": [round(100.0 * (np.exp(r) - 1.0), 3)
                                  for r in _res]}
        if _net is None:
            progress.log(f"photometric solve: no redundancy ({len(_lag2)} two-step "
                         f"link(s)), chain used", None)
            _solve = "chain"
    if _net is None:
        for i in range(ref, n - 1):
            logf[i + 1] = logf[i] + ratios[i]
        for i in range(ref, 0, -1):
            logf[i - 1] = logf[i] - ratios[i - 1]
    cal = {s: float(np.exp(logf[i])) for i, s in enumerate(secs)}
    stats["photo_solve"] = _solve
    if _net is not None:
        stats["photo_network"] = _net
        _rp = np.abs(np.asarray(_net["resid_pct"], float))
        # THE RESIDUAL IS THE POINT. A chain reproduces every link exactly by
        # construction, so residuals near zero here mean the solve found no
        # disagreement to arbitrate and the two paths agree; residuals of a few
        # percent mean the links genuinely disagreed and the network is the one
        # averaging them instead of picking a path through them.
        progress.log(
            f"photometric solve: network over {_net['links']} links "
            f"({_net['lag2']} two-step), residual median "
            f"{np.median(_rp):.2f}%, worst {_rp.max():.2f}%", None)

    # --- the pedestal every tier shares ---
    # Ring medians over the OUTER field, where the corona is faint enough that a
    # few ADU of leftover black level is a large fraction of the signal and the
    # tiers can be seen to disagree. Inside ~1.5 R the corona swamps it and there
    # is nothing to measure. See _fit_pedestal for the evidence.
    #
    # cal[] above is fitted before this and is therefore itself slightly biased
    # by the pedestal -- but its ratios are taken over pixels selected as being
    # well above each tier's noise floor, where a 3 ADU offset on a 14-bit raw is
    # parts per thousand. Fitting the two jointly would be more correct and is
    # not worth the coupling.
    pedestal = 0.0
    ped_channel = None      # per-channel deltas about the shared one
    # BISECT SWITCH. Three merge changes landed in quick succession (0.22.15
    # pedestal, 0.22.16/.19 feather) and a user reported a texture regression on
    # a set that had been clean. Guessing which one is slower than letting the
    # person with the data turn each off for one run, so:
    #   ECLIPSEFORGE_NO_PEDESTAL=1   restores the pre-0.22.15 merge exactly
    #   ECLIPSEFORGE_FEATHER=plain   hides the rings, leaks at the limb
    #   ECLIPSEFORGE_FEATHER=masked  the 0.22.16 one (steps at the clip edge)
    #   ECLIPSEFORGE_FEATHER=taper   leak-free, rings visible
    # Since 0.22.28 the feather is CHOSEN BY MEASUREMENT per dataset rather
    # than defaulted; setting the variable overrides that. See _pick_feather.
    if os.environ.get("ECLIPSEFORGE_NO_PEDESTAL") == "1":
        progress.log("[warn] shared pedestal disabled (ECLIPSEFORGE_NO_PEDESTAL=1)", None)
        stats["pedestal_disabled"] = True
    try:
        if os.environ.get("ECLIPSEFORGE_NO_PEDESTAL") == "1":
            raise RuntimeError("disabled")
        _Hh, _Wh = stacks_half[secs[0]].shape
        _rmax = min(cym, cxm, _Hh - cym, _Wh - cxm) - 2.0
        _rs = np.arange(1.5 * _Rseed, min(3.5 * _Rseed, _rmax), 0.05 * _Rseed)
        if _rs.size >= 8:
            _th = np.linspace(0, 2 * np.pi, 720, endpoint=False)
            # the COMMON frame's rings; each tier is read in its own frame --
            # see _ring_sample for what sampling them unregistered cost here
            _yr = cym + _rs[:, None] * np.sin(_th)
            _xr = cxm + _rs[:, None] * np.cos(_th)
            _pr, _sc = [], []
            for s in secs:
                _v, _c = _ring_sample(stacks_half[s], sat_half[s],
                                      _yr, _xr, _reg_shift[s])
                # a ring counts only if essentially none of it is clipped: the
                # median of a partly clipped ring is biased low and would be
                # read as a negative pedestal
                _keep = (~_c).mean(axis=1) > 0.98
                _pr.append(np.where(_keep, np.median(_v, axis=1), np.nan))
                _sc.append(s * cal[s])
            _satadu = float(color_info["sat_level"])
            # HOW FAR THE FIT MAY TRAVEL depends on what the file told us.
            # _PEDESTAL_MAX is sized for the RESIDUE left after a KNOWN black
            # level, and the three real raw sets that show one land at 2.9, 5.5
            # and -2.0 ADU. When the file reported no black level the whole of
            # it is still in the data, and that ceiling makes it unrecoverable:
            # on a FITS test set the true level is 142 ADU against a 131 ADU
            # cap, so the fit pinned against its own limit and left ~23 ADU in
            # every channel. The prior is still zero and the jackknife shrinkage
            # is unchanged, so a set with no pedestal does not acquire one --
            # this only stops a real answer being clipped.
            _pmax = _PEDESTAL_MAX * _satadu
            if not stats.get("black_level_reported", True):
                _pmax = _PEDESTAL_UNKNOWN_MAX * _satadu
                progress.log(
                    f"no black level in file: shared pedestal range up to "
                    f"{_pmax:.0f} ADU (default {_PEDESTAL_MAX * _satadu:.0f})", None)
            pedestal, _praw, _psig, _b0, _b1 = _fit_pedestal(
                np.asarray(_pr, float), np.asarray(_sc, float), _pmax)
            if np.isfinite(_b0) and np.isfinite(_b1):
                stats["pedestal"] = {"applied": float(pedestal),
                                     "fitted": float(_praw),
                                     "sigma": float(_psig),
                                     "scatter_before": float(_b0),
                                     "scatter_after": float(_b1)}
                # sigma comes from a jackknife on a grid and lands at exactly 0
                # whenever every leave-one-out subset picks the same grid point.
                # Dividing by it printed "1238016000000.0 sigma" in a real run.
                _sgtxt = (f"{abs(_praw) / _psig:.1f} sigma" if _psig > 1e-9
                          else "all leave-one-out subsets agree")
                progress.log(
                    f"shared pedestal {pedestal:+.2f} ADU "
                    f"(fitted {_praw:+.2f}, {_sgtxt}), outer-field tier "
                    f"disagreement {100 * _b0:.1f}% -> {100 * _b1:.1f}%", None)
    except Exception as _e:
        if str(_e) != "disabled":
            progress.log(f"[warn] shared pedestal not measurable ({_e}), outer "
                         f"field merged as is", None)

    # --- The per-channel linear-fit chain, when selected ---
    # Computed HERE, after cal[] and the shared pedestal, because it replaces
    # both and the log should be able to say by how much. See _linfit_chain.
    _lfK = _lfQ = None
    # The marker file's preferred name says what it DOES; the old one is still
    # honoured so a folder set up before 0.22.75 keeps working.
    _pconv_on = _photometry_requested(folder, photometry)
    if _pconv_on:
        try:
            _lfK, _lfQ = _linfit_chain(stacks_bayer, sat_half, secs,
                                         _links_good, cal,
                                         float(color_info["sat_level"]),
                                         pedestal, progress, stats, shifts=_link_shift)
        except Exception as _e:
            _lfK = _lfQ = None
            progress.log(f"[warn] per-channel linear-fit photometry failed ({_e}), "
                         f"scalar chain used", None)
    if _lfK is not None:
        # Everything downstream that works on LUMINANCE -- the feather trial,
        # the per-tier radial check, the LDIC fit, the tier TIFF export -- takes
        # its scale from cal[] and its offset from `pedestal`. Rather than
        # thread a per-channel affine through all of them, give them the
        # channel-mean equivalent of the same transform, which is accurate to
        # the colour spread the fit found (measured at ~1% on the reference
        # bracket). The MERGE, which makes the picture, uses the full
        # per-channel form below.
        stats["photometry_mode"] = "linfit"
        _cal_scalar = dict(cal)
        for s in secs:
            _kb = float(np.mean(_lfK[s]))
            if np.isfinite(_kb) and _kb > 1e-9:
                cal[s] = 1.0 / _kb
        # The shared pedestal STAYS. It was already removed before the pairwise
        # fits above, so Q carries only the per-pair part and the two compose
        # rather than duplicate.
        _ped_scalar = pedestal
        progress.log(
            f"scalar chain (reference only): "
            f"{', '.join(f'{_cal_scalar[s]:.3f}' for s in secs)}; linear-fit "
            f"equivalent: {', '.join(f'{cal[s]:.3f}' for s in secs)}; shared "
            f"pedestal {_ped_scalar:+.2f} ADU also applied", None)

    # --- does any tier's error VARY WITH RADIUS? ---
    #
    # The photometric factor is one scalar per tier, fitted where tiers overlap
    # -- mostly the mid field. An error that changes with radius therefore
    # survives calibration untouched, and lands hardest just outside the limb
    # where the filters normalise against a local mean and amplify it.
    #
    # This is measured rather than assumed because a rough version of it, run
    # outside the pipeline on four raws of the reference set (one raw per tier, a hand-set
    # centre, the stacked tier's shift applied to a single frame), showed two
    # adjacent tiers disagreeing with the other two by -22% and +64% inside
    # 1.25 R while agreeing to a few percent outside it. That rig was too crude
    # to trust for anything but "look here", so the pipeline now takes the same
    # measurement with the real alignment, the real stacks and the real
    # geometry, on every dataset, and writes it into the diagnostics bundle.
    #
    # It changes nothing. It is a number, so that the next decision about
    # per-tier radial correction is made on five datasets instead of one.
    try:
        _Hh, _Wh = stacks_half[secs[0]].shape
        _rmax = min(cym, cxm, _Hh - cym, _Wh - cxm) - 2.0
        _rs = np.arange(1.00 * _Rseed, min(3.0 * _Rseed, _rmax),
                        0.02 * _Rseed)
        if _rs.size >= 10:
            _th = np.linspace(0, 2 * np.pi, 720, endpoint=False)
            _yr = cym + _rs[:, None] * np.sin(_th)   # see _ring_sample
            _xr = cxm + _rs[:, None] * np.cos(_th)
            _prof = {}
            for s in secs:
                _v, _c = _ring_sample(stacks_half[s], sat_half[s],
                                      _yr, _xr, _reg_shift[s])
                _v = _v - pedestal
                _keep = (~_c).mean(axis=1) > 0.98
                _prof[s] = np.where(_keep, np.median(_v, axis=1),
                                    np.nan) / (s * cal[s])
            _A = np.asarray([_prof[s] for s in secs], float)
            with np.errstate(all="ignore"):
                _ref = np.nanmedian(_A, axis=0)
                _rel = _A / np.where(np.abs(_ref) < 1e-12, np.nan, _ref)
            stats["tier_radial"] = {
                "radius_R": [round(float(r / _Rseed), 3) for r in _rs],
                "rel": {("%g" % s): [None if not np.isfinite(v) else round(float(v), 4)
                                     for v in _rel[i]]
                        for i, s in enumerate(secs)}}
            # worst offender inside 1.3 R, where a scalar factor cannot see it
            _in = _rs < 1.3 * _Rseed
            if _in.sum() > 3:
                _dev = np.nanmax(np.abs(_rel[:, _in] - 1.0), axis=1)
                _k = int(np.nanargmax(_dev))
                _worst = float(_dev[_k])
                stats["tier_radial_worst"] = round(_worst, 3)
                if np.isfinite(_worst) and _worst > 0.15:
                    progress.log(
                        f"[warn] per-tier radial check: {_exp_name(secs[_k])} departs "
                        f"up to {100 * _worst:.0f}% inside 1.3 R, not corrected", None)
                else:
                    progress.log(
                        f"per-tier radial check: tiers agree to "
                        f"{100 * (_worst if np.isfinite(_worst) else 0):.0f}% "
                        f"inside 1.3 R",
                        None)
    except Exception as _e:
        progress.log(f"[warn] per-tier radial check skipped ({_e})", None)

    # ------------------------------------------------------------------
    # LDIC's per-tier AZIMUTHAL affine transform. See _fit_azimuthal_affine.
    # Fitted here on the half-res stacks and applied in the merge loop below.
    #
    # EACH TIER IS SAMPLED IN ITS OWN FRAME (0.22.76). The comment here used to
    # say the half-res stacks are "already in the common frame". They are not:
    # `stacks_half[s]` is intra-tier aligned only, and `abs_shift[s]` is applied
    # in the merge loop, AFTER this fit. So every tier was sampled on rings
    # centred at the mid tier's centre, and a tier offset by d px had its
    # profile read at r + d*cos(phi - phi0) -- a cos(phi) modulation of the
    # sampled radiance. That is a DIPOLE in azimuth, which is precisely the
    # shape k(phi) is fitted to represent; the azimuthal-mean-1 normalisation
    # removes the monopole and leaves the dipole intact, and the merge then
    # multiplied the REGISTERED tier by it.
    #
    # tools/ldic_shift_bench.py builds tiers that differ only by exposure time
    # and a rigid shift, so the true k(phi) is 1 everywhere and anything the fit
    # reports is error. The 10-90 percentile span of k, in percent:
    #
    #     tier shift    as it was    sampled in the tier's own frame
    #     (half-res)   (unshifted)   integer      bilinear
    #        0 px          0.0         0.0          0.0
    #        2 px         20.9         4.8          1.7
    #        5 px         64.8         0.0          0.0
    #       11 px        130.9         4.4          1.7
    #       25 px        242.7         0.0          0.0
    #
    # For scale: the reference bracket's own fit reports k spreads of 3-27%, so
    # on a set with ten pixels of drift the reported variation was mostly this.
    # The residual 1.7% is bilinear interpolation across the limb gradient and
    # does not fall with a better sampler.
    #
    # ndimage.shift(img, +s) gives out[u] = in[u - s] (see the sign note above),
    # so the point that lands at (y, x) after registration is (y - ady, x - adx)
    # in the tier's own frame. Sampled bilinearly rather than by an integer cast
    # because the shifts are sub-pixel and rounding them re-introduces a
    # fraction of the same dipole -- the middle column above.
    _ldic, _ldic_unreg = {}, {}
    # THE UPPER LIMIT OF THE LDIC SAMPLES, as a fraction of saturation (0.85,
    # ramp 0.10 below it). A/B knob (audit 2026-10-11): on the reference set the short
    # tiers' azimuthal gain against the running composite sits at the cap
    # (22 %) and is LARGER with registered sampling than without, which no
    # decentre can do (synthetic check: 0 % with the right shifts). One
    # candidate is sensor non-linearity in the composite's tiers at 75-85 %
    # of saturation, which is azimuthal wherever the corona is bright --
    # ECLIPSEFORGE_LDIC_UPPER=0.6 tests that in one restack.
    _LDIC_UPPER = float(os.environ.get("ECLIPSEFORGE_LDIC_UPPER", "0.85") or 0.85)
    _ldic_rout = 2.5 * _Rseed        # half-res; the fit's outer radius, and the
                                     # radius past which the merge tapers it off
    try:
        if os.environ.get("ECLIPSEFORGE_NO_LDIC") == "1":
            raise RuntimeError("disabled by ECLIPSEFORGE_NO_LDIC=1")
        _Hh, _Wh = stacks_half[secs[0]].shape
        _rmax = min(cym, cxm, _Hh - cym, _Wh - cxm) - 2.0
        # FROM 1.05 R, NOT 1.00 R (audit 2026-10-10): the limb is a 1.5 % oval
        # (+-4.6 px) and the Moon drifts 8 px between tiers, so rings at
        # 1.00-1.04 R fell on the disc in one tier and on the corona in the
        # next; with a plain least-squares per segment a few limb pairs set
        # the gain of a whole 6 deg segment. The fitted spreads were 12-42 %
        # per tier on the reference test set, and the "registered" sampling made them
        # worse on 7 of 10 tiers. Robust fit and a cap below as well.
        _rs = np.arange(1.05 * _Rseed, min(2.5 * _Rseed, _rmax), 0.02 * _Rseed)
        if _rs.size:
            _ldic_rout = float(_rs[-1])
        _NA = 12 * _LDIC_SEGMENTS
        if _rs.size >= 10:
            _th = np.linspace(0, 2 * np.pi, _NA, endpoint=False)
            _yr = cym + _rs[:, None] * np.sin(_th)   # the COMMON frame's rings
            _xr = cxm + _rs[:, None] * np.cos(_th)
            _sl = float(color_info["sat_level"])
            _order = sorted(secs, reverse=True)      # longest exposure first
            _vals, _wts = [], []
            for s in _order:
                _v, _sat = _ring_sample(stacks_half[s], sat_half[s],
                                        _yr, _xr, _reg_shift[s])
                _f = _v - pedestal
                _fr = _v / max(_sl, 1e-9)
                _u = np.clip((_LDIC_UPPER - _fr) / 0.10, 0, 1)
                _l = np.clip((_fr - 0.004) / 0.008, 0, 1)
                _w = (_u * _u * (3 - 2 * _u)) * (_l * _l * (3 - 2 * _l))
                _w = np.where(_sat, 0.0, _w)
                _vals.append(_f / (s * cal[s]))
                _wts.append(_w)
                del _v, _sat
            _ldic = _fit_azimuthal_affine(_vals, _wts, _order)
            del _vals, _wts
            # AND THE SAME FIT WITHOUT REGISTERING, so the log can say how much
            # of this correction was the tiers' own misalignment rather than
            # anything in the sky. Costs one more fit on a ring grid -- seconds
            # -- and it is the only way to see the size of the 0.22.76 change on
            # real data instead of on a bench.
            _ldic_unreg = {}
            if any(abs(v[0]) + abs(v[1]) > 1e-6 for v in _reg_shift.values()):
                try:
                    _v2, _w2 = [], []
                    for s_ in _order:
                        _vv, _ss = _ring_sample(stacks_half[s_], sat_half[s_],
                                                _yr, _xr, (0.0, 0.0))
                        _fr2 = _vv / max(_sl, 1e-9)
                        _u2 = np.clip((_LDIC_UPPER - _fr2) / 0.10, 0, 1)
                        _l2 = np.clip((_fr2 - 0.004) / 0.008, 0, 1)
                        _w2.append(np.where(
                            _ss, 0.0, (_u2 * _u2 * (3 - 2 * _u2))
                            * (_l2 * _l2 * (3 - 2 * _l2))))
                        _v2.append((_vv - pedestal) / (s_ * cal[s_]))
                        del _vv, _ss
                    _ldic_unreg = _fit_azimuthal_affine(_v2, _w2, _order)
                    del _v2, _w2
                except Exception:
                    _ldic_unreg = {}
        if _ldic:
            _sp = {("%g" % k): round(float(100 * (np.percentile(v[0], 90) -
                                                  np.percentile(v[0], 10))), 1)
                   for k, v in _ldic.items()}
            stats["ldic_k_spread_pct"] = _sp
            if _ldic_unreg:
                _spu = {("%g" % k): round(float(100 * (
                            np.percentile(v[0], 90) - np.percentile(v[0], 10))), 1)
                        for k, v in _ldic_unreg.items()}
                stats["ldic_k_spread_pct_unregistered"] = _spu
                _both = [(k, _spu[k], _sp[k]) for k in _sp if k in _spu]
                if _both:
                    _wu = max(_both, key=lambda t: t[1])
                    progress.log(
                        "azimuthal fit, unregistered vs registered sampling: max "
                        "%.0f%% vs %.0f%%; per tier: %s"
                        % (_wu[1], _wu[2],
                           ", ".join("%s %.0f%%->%.0f%%"
                                     % (_exp_name(float(k)), u, r)
                                     for k, u, r in _both)), None)
            _wk = max(_sp.items(), key=lambda kv: kv[1])
            progress.log(
                f"[ok] azimuthal per-tier correction: gain varies up to "
                f"{_wk[1]:.0f}% ({_exp_name(float(_wk[0]))}), corrected on "
                f"{len(_ldic)}/{len(secs)} tiers, faded beyond "
                f"{_ldic_rout / max(_Rseed, 1e-6):.1f} R", None)
        else:
            progress.log("azimuthal per-tier correction: not enough overlap, tiers "
                         "unchanged", None)
    except Exception as _e:
        _ldic = {}
        progress.log(f"[warn] azimuthal per-tier correction skipped ({_e})", None)

    # --- is any of the above COLOUR-dependent? ---
    # Diagnostic only: refits the per-tier scale, the shared pedestal and the
    # azimuthal gain per colour channel and records the spread. Nothing here
    # feeds the merge. See _per_channel_photometry.
    try:
        if os.environ.get("ECLIPSEFORGE_NO_CHANNEL_CHECK") != "1":
            _per_channel_photometry(
                stacks_bayer, sat_half, secs, ref, _links_good, cal, pedestal,
                cym, cxm, _Rseed, float(color_info["sat_level"]), progress,
                stats, wd=wd)
            _ch = (stats.get("per_channel_photometry") or {})
            _chd = _ch.get("channel_floor_deltas")
            _chi = _ch.get("channel_floors") or {}
            # VERIFIED END TO END by tools/smoke_channel_floors.py, which
            # plants a known floor in one channel and measures the colour of
            # the MERGED picture at 1.5 R and 3.2 R: a 100 ADU blue floor makes
            # a 70.8% radial cast and this removes 74% of it. The 26% left is
            # the ladder-degenerate component _fit_channel_floors discards on
            # purpose, so it is the expected floor of the method, not a defect.
            #
            # An earlier run of that same bench said the correction made things
            # TEN TIMES WORSE, and the bench was right to say so: the fixture
            # wrote cubes with no ROWORDER card, which tripped a real plane-axis
            # bug in fits._orient and swapped R and B before any of this ran.
            # Recorded because the wrong lesson was nearly drawn from it -- the
            # measurement was sound, the thing being measured was not.
            if (stats.get("fit_channel_floors") and _chd
                    and _chi.get("usable")
                    and os.environ.get("ECLIPSEFORGE_NO_CHANNEL_FLOORS") != "1"):
                ped_channel = np.asarray(_chd, np.float32)
                stats["channel_floors_applied"] = [float(x) for x in ped_channel]
                progress.log(
                    f"[ok] per-channel black level: R {_chd[0]:+.1f} G {_chd[1]:+.1f} "
                    f"B {_chd[2]:+.1f} ADU subtracted; ladder part "
                    f"{_chi.get('deltas_ladder_part')} discarded, ladder deviation "
                    f"{_chi.get('ladder_dev_pct')}%", None)
            elif stats.get("fit_channel_floors") and _chi.get("why"):
                progress.log(f"per-channel black level not fitted: "
                             f"{_chi['why']}", None)
    except Exception as _e:
        progress.log(f"[warn] per-channel photometry check skipped ({_e})", None)
    _links_good = None      # one half-res boolean per link; nothing needs them now

    stats["quality"] = {str(k): v for k, v in quality.items()}
    stats["tiers"] = [{"sec": float(s), "n": len(quality[s]["used"]),
                       "n_avail": len(tiers[s]),
                       "spread": quality[s]["spread"],
                       "best": quality[s]["best"],
                       "sharpness": float(max(quality[s]["scores"].values())),
                       "cal": float(cal[s]),
                       "shift": [float(abs_shift[s][0]), float(abs_shift[s][1])]}
                      for s in secs]
    # --- is the input actually scene-linear? ---
    #
    # The whole pipeline assumes signal proportional to exposure time. That is
    # true of a raw file and false of anything a raw developer has exported,
    # because a developer applies a tone curve. Inverting sRGB on load (see
    # TiffFrame) undoes the *encoding*; it does not undo the developer's base curve, and
    # nothing can, because that curve is neither published nor invertible from
    # the file.
    #
    # WHAT DOES AND DOES NOT DETECT IT. The obvious test -- does the ratio
    # between two tiers change with brightness -- FAILS on the commonest case.
    # For a power law y = x^g the ratio is (s_b/s_a)^g at every level, so a
    # gamma is invisible to it; a synthetic check measured a spread of 1.011,
    # indistinguishable from linear. What a gamma does instead is tilt every
    # photometric LINK by the same amount, and the links are already measured
    # above. Fit g from them:
    #
    #     link_i = (s_i+1 / s_i)^(g-1)   ->   g = 1 + mean( ln link / ln step )
    #
    # Measured on one test set, the same nine frames both ways:
    #
    #                      tier factors      fitted g   limb fit rms
    #   from the CR2s      0.944 .. 1.015      ~1.00       0.95 px
    #   converted TIFFs    0.251 .. 2.328      ~1.49      10.32 px
    #
    # A factor of 9.3 across the bracket where the raws give 1.08, and a limb
    # that stops being a circle -- "looks like a potato".
    _gam = None
    try:
        _ln = [(ratios[i], np.log(secs[i + 1] / secs[i]))
               for i in range(n - 1) if ratios[i] != 0.0]
        _ln = [(lr, st) for lr, st in _ln if abs(st) > 1e-6]
        if len(_ln) >= 3:
            _gam = 1.0 + float(np.median([lr / st for lr, st in _ln]))
    except Exception:
        _gam = None
    _israw = not str(quality[secs[0]]["best"]).lower().endswith(
        (".tif", ".tiff", ".png", ".jpg", ".jpeg"))
    if _gam is not None:
        stats["linearity_gamma"] = round(_gam, 3)
        if abs(_gam - 1.0) > 0.08:
            progress.log(
                f"[warn] frames not scene-linear: photometric links imply gamma "
                f"{_gam:.2f}; "
                + ("use the raw files" if not _israw else
                   "check black level and camera profile")
                + "; run unreliable", None)
    progress.log("photometric calibration: " +
                 ", ".join(f"{np.exp(l):.3f}" for l in logf), 0.53)
    span_ev = np.log2(max(secs) / min(secs))
    if span_ev < 6:
        progress.log(f"[warn] bracket spans only {span_ev:.1f} EV "
                     f"({min(secs):g}s to {max(secs):g}s), totality needs 10-14 EV", None)
    # THE PER-LINK RESIDUALS, NOT ONLY THE CUMULATIVE FACTORS.
    #
    # `cal` is a running product down the chain, so one bad link and a hundred
    # slightly-biased ones look identical in it -- both just end up far from 1.
    # The links themselves tell them apart at a glance, and that distinction is
    # the whole diagnosis: scatter about 1.0 is noise and averages out; a
    # consistent lean to one side is a systematic error and COMPOUNDS.
    #
    # On the run that motivated this, 23 of 24 links sat below 1.0 with a
    # median of 0.798, which is not something anyone would read out of
    # "58.202, 29.812, 15.324, ...".
    _lnk = np.exp(np.asarray(ratios, np.float64)) if ratios else np.ones(0)
    # RECORDED, NOT ONLY LOGGED (0.22.79). These are the numbers that say
    # whether the exposure times predict the signal, and they existed only as a
    # line of text -- so nothing downstream, and no test, could look at them.
    stats["photometric_links"] = [round(float(x), 5) for x in _lnk]
    if _lnk.size:
        progress.log("photometric links (1.000 = exposure ratio): " +
                     ", ".join(f"{x:.3f}" for x in _lnk), None)
        _meas = _lnk[np.abs(np.log(np.maximum(_lnk, 1e-9))) > 1e-9]   # drop fallbacks
        if _meas.size >= 6:
            _lean = float((_meas < 1.0).mean())
            _med = float(np.median(_meas))
            # 1.05 was too tight. The 0.16.1 regression put 12 of 13 links
            # above 1.000 with a median of 1.050 and this stayed silent, which
            # is the one case it most needed to speak up for. A consistent
            # DIRECTION across a dozen links is itself the evidence; the size
            # of the median only has to rule out rounding.
            if (_lean > 0.8 or _lean < 0.2) and abs(np.log(_med)) > np.log(1.02):
                progress.log(
                    f"[warn] {int(round(_lean * _meas.size)) if _lean > 0.5 else int(round((1 - _lean) * _meas.size))}"
                    f" of {_meas.size} links lean the same way (median {_med:.3f}, "
                    f"compounds to {_med ** _meas.size:.4f}): check black subtraction", None)
    bad = [f"{s:g}s x{cal[s]:.2f}" for s in secs if not 0.25 < cal[s] < 4.0]
    if bad:
        progress.log("[warn] tiers disagree photometrically beyond exposure ratio ("
                     + ", ".join(bad) + "): merge unreliable", None)
    # WRONG EXPOSURE DATA STOP THE RUN (2026-11-25). A FITS set whose
    # exposure times were group labels set by hand (steps of exactly x1.5)
    # came out with tiers x4.9 and x6.1 off their labels; the run warned and
    # went on, and the picture showed arcs where the exposures join. Grouped
    # by shutter speed, the times ARE the brightness ladder: when they are
    # this far off, no merge from them is sound. Every set with honest times
    # measured so far stays within x0.80-x1.69, far inside 0.25-4. The other
    # tier modes do not use the times as the ladder and are not stopped.
    # (By camera settings trusts the settings by choice: not stopped either)
    if bad and str(tier_mode or "exposure").strip().lower() == "exposure":
        _worst = max((s for s in secs if not 0.25 < cal[s] < 4.0), key=lambda s: abs(np.log(cal[s])))
        raise RunStopped(
            "Stopped: the exposure data do not match what the frames recorded. The "
            f"{_exp_name(_worst)} tier is x{cal[_worst]:.1f} "
            f"{'brighter' if cal[_worst] > 1 else 'darker'} than its exposure time says"
            + (" (" + ", ".join(f"{_exp_name(s)} x{cal[s]:.1f}" for s in secs if not 0.25 < cal[s] < 4.0)
               + ")" if len(bad) > 1 else "")
            + ". This happens when exposure times are missing or were set by hand, for example as "
            "group labels in FITS headers. Merged with these times, the exposures join at the wrong "
            "brightness and print rings where they meet. Set Tiers to \"By measured brightness\" in "
            "2 Processing and start again.",
            fix={"id": "tierMode", "value": "measured",
                 "label": "Set Tiers to By measured brightness and start again"})

    # --- FRAME ROTATION ACROSS TIERS (2026-11-25, see rotation.py) ---
    # Each tier now lies as its reference frame lay. Neighbouring tiers (one
    # and two steps apart in exposure) are measured against each other on the
    # corona, in the aligned frame; with the turns measured inside the tiers
    # they give one rate through the clock times. Applied, as a turn of each
    # tier about the Sun folded into its placement (_uq), only when
    # rotation.decide() says it is there.
    _tier_rot = {}
    _rot_C = None
    # one exposure turned while the others do not: refused, and the stack made again without it
    if _rot_on and not _sub and len(secs) >= 2:
        _bad = [b_ for b_ in _rotm.contradicted(_rot_intra) if not any(abs(float(b_[0]) - v_) < 1e-9 for v_ in _rot_veto)]
        if _bad:
            try:
                with open(_rot_vf, "w") as _f:
                    json.dump({"tiers": sorted({float(b_[0]) for b_ in _bad} | _rot_veto),
                               "why": [dict(exposure=float(b_[0]), rate=round(b_[1], 4), others=round(b_[2], 4),
                                            errors_apart=round(b_[3], 1)) for b_ in _bad]}, _f)
            except OSError as _e:
                progress.log(f"[warn] frame rotation: the refusal could not be written ({_e}); the turn stays", None)
                _bad = []
            for b_ in _bad:
                progress.log(f"[warn] {_exp_name(b_[0])}: frames turn {b_[1]:+.3f} deg/min, the other exposures "
                             f"{b_[2]:+.3f} ({b_[3]:.0f} errors apart): a real turn is the camera's, so this one "
                             f"is refused; the stack is made again without it", None)
            if _bad:
                raise RotationRerun()
    if _rot_on and len(secs) >= 2:
        try:
            _Cy, _Cx = cym + abs_shift[mid][0], cxm + abs_shift[mid][1]
            _Rr = float(_Rseed)
            _rb = int(3.2 * _Rr) + 8
            _Y0, _X0 = int(_Cy) - _rb, int(_Cx) - _rb
            _bh = _bw = 2 * _rb

            def _rbox(s_):
                ay_, ax_ = abs_shift[s_]
                iy_, ix_ = int(np.floor(ay_)), int(np.floor(ax_))
                ys_, xs_ = _Y0 - iy_ - 1, _X0 - ix_ - 1
                src = np.zeros((_bh + 2, _bw + 2), np.float32)
                ssat = np.ones((_bh + 2, _bw + 2), np.float32)
                Hs, Ws = stacks_half[s_].shape
                ya, yb = max(ys_, 0), min(ys_ + _bh + 2, Hs)
                xa, xb = max(xs_, 0), min(xs_ + _bw + 2, Ws)
                if yb > ya and xb > xa:
                    src[ya - ys_:yb - ys_, xa - xs_:xb - xs_] = stacks_half[s_][ya:yb, xa:xb]
                    ssat[ya - ys_:yb - ys_, xa - xs_:xb - xs_] = sat_half[s_][ya:yb, xa:xb]
                f_ = (ay_ - iy_, ax_ - ix_)
                im = ndimage.shift(src, f_, order=3, mode="nearest")[1:1 + _bh, 1:1 + _bw]
                st = ndimage.shift(ssat, f_, order=0, mode="nearest")[1:1 + _bh, 1:1 + _bw] > 0.5
                return im, st

            _tb = {s_: _rot_tbest.get(s_) for s_ in secs}
            _rows_x, _links_x = [], []
            if all(v is not None for v in _tb.values()):
                _cb = (_Cy - _Y0, _Cx - _X0)
                _box = {}
                for s_ in secs:
                    im, st = _rbox(s_)
                    _box[s_] = (im, _rotm.valid_mask(im, st, _cb[0], _cb[1], _Rr)[0])
                _sx = sorted(secs)
                for lag in (1, 2):
                    for i_ in range(len(_sx) - lag):
                        s1, s2 = _sx[i_], _sx[i_ + lag]
                        _r = _rotm.measure(_box[s1][0], _box[s2][0], _box[s1][1], _box[s2][1],
                                           _cb[0], _cb[1], _Rr)
                        if _r is not None:
                            _rows_x.append((_tb[s2] - _tb[s1], _r["theta"], _r["err"]))
                            _links_x.append((secs.index(s1), secs.index(s2), _r["theta"], _r["err"]))
                del _box
                _fitx = _rotm.fit_rate(_rot_rows + _rows_x)
                _dtx = [_tb[s_] - _tb[mid] for s_ in secs]
                _gox, _whyx = _rotm.decide(_fitx, _dtx, 2 * _Rr)
                stats["rotation"] = {"rate_deg_min": (round(math.degrees(_fitx["rate"]) * 60, 4)
                                                      if _fitx else None),
                                     "err_deg_min": (round(math.degrees(_fitx["err"]) * 60, 4)
                                                     if _fitx else None),
                                     "pairs_within_tiers": len(_rot_rows),
                                     "pairs_across_tiers": len(_rows_x),
                                     "applied": bool(_gox), "why": _whyx,
                                     "tiers_turned_within": sorted(f"{k_:g}" for k_, v_ in _rot_intra.items()
                                                                   if v_.get("applied"))}
                try:
                    from . import observer as _obsr
                    _sr = _obsr.load(folder)
                    _aar = _obsr.sun_altaz(_sr) if _sr else None
                    if _aar is not None and "lat" in _sr:
                        stats["rotation"]["altaz_deg_min"] = round(abs(_rotm.altaz_rate(
                            _sr["lat"], _aar[1], _aar[0])), 3)
                except Exception:
                    pass
                _alt = stats["rotation"].get("altaz_deg_min")
                # re-pointed camera: the exposures' turns from their reference frames'
                # rolls, when those are known (see below); else as for any other set
                _bp, _roll_tn, _r0 = {}, np.full(len(secs), np.nan), None
                if _repointed:
                    for s_ in secs:
                        _bn = (quality.get(s_) or {}).get("best")
                        _bp[s_] = next((p_ for p_ in tiers[s_] if os.path.basename(p_) == _bn), None)

                    def _rref(s_):
                        b_ = _bp.get(s_)
                        if b_ is None:
                            return None
                        return _roll[b_] if b_ in _roll else _roll_like(b_, _Rr)
                    _r0 = _rref(mid)
                    if _r0 is not None:
                        for i_, s_ in enumerate(secs):
                            _ri = _rref(s_)
                            if _ri is not None:
                                _roll_tn[i_] = _r0 - _ri
                _by_roll = bool(_roll) and int(np.isfinite(_roll_tn).sum()) >= 2
                if not _by_roll:
                    progress.log(f"frame rotation across the tiers: {_whyx}"
                                 + (f" (an alt-az mount would turn {_alt:.2f} deg/min here)"
                                    if _alt is not None else "")
                                 + ("; each tier turned onto the middle one" if _gox else ""), None)
                if _gox and not _by_roll:
                    _rot_C = (2.0 * _Cy, 2.0 * _Cx)            # full-res, merge frame
                    _tier_rot = {s_: _fitx["rate"] * (_tb[s_] - _tb[mid]) for s_ in secs}
                    stats["rotation"]["tiers_deg"] = {f"{s_:g}": round(math.degrees(v_), 4)
                                                      for s_, v_ in _tier_rot.items()}
                # A RE-POINTED CAMERA: EACH EXPOSURE ITS OWN TURN (2026-12-05).
                # Every exposure lies as its reference frame lay, and those
                # frames come from different pointings, each with its own roll
                # (see rotation.frame_turns). The turn of an exposure is the
                # difference between the middle exposure's reference frame's
                # roll and its own (_roll: measured inside the exposures, frame
                # against frame at the same exposure, and shared within a
                # pointing). The turns measured between the exposures above
                # are only compared with it and never used on their own:
                # between different exposures they are less sure than their
                # errors say. On a test set the shortest and a clipped long
                # exposure read -0.14 and -0.53 deg where two stars gave +0.91
                # and 0.00; on a 2026 set of short exposures (1/2000-1/320 s,
                # no roll measurable inside them) they read -3.95 and -3.11 deg
                # at "errors" under 0.15, where the rate through the same
                # measurements stood at 0.1 errors. Without known rolls the
                # set is treated as any other (the rate, above).
                if _by_roll:
                    _tn = _roll_tn
                    _lk = [l_ for l_ in _links_x if l_[3] <= math.radians(_ROT_LINK_ERR_MAX_DEG)]
                    _sv = _rotm.solve_turns(len(secs), secs.index(mid), _lk) if _lk else None
                    _dis = None
                    if _sv is not None:
                        _both = [abs(_sv[0][i_] - _tn[i_]) for i_ in range(len(secs))
                                 if np.isfinite(_sv[0][i_]) and np.isfinite(_tn[i_])]
                        _dis = (float(np.median(_both)), float(max(_both))) if _both else None
                    _lim = 5.0 * _rotm.FRAME_ERR_FLOOR
                    _tier_rot = {s_: float(_tn[i_]) for i_, s_ in enumerate(secs)
                                 if np.isfinite(_tn[i_]) and abs(_tn[i_]) >= _lim
                                 and abs(_tn[i_]) * 2 * _Rr >= _rotm.ROT_MIN_LIMB_PX}
                    _rot_C = (2.0 * _Cy, 2.0 * _Cx)
                    _none = [s_ for i_, s_ in enumerate(secs) if not np.isfinite(_tn[i_])]
                    _nmeas = len(_roll_meas)
                    if not _tier_rot:
                        # NOTHING TO TURN (2026-12-07): say so, and say when the rolls were
                        # not measured at all (every exposure then sits at the first one's
                        # 0 by definition, and "5 of 5 known" read as measured)
                        _whyp = ("camera re-pointed, but " + (
                            "no frame's own turn could be measured: every exposure taken at the first "
                            "one's roll, left alone" if not _nmeas else
                            f"every exposure within {math.degrees(_lim):.2f} deg of the middle one's roll: "
                            "left alone")
                            + (f"; the turns read between pairs of exposures (not used, unreliable between "
                               f"different exposures) reach {math.degrees(_dis[1]):.2f} deg" if _dis else ""))
                    else:
                        _whyp = (f"camera re-pointed: each exposure turned by its reference frame's roll "
                                 f"({int(np.isfinite(_tn).sum())} of {len(secs)} known); "
                                 f"largest {math.degrees(max([abs(v_) for v_ in _tier_rot.values()] or [0.0])):.2f} deg"
                                 + (f"; the turns measured between the exposures agree to {math.degrees(_dis[0]):.2f} deg "
                                    f"(median), {math.degrees(_dis[1]):.2f} at worst" if _dis else ""))
                    stats["rotation"].update(applied=bool(_tier_rot), per_exposure=True, why=_whyp,
                                             rate_deg_min=None, err_deg_min=None,
                                             tiers_deg={f"{s_:g}": round(math.degrees(v_), 4)
                                                        for s_, v_ in _tier_rot.items()})
                    _tn_any = any(np.isfinite(v_) and abs(v_) >= 1e-4 for v_ in _tn)
                    progress.log("frame rotation across the tiers: " + _whyp
                                 + ((": " + ", ".join(f"{_exp_name(s_)} {math.degrees(_tn[i_]):+.2f}"
                                                      for i_, s_ in enumerate(secs) if np.isfinite(_tn[i_])) + " deg")
                                    if _tn_any else "")
                                 + ("; not known (not turned) for " + ", ".join(_exp_name(s_) for s_ in _none)
                                    if _none else ""), None)
            else:
                stats["rotation"] = {"applied": False, "why": "no clock time on every tier"}
        except Exception as _e:
            progress.log(f"[warn] frame rotation across the tiers not measured ({_e})", None)
            _tier_rot = {}

    def _uq(s_):
        """The placement of tier s_ beyond its shift: the refraction stretch
        (_unsq) and the tier's turn about the Sun, as one matrix."""
        th_ = _tier_rot.get(s_)
        if not th_:
            return _unsq
        Mr = _rotm.matrix(th_)
        if _unsq is None:
            return {"S": Mr.tolist(), "C": list(_rot_C), "ratio": 1.0, "phi_short_deg": 0.0}
        Su = np.asarray(_unsq["S"], float)
        Cu = np.asarray(_unsq["C"], float)
        t_ = (np.eye(2) - np.linalg.inv(Mr)) @ (Cu - np.asarray(_rot_C, float))
        return dict(_unsq, S=(Su @ Mr).tolist(), t=[float(t_[0]), float(t_[1])])

    def _rot_edge(s_, dmax):
        """How far the tier's turn moves a point dmax px from the Sun."""
        return abs(_tier_rot.get(s_) or 0.0) * float(dmax)

    # --- per-tier lunar limb, in the ALIGNED frame ---
    # The corona alignment puts the Sun in register; the Moon is a different
    # body and moves against it during the bracket. Blending tiers whose Moon
    # sits elsewhere smears the merged limb over tens of px, so each tier must
    # only contribute where IT sees corona.
    tier_moon = {}
    _one_moon = None    # ONE MOON FOR A SINGLE PASS (see _one_moon_target)
    Rms = []
    _Rms_s = []         # the tier of each entry in Rms
    _oval_profs = []
    _unsq = None
    for s in secs:
        try:
            f = fit_limb_rays(stacks_half[s], *_tier_seed(s, _cym_seed, _cxm_seed),
                              _Rseed, decim=1)
        except Exception:
            f = None
        if f is None or f[3] > 0.05 * f[2]:
            continue
        ady, adx = abs_shift[s]
        # Each tier keeps its OWN radius, not a shared one. The measured limb
        # radius shrinks with exposure -- about 8 px full-res across a 12 EV
        # bracket on the reference set -- because the 50% crossing between disc
        # and near-limb corona moves inward as the corona brightens. Masking a
        # long tier with a short tier's radius would shave real corona.
        tier_moon[s] = ((f[0] + ady) * 2.0, (f[1] + adx) * 2.0, f[2] * 2.0)
        Rms.append(f[2] * 2.0)
        _Rms_s.append(s)
        if len(f) > 6 and f[6] is not None and len(f[6]) == 720:
            _oval_profs.append(np.asarray(f[6], float) * 2.0)     # full-res px
    if Rms:
        progress.log("lunar radius per tier: " + ", ".join(
            f"{_exp_name(s_)} {r_:.0f}px" for s_, r_ in zip(_Rms_s, Rms)), None)
    # ONE TIER'S LIMB FIT OFF, NOT MIXED SCENES (2026-11-27). A wide-field set
    # (120 mm, one camera and lens in every frame, each frame's own Moon
    # 129-132 px) stopped here as "Moons of different sizes (20-133 px)": one
    # tier stack's limb fit had landed on something else. When the tiers
    # disagree, each is first compared with the disc measured once on the
    # middle tier (find_disc, a different method); a tier off by more than
    # 15 % from it is dropped from the lunar masking like a tier whose fit
    # failed, named in the log, and the run goes on with the others when at
    # least two remain and agree. Only when that does not settle it is the
    # run stopped, with each tier's radius in the message.
    if len(Rms) >= 3 and _dm is not None:
        _sp0 = float(np.percentile(Rms, 90) - np.percentile(Rms, 10))
        if _sp0 > 0.15 * float(np.median(Rms)):
            _Rref = 2.0 * float(_Rseed)
            _off = [i for i, r_ in enumerate(Rms) if abs(r_ - _Rref) > 0.15 * _Rref]
            _keep = [i for i in range(len(Rms)) if i not in _off]
            _Rk = [Rms[i] for i in _keep]
            if _off and len(_keep) >= 2 and (max(_Rk) - min(_Rk)) <= 0.15 * float(np.median(_Rk)):
                for i in _off:
                    tier_moon.pop(_Rms_s[i], None)
                progress.log("[warn] lunar radius of " + ", ".join(
                    f"the {_exp_name(_Rms_s[i])} tier ({Rms[i]:.0f}px)" for i in _off)
                    + f" far from the disc measured on the {_exp_name(mid)} tier ({_Rref:.0f}px) and from the "
                    f"other tiers: that tier's limb fit is left out of the lunar masking", None)
                Rms = _Rk
                _Rms_s = [_Rms_s[i] for i in _keep]
                stats["R_tier_fit_dropped"] = len(_off)
    Rmoon = (float(np.median(Rms)) if len(Rms) >= 3
             else (float(np.median(Rms)) if len(Rms) >= 2 and stats.get("R_tier_fit_dropped") else None))
    # Rmoon doubles as the moon-mask enable flag and is cleared below whenever
    # the mask is rejected -- which is the routine outcome. Keep the MEASURED
    # radius separately, or anything that only wants the plate scale silently
    # falls back to the reference set's 620px.
    R_measured = Rmoon
    if Rmoon is not None:
        # the tiers' own view of the lunar radius, used later to sanity-check
        # the merged fit
        stats["R_consensus"] = float(np.median(Rms))
        _sp = float(np.percentile(Rms, 90) - np.percentile(Rms, 10))
        # kept for the cross-check against the merged fit further down: how far
        # apart the tiers are is what says whether a given disagreement with the
        # merged fit is large. A flat percentage cannot know that.
        stats["R_consensus_spread"] = _sp
        if _sp > 0.15 * stats["R_consensus"]:
            progress.log(f"[warn] tiers disagree on the lunar radius "
                         f"({min(Rms):.0f}-{max(Rms):.0f} px): possibly mixed scenes", None)
            raise RunStopped(
                f"Stopped: the exposure tiers show Moons of different sizes ("
                + ", ".join(f"{_exp_name(s_)}: {r_:.0f} px" for s_, r_ in zip(_Rms_s, Rms))
                + " radius). Frames from another focal length, camera or shoot may be in the folder: "
                f"check the frames of the odd tier in 1 Images (Frames), switch off the ones that do "
                f"not belong, then start again.")
        else:
            progress.log(f"lunar radius consensus across tiers: "
                         f"{stats['R_consensus']:.0f}px (spread {_sp:.0f}px)", None)
    if Rmoon is not None:
        cys = np.array([tier_moon[s][0] for s in tier_moon])
        cxs = np.array([tier_moon[s][1] for s in tier_moon])
        my, mx = float(np.median(cys)), float(np.median(cxs))
        # relative to the disc, not an absolute pixel count: 250 px is 0.4 R
        # on this dataset but 1.25 R on a 200 px moon, where a fit that landed
        # on the wrong side of the disc would survive it
        _rej = 0.25 * (Rmoon if Rmoon else 250.0)
        drop = [s for s in list(tier_moon)
                if np.hypot(tier_moon[s][0] - my, tier_moon[s][1] - mx) > _rej]
        for s in drop:
            del tier_moon[s]
        span = float(np.hypot(cys.max() - cys.min(), cxs.max() - cxs.min()))
        stats["moon_drift_px"] = span
        stats["moon_radius_px"] = Rmoon
        progress.log(f"per-tier lunar limb spread: {span:.0f}px (R_moon {Rmoon:.0f}px)",
                     0.54)
        # 226 px of spread on a 525 px Moon (one long-focal-length run) is 43%: the
        # tiers are not looking at the same place. The reference set sits at
        # 1.3%, two other test sets at 1.0% and 3.3%, so 8% is
        # comfortably clear of anything a working run produces.
        if Rmoon and span > 0.08 * Rmoon:
            progress.log(
                f"[warn] tier lunar limbs spread {span:.0f} px "
                f"({100 * span / Rmoon:.0f}% of R): cross-tier alignment failure", None)
            stats["limb_spread_bad"] = round(float(span), 1)
        # the STOP is set well above the warning: the Moon really moves between
        # tiers shot minutes apart (a long single bracket), and the failure
        # this catches was 43%
        if Rmoon and span > LIMB_SPREAD_STOP_R * Rmoon:
            raise RunStopped(
                f"Stopped: the exposures do not show the Moon in the same place after alignment "
                f"(spread {span:.0f} px, {100 * span / Rmoon:.0f}% of its radius; working runs stay "
                f"below 6% on the test sets). Merging them would print several Moon edges. Usually frames that do "
                f"not belong together: check the frames in 1 Images (Frames) and switch off what "
                f"does not belong; if Tiers is not \"By shutter speed\", try that. Then start again.")
        # THE REFRACTION OVAL (see fit_limb_oval). Measured here on the
        # per-tier limb profiles; confirmed or dropped at the colour-plane step
        # below, where the dispersion gives the zenith direction.
        try:
            _ov = fit_limb_oval(_oval_profs) if len(_oval_profs) >= 2 else None
            if _ov is not None:
                _sq = _ov["ratio"] - 1.0
                stats["limb_oval"] = {k: (round(v, 5) if isinstance(v, float) else v)
                                      for k, v in _ov.items()}
                _pred = None
                _aa = None
                try:
                    from . import observer as _obs
                    _site = _obs.load(folder)
                    _aa = _obs.sun_altaz(_site) if _site else None
                    if _aa is not None:
                        _pred = refraction_squash(_aa[0], _site.get("height_m"))
                        stats["limb_oval"]["predicted_ratio_minus_1"] = round(_pred, 5)
                        stats["limb_oval"]["sun_altitude_deg"] = round(float(_aa[0]), 3)
                except Exception:
                    _pred = None
                _why = None
                _tst = os.environ.get("ECLIPSEFORGE_UNSQUASH_TEST", "")
                if _tst:
                    # bench only: "ratio_minus_1,short_axis_deg" imposed on the run,
                    # so the mechanics can be checked on a set with no oval
                    _r_, _a_ = (float(x) for x in _tst.split(","))
                    _ov = dict(_ov, ratio=1.0 + _r_, phi_short_deg=_a_)
                    _sq = _r_
                    progress.log(f"[odd] limb oval imposed for a test: {100 * _sq:.2f}% at {_a_:.0f} deg", None)
                if os.environ.get("ECLIPSEFORGE_NO_UNSQUASH", "") not in ("", "0"):
                    _why = "off (ECLIPSEFORGE_NO_UNSQUASH)"
                elif _tst:
                    pass
                elif _sq < UNSQUASH_MIN:
                    _why = f"{100 * _sq:.2f}% is below {100 * UNSQUASH_MIN:.1f}%, left alone"
                elif _sq > UNSQUASH_MAX:
                    _why = f"{100 * _sq:.2f}% is more than refraction can do, left alone"
                elif _ov["rms_after"] > 0.5 * max(_ov["rms_before"], 1e-6) and _ov["rms_before"] > 1.0:
                    _why = "the limb profile is not an oval (fit removes less than half its variation)"
                elif _pred is not None and abs(_sq - _pred) > UNSQUASH_PRED_TOL * max(_pred, 1e-6):
                    _why = (f"{100 * _sq:.2f}% measured against {100 * _pred:.2f}% predicted "
                            f"for the Sun at {_aa[0]:.1f} deg: disagree, left alone")
                if _why is None:
                    _unsq = {"S": unsquash_matrix(_ov["ratio"], _ov["phi_short_deg"]).tolist(),
                             "C": [float(my), float(mx)],        # common frame, full-res, before the trim
                             "ratio": float(_ov["ratio"]), "phi_short_deg": float(_ov["phi_short_deg"]),
                             "predicted": _pred, "confirmed": False}
                    progress.log(
                        f"limb oval: axis ratio {100 * _sq:.2f}% (rms {_ov['rms_before']:.2f} -> "
                        f"{_ov['rms_after']:.2f} px), short axis at {_ov['phi_short_deg']:.0f} deg"
                        + (f", refraction predicts {100 * _pred:.2f}% at {_aa[0]:.1f} deg altitude"
                           if _pred is not None else "")
                        + "; will be stretched round in the merge if the dispersion agrees", None)
                else:
                    progress.log(f"limb oval: {_why}", None)
                    stats["limb_oval"]["skipped"] = _why
        except Exception as _e:
            progress.log(f"[warn] limb oval not measured ({_e})", None)
            _unsq = None
        # Masking each tier to its own disc is the right idea and it is what
        # makes the merged limb an edge instead of a 25 px ramp -- but acting on
        # it unconditionally is what destroyed 0.7.0. When a per-tier fit
        # wanders, its exclusion disc lands on real corona and eats it.
        #
        # So the decision is measured, not assumed. Merge the half-res
        # luminance both ways, measure the limb transition on each, and keep
        # the masking only if it actually sharpens the limb without opening
        # holes. A bad fit now loses the comparison instead of wrecking the run.
        # Per-tier lunar masking, decided by measurement.
        #
        # Mask centres come from a robust straight-line fit of the Moon's
        # position against time, never from the raw per-tier values: the raw
        # scatter is 14-20 px and it clusters, which in 0.8.2 punched two
        # separate discs. The line cannot do that.
        #
        # The gate now also checks that the limb FIT survives, because broken
        # masking reads as a sharper edge on any width metric -- that is how
        # 0.8.2 passed a two-moon merge with a "+26% improvement".
        use_moon_mask = False
        track = {}          # _moon_track can raise, and the weight trial below
                            # reads `track` -- that was a NameError caught as
                            # "merge weight trial skipped", i.e. a silent revert
        try:
            _rate_r = None
            try:
                from . import observer as _obs2, eclipses as _ecl
                _st2 = _obs2.load(folder)
                if _st2 and "lat" in _st2 and _st2.get("date"):
                    _rate_r = _ecl.moon_rate(_st2["date"], _st2["lat"], _st2["lon"],
                                             _st2.get("height_m") or 0.0)
            except Exception:
                _rate_r = None
            track, tinfo = _moon_track(
                tier_moon, tier_time, progress,
                same_instant=bool((stats.get("perframe_moon") or {}).get("all")),
                rate_r=_rate_r)
            _mtrack_line = tinfo.pop("_line", None)
            stats["moon_track"] = tinfo
            # ONE ZERO FOR THE REPORT (2026-12-01): the track's times count from the
            # earliest tier's mean time; "zero_from_first_s" says where that lies
            # from the first stacked frame (shot_first), the zero every reader uses
            try:
                if _tt_zero is not None and stats.get("shot_first") and _epoch(stats["shot_first"]) is not None:
                    stats["moon_track"]["zero_from_first_s"] = round(float(_tt_zero - _epoch(stats["shot_first"])), 3)
            except Exception:
                pass
            # per-tier Moon centres as measured (before the line fit), kept so an
            # exposure-dependent offset can be checked against the track (2026-10-17)
            try:
                stats["moon_track"]["tiers"] = {
                    f"{_s:g}": {"t": round(float(tier_time[_s]), 3),
                               "cy": round(float(tier_moon[_s][0]), 2),
                               "cx": round(float(tier_moon[_s][1]), 2),
                               "R": round(float(tier_moon[_s][2]), 2)}
                    for _s in sorted(tier_moon)}
            except Exception:
                pass
            if not tinfo.get("same_instant"):
                try:
                    _one_moon = _one_moon_target(track, tinfo, _mtrack_line, tier_time,
                                                 sat_half, abs_shift, secs, progress)
                except Exception as _e:
                    progress.log(f"[warn] one Moon for all tiers not set ({_e}): "
                                 f"each tier keeps its own", None)
                    _one_moon = None
                if _one_moon is not None:
                    stats["one_moon"] = {k: v for k, v in _one_moon.items()
                                         if not k.startswith("_")}
            use_moon_mask, mm = _moon_mask_helps(
                stacks_half, sat_half, secs, cal, abs_shift, track, progress,
                one_moon=_one_moon)
            stats["moon_mask"] = mm
            if use_moon_mask:
                tier_moon = track
        except Exception as e:
            progress.log(f"[warn] moon-mask trial skipped ({e})", None)
        if not use_moon_mask and _one_moon is not None:
            progress.log("one Moon for all tiers: not used (the moon-mask trial "
                         "rejected the masked merge)", None)
            stats.setdefault("one_moon", {})["used"] = False
            _one_moon = None
        if not use_moon_mask:
            # Clears the MASK only. The exposure-exponent trial below is a
            # separate question and reads `track` directly -- it used to be
            # handed Rmoon as well and bailed out here. See _pick_weight_alpha.
            Rmoon = None
        # ...and, with the same half-res merges, how hard the long tiers should
        # be allowed to outvote the short ones. See _pick_weight_alpha.
        # THIRD BISECT SWITCH. ECLIPSEFORGE_WALPHA=1.0 holds the exponent at 1.0
        # and skips the trial. The trial is a 0.22.5-era feature and it fires on
        # some brackets and not others -- on the reference test set it picks 0.55 and
        # reports "+106% coherent detail at 1.02-1.12 R", which is its purpose:
        # it tilts weight toward the SHORT tiers, which are also the noisiest.
        # Its guard only checks that the mid and outer shells keep their radial
        # coherence, so a fine radial texture near the limb is exactly what it
        # is allowed to add. That makes it the first thing to test once the two
        # changes from today are excluded, and it explains why the same texture
        # is already present in that set's 0.22.5 export.
        _wenv = os.environ.get("ECLIPSEFORGE_WALPHA")
        if _wenv:
            try:
                _walpha = float(_wenv)
                progress.log(f"merge weight exponent held at {_walpha:.2f} "
                             f"(ECLIPSEFORGE_WALPHA)",
                             None)
                stats["merge_weight"] = {"alpha": _walpha, "forced": True}
            except ValueError:
                _wenv = None
        if not _wenv:
            try:
                _walpha, _winfo = _pick_weight_alpha(
                    stacks_half, sat_half, secs, cal, abs_shift, track,
                    progress)
                stats["merge_weight"] = _winfo
            except Exception as e:
                progress.log(f"[warn] merge weight trial skipped ({e})", None)

    # --- full-res merge ---
    wb = np.asarray(color_info["wb"], np.float32)
    cam2rgb = np.asarray(color_info["cam2rgb"], np.float32)
    sat_level = color_info["sat_level"]
    H2, W2 = stacks_bayer[mid].shape
    _yv = np.arange(H2, dtype=np.float32)
    _xv = np.arange(W2, dtype=np.float32)

    def moon_weight(s):
        """0 inside this tier's own lunar disc, 1 outside, feathered by 4px."""
        if Rmoon is None or s not in tier_moon:
            return None
        cyt, cxt, Rt = tier_moon[s]
        if _uq(s) is not None:
            # the weight lives in the merge frame, which is stretched round:
            # the tier's oval disc becomes a circle of the long-axis radius
            # (and turned with the tier, when it is turned)
            cyt, cxt = _unsq_point((cyt, cxt), _uq(s))
            Rt = Rt * (1.0 + 0.5 * (_uq(s)["ratio"] - 1.0))
        dt = np.sqrt((_yv - cyt)[:, None] ** 2 + (_xv - cxt)[None, :] ** 2)
        own = np.clip((dt - (Rt - 1.0)) / 4.0, 0.0, 1.0)
        if _one_moon is not None:
            ty, tx = _one_moon["ty"], _one_moon["tx"]
            if _unsq is not None:
                ty, tx = _unsq_point((ty, tx), _unsq)
            _one_moon_apply(own, dt, cyt, cxt, ty, tx, Rt,
                            _one_moon["margin"], _one_moon["soft"])
        del dt
        return own

    # --- trim the ragged border left by alignment ---
    #
    # Every shift, within a tier and between tiers, vacates a strip at one edge
    # which is filled by replicating the nearest real row or column. That band
    # is not data. It is a few px when the mount held and hundreds when it did
    # not, and downstream it is worse than useless: the detail filters find
    # enormous gradients in it, and the exported tier TIFFs would carry it into
    # whatever registers them next.
    #
    # The size is not guessed -- every shift applied is known, so the fully
    # valid rectangle is exactly the intersection of what each tier contributed.
    # Computed before the merge so the tier TIFFs get the same rectangle.
    _t = _b = _l = _r = 0.0
    for _s in secs:
        _e = _edge.get(_s, [0.0, 0.0, 0.0, 0.0])
        _cy2, _cx2 = 2 * abs_shift[_s][0], 2 * abs_shift[_s][1]
        _t = max(_t, _e[0] + max(0.0, _cy2))
        _b = max(_b, _e[1] + max(0.0, -_cy2))
        _l = max(_l, _e[2] + max(0.0, _cx2))
        _r = max(_r, _e[3] + max(0.0, -_cx2))
    if _unsq is not None:
        # the stretch moves the frame's content outward from C by up to
        # (ratio - 1) x the distance to the corner; that much of every edge
        # is replicated edge, not data
        _ex = (_unsq["ratio"] - 1.0) * float(np.hypot(max(_unsq["C"][0], H2 - _unsq["C"][0]),
                                                      max(_unsq["C"][1], W2 - _unsq["C"][1])))
        _t, _b, _l, _r = _t + _ex, _b + _ex, _l + _ex, _r + _ex
    if _tier_rot:
        _ex = max(_rot_edge(_s, np.hypot(max(_rot_C[0], H2 - _rot_C[0]), max(_rot_C[1], W2 - _rot_C[1])))
                  for _s in secs)
        _t, _b, _l, _r = _t + _ex, _b + _ex, _l + _ex, _r + _ex
    _t, _b = int(np.ceil(_t)), int(np.ceil(_b))
    _l, _r = int(np.ceil(_l)), int(np.ceil(_r))
    _H, _W = H2, W2
    # FRAMES FAR APART (2026-12-05): a camera re-pointed by hand, or a
    # long lens on a fixed tripod. No useful rectangle is common to all the
    # exposures (1804 x 3676 px to trim of a 4016 x 6016 frame on a test set,
    # which the rule below refused, leaving every exposure's filled-out edges
    # in the merge at full weight: blocks, streaks and colour). Then each
    # exposure counts in the merge only where it has data of its own (its
    # frame less its invalid border, _cov_of below), and the picture is cut
    # to the rectangle that holds all of them instead of the one they share.
    _mosaic = (bool(_cov_tiers) or (_t + _b) > 0.6 * _H or (_l + _r) > 0.6 * _W) and not _sub
    if _mosaic:
        _ut, _ub, _ul, _ur = float(_H), float(_H), float(_W), float(_W)
        for _s in secs:
            _e = _edge.get(_s, [0.0, 0.0, 0.0, 0.0])
            _cy2, _cx2 = 2 * abs_shift[_s][0], 2 * abs_shift[_s][1]
            _ut = min(_ut, max(0.0, _e[0] + _cy2)); _ub = min(_ub, max(0.0, _e[1] - _cy2))
            _ul = min(_ul, max(0.0, _e[2] + _cx2)); _ur = min(_ur, max(0.0, _e[3] - _cx2))
        progress.log(f"frames far apart: the exposures share only {max(_W - _l - _r, 0)}x{max(_H - _t - _b, 0)} px, "
                     f"so each one counts where it has data of its own; kept "
                     f"{_W - int(np.ceil(_ul)) - int(np.ceil(_ur))}x{_H - int(np.ceil(_ut)) - int(np.ceil(_ub))} px", None)
        stats["mosaic"] = {"common_px": [int(max(_W - _l - _r, 0)), int(max(_H - _t - _b, 0))],
                           "exposures_by_coverage": sorted(f"{x:g}" for x in _cov_tiers)}
        _t, _b, _l, _r = (int(np.ceil(_ut)), int(np.ceil(_ub)), int(np.ceil(_ul)), int(np.ceil(_ur)))
    if (_t + _b) > 0.6 * _H or (_l + _r) > 0.6 * _W:
        progress.log(f"[warn] alignment trim {_t + _b}x{_l + _r} px exceeds half "
                     f"the frame, not trimmed", None)
        _t = _b = _l = _r = 0
    if _t or _b or _l or _r:
        _t2, _l2 = _t - _t % 2, _l - _l % 2        # keep the Bayer phase
        crop_origin = (_t2, _l2)
        stats["autocrop_px"] = {"top": _t2, "bottom": int(_b), "left": _l2,
                                "right": int(_r),
                                "kept": f"{_W - _l2 - int(_r)}x{_H - _t2 - int(_b)}"}
        progress.log(f"alignment border trimmed: {_t2}/{_b} top/bottom, "
                     f"{_l2}/{_r} left/right -> "
                     f"{_W - _l2 - int(_r)}x{_H - _t2 - int(_b)} px", None)
    else:
        crop_origin = (0, 0)
    _kh = H2 - crop_origin[0] - int(_b)
    _kw = W2 - crop_origin[1] - int(_r)

    _tier_hi = tier_headroom(wb, cam2rgb)
    # 20px is 3.2% of the reference lunar radius. Left absolute it would be a
    # tenth of a 200px disc, feathering the merge weights across a tenth of the
    # Moon; tied to the measured radius it means the same thing everywhere.
    _feather = float(np.clip(0.032 * (R_measured or 620.0), 8.0, 40.0))
    # Puts a flat-corrected value back into raw units for the clipping test
    # below. 1.0 everywhere when no flat was applied.
    _fsat = None
    if flat_master is not None and flat_master.shape == (H2, W2):
        _fsat = _flat.superpixel_full(flat_master)
    # THE TRIAL ADVISES; IT DOES NOT DECIDE.
    #
    # 0.22.28 through .30 tried to pick the feather automatically from a
    # half-resolution reconstruction of the merge. Three releases, and it still
    # read 99% on a bracket the offline bench measures at 13% -- the same
    # function, run on arrays rebuilt from that dataset's own exported tiers,
    # returns 0.33, so the estimator is not wrong about the maths, it is wrong
    # about what `stacks_half` and `sat_half` actually contain at this point.
    # Until that is understood the number has not earned a decision.
    #
    # So the feather is a SETTING (GUI: "Merge weight"), and the trial prints
    # what it measured next to it, with its own disagreement stated. A control
    # the user can see and change in a second beats a guess that silently picks
    # wrong -- which is what shipped a pink rim on one test set twice.
    _fm = (os.environ.get("ECLIPSEFORGE_FEATHER") or feather or
           _FEATHER_DEFAULT).lower()
    if _fm not in ("plain", "taper", "masked"):
        _fm = _FEATHER_DEFAULT
    stats["feather_mode"] = _fm
    _fratio = float("nan")
    try:
        _adv, _fratio = _pick_feather(
            stacks_half, sat_half, secs, cal, pedestal,
            float(color_info["sat_level"]), cym, cxm, _Rseed, _walpha,
            _feather / 2.0, progress, advise_only=True)
        if np.isfinite(_fratio):
            stats["feather_ratio"] = round(_fratio, 4)
            # (2026-11-16) plain info: the trial's estimator is not trusted to
            # choose (the report says why), so the log no longer reads as advice
            progress.log(
                f"merge weight: {FEATHER_NAMES.get(_fm, _fm)} (setting); trial: "
                f"plain feather {100 * _fratio:.0f}% of leak-free at 1.02 R "
                f"(recorded for the report, not a recommendation)", None)
        else:
            progress.log(f"[warn] merge weight: {FEATHER_NAMES.get(_fm, _fm)} "
                         f"(setting); trial ratio not measurable", None)
    except Exception as _e:
        progress.log(f"[warn] merge weight: {FEATHER_NAMES.get(_fm, _fm)} (setting); "
                     f"trial skipped ({_e})",
                     None)
    # DO NOT write the choice back into os.environ. 0.22.28 did, so that the
    # merge loop could pick it up -- and the app is ONE LONG-RUNNING PROCESS.
    # The first folder's trial set the variable, every later folder in the same
    # session read it at startup, skipped its own trial, and reported "feather
    # held at 'plain' by ECLIPSEFORGE_FEATHER". The reference test set chose plain,
    # and another test set -- which needs the leak-free weight -- then inherited
    # it and came out with the pink rim the trial exists to prevent.
    # `_fm` is passed to _feather_weight explicitly below, so nothing needs the
    # environment; writing to it only leaked state between runs.

    _cp = None
    if str(colour_planes) == "auto":
        progress.log("colour planes: measuring R/B offset against G on the "
                     "lunar limb...", None)
        # LARGE MOON (0.31.2): an exposure whose frames were placed on the Moon
        # one by one has no clean limb in its stack. On a test set the two
        # shortest exposures gave the same offsets to 0.05 px (red +1.57/+1.15,
        # blue -1.05/-0.79 px, along the dispersion direction), the third --
        # its Moon moving 40 px across the stack -- read red +2.78/+0.14, and
        # that one reading vetoed the correction: 3.3 px between red and blue
        # stayed in the picture. Below LARGE_MOON_FRAC nothing changes.
        _cp = measure_colour_planes(stacks_bayer, secs, demosaic_method, progress,
                                    skip=(set(_pfm_tiers) if (_bigmoon and _pfm_tiers) else None))
        if _cp is not None:
            stats["colour_planes"] = {k: v for k, v in _cp.items()
                                      if not isinstance(k, int)}
    if _sub:
        _cp = _sub["ref"].get("cp")
    if _unsq is not None and not _sub:
        # the dispersion vector (red -> blue) points to the zenith; the oval's
        # short axis must lie along it (either way round)
        _ok, _note = False, "no colour-plane measurement to check the axis against"
        try:
            if _cp is not None and _cp.get(0) is not None and _cp.get(2) is not None:
                _dv = np.asarray(_cp[2], float) - np.asarray(_cp[0], float)      # (dy, dx), B - R
                if np.hypot(*_dv) > 0.3:
                    _da = float(np.degrees(np.arctan2(_dv[0], _dv[1])) % 180.0)
                    _diff = abs(_da - _unsq["phi_short_deg"]) % 180.0
                    _diff = min(_diff, 180.0 - _diff)
                    _ok = _diff <= UNSQUASH_AXIS_TOL
                    _note = (f"dispersion direction {_da:.0f} deg, short axis "
                             f"{_unsq['phi_short_deg']:.0f} deg ({_diff:.0f} deg apart)")
                else:
                    _note = "dispersion too small to give a direction"
        except Exception as _e:
            _note = f"axis check failed ({_e})"
        if _ok or os.environ.get("ECLIPSEFORGE_FORCE_UNSQUASH", "") not in ("", "0"):
            _unsq["confirmed"] = True
            progress.log(f"[ok] limb oval: {_note}; the merge is stretched "
                         f"{100 * (_unsq['ratio'] - 1):.2f}% along the short axis "
                         f"(one resample, folded into the tier shift)", None)
            stats["unsquash"] = {k: v for k, v in _unsq.items() if k != "S"}
        else:
            progress.log(f"limb oval: {_note}; not corrected", None)
            stats.setdefault("limb_oval", {})["skipped"] = _note
            _unsq = None
    if _sub:
        _unsq = _sub["ref"].get("unsq")
    acc = np.zeros((H2, W2, 3), np.float32)
    wsum = np.zeros((H2, W2), np.float32)
    # the noise map: each tier's (A - B) through the same steps and weights
    accN = (np.zeros((H2, W2, 3), np.float32)
            if (_halfstack and not _sub and any(v is not None for v in noise_bayer.values())) else None)
    # the merge's own photon noise, propagated through the weights (see the
    # note where merge_noise.npy is written)
    vacc = np.zeros((H2, W2), np.float32)
    _angmap = None
    # Pixels the SHORTEST tier already cannot hold. If the longest tier cannot
    # hold them either then no tier can, and without a fallback they leave the
    # merge as exact zeros -- black. See the fill below the loop.
    _fill_idx = None
    _fill_rgb = None

    # colour-plane move AND tier shift in one cubic pass per channel (see
    # _cp_shift); the shift used to sit below the camera matrix. The next
    # tier(s) are demosaiced and shifted in the background while this one is
    # merged (parallel.Prefetch): that pair is the bulk of the time per tier
    def _prep_tier(s_):
        ady_, adx_ = abs_shift[s_]
        return _cp_shift(_demosaic(stacks_bayer[s_], demosaic_method), _cp,
                         2 * ady_, 2 * adx_, unsq=_uq(s_))
    from .parallel import Prefetch as _Prefetch
    _pf = _Prefetch(_prep_tier, secs)
    for k, s in enumerate(secs):
        ady, adx = abs_shift[s]
        ady, adx = 2 * ady, 2 * adx
        rgb = _pf.get(s)
        # cmax is the CLIPPING test, so it has to be measured in raw units,
        # before white balance. WB runs at G=1, so the red gain (~2.1x) used to
        # push a red pixel past 0.97*sat_level while its photosite sat at only
        # 0.45 of saturation: every tier declared prominence H-alpha clipped a
        # full stop early, the shortest one included, and with no tier holding
        # weight there the merge filled prominence cores by leakage from tens
        # of px away. Neutral pixels are unaffected either way -- for a neutral
        # subject green is the largest raw channel and WB leaves it alone --
        # which is why this never showed on the corona itself.
        # THE CLIPPING TEST IS ASKED OF THE MOSAIC, NOT OF THE DEMOSAICED
        # RESULT. See raw.cfa_clip_max: two of every pixel's three channels are
        # interpolated through 5x5 kernels with negative lobes, so a pixel next
        # to a saturated photosite could come out below threshold and enter the
        # merge unflagged, carrying a value partly reconstructed from a
        # photosite that hit the ceiling.
        cmax = _cp_clip(cfa_clip_max(stacks_bayer[s]), _cp)
        if _fsat is not None:
            cmax *= _fsat            # back to raw units -- see _fsat above
        # a photosite clipped in ANY frame of the tier is clipped for the tier
        # (the stacked mean of one clipped and three clean frames passed the
        # test above, low by a quarter of the overshoot)
        _su = sat_half.get(s)
        if _su is not None and _su.any():
            _suf = np.repeat(np.repeat(_su, 2, axis=0), 2, axis=1)[:cmax.shape[0], :cmax.shape[1]]
            if _suf.shape == cmax.shape:
                cmax = np.where(_suf, np.float32(sat_level), cmax)
            del _suf
        _nclip_before = float((rgb.max(axis=2) *
                               (_fsat if _fsat is not None else 1.0)
                               > 0.97 * sat_level).mean())
        _nclip_after = float((cmax > 0.97 * sat_level).mean())
        if _nclip_after > _nclip_before:
            stats.setdefault("cfa_clip_extra", {})[f"{s:g}"] = \
                round(100.0 * (_nclip_after - _nclip_before), 3)
        # The shared pedestal comes off HERE: after demosaic, before white
        # balance. A black-level residual is one number per photosite, so it is
        # the same in all three channels at this point and becomes three
        # different numbers the moment the WB gains are applied. Subtracting it
        # before the clipping test would be wrong too -- cmax is a question
        # about the sensor's ceiling, not about the scene.
        #
        # KNOWN APPROXIMATION, WITH A FLAT. The flat is divided out before
        # stacks_half is built, so a pedestal that is genuinely constant in RAW
        # units arrives here already divided by the flat, and both the fit and
        # this subtraction treat it as constant instead. The error is the flat's
        # own departure from unity -- a few percent of a few ADU, so hundredths
        # of an ADU, against an effect of 3-6. Not worth fitting in the raw
        # domain, but worth writing down: the one dataset here that carries a
        # master flat is also the one whose fitted pedestal is consistent with
        # zero, so this has never been exercised on data that needs it.
        if _lfK is not None:
            # The published per-channel affine, in the raw channel domain and before
            # white balance -- the same place the shared pedestal came off, and
            # for the same reason: this is where a black-level residual is one
            # number per photosite. The white balance and the camera matrix are
            # both linear, so an affine applied here stays affine after them;
            # the matrix mixes the three offsets, which is correct, because an
            # offset in a camera channel IS an offset in a mixture of the
            # output channels.
            if pedestal:
                rgb -= np.float32(pedestal)     # the common part, as always
            if ped_channel is not None:
                # Exact after demosaic, not an approximation: Malvar's
                # gradient-correction terms are differences of neighbouring
                # samples, so they vanish on a field that is constant within
                # each channel. A constant per-channel offset therefore comes
                # out of the demosaic as the same constant per channel.
                rgb -= ped_channel[None, None, :]
            rgb /= np.float32(s)
            rgb *= _lfK[s][None, None, :]     # then the per-pair transform
            rgb += _lfQ[s][None, None, :]
            rgb *= wb[None, None, :]
            rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
        else:
            if pedestal:
                rgb -= np.float32(pedestal)
            if ped_channel is not None:
                rgb -= ped_channel[None, None, :]   # see the note above
            rgb *= wb[None, None, :]
            rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
            rgb /= np.float32(s * cal[s])
        # CUBIC, NOT BILINEAR. The shifts are sub-pixel -- they come out of a
        # least-squares network, so they are fractional even though every
        # correlation peak was integer -- which means every tier but the
        # reference is RESAMPLED, and a bilinear resample is a low-pass filter
        # applied before any detail layer ever sees the data.
        #
        # Measured as the amplitude a sinusoid keeps through one sub-pixel
        # shift, averaged over shifts of 0.25, 0.5 and 0.75 px:
        #
        #     feature size   order=1   order=3   order=5
        #        1.4 px       0.698     0.962     0.994
        #        2.8 px       0.562     0.877     0.962
        #        4.0 px       0.763     0.981     0.998
        #        8.0 px       0.937     0.999     1.000
        #
        # 1.4 px is what this image resolves and the finest scale MGN runs at,
        # so bilinear was discarding 30% of it, and 44% at 2.8 px, on eleven of
        # the twelve tiers. That is a lot of the "why is there no fine
        # structure" question answered before any filter is blamed for it.
        #
        # THE COST, both measured. Cubic overshoots a hard step edge by 10%
        # (order=5 by 12%), and the lunar limb is a hard step edge -- but the
        # disc mask sits at R + 8 px and the overshoot is one pixel wide, so it
        # lands inside the mask; saturated regions are already excluded by the
        # mosaic clipping test and its collar. And it is slower: 8.1 s against
        # 1.3 s per full-frame channel here, about five minutes on a twelve-tier
        # 8000 x 5400 stack.
        #
        # The masks below stay at order=1 on purpose: they are validity, not
        # signal, and ringing a mask invents partial validity at every edge.
        # (The shift itself now happens in _cp_shift at the top of the loop,
        # folded into the colour-plane move; the argument above is unchanged.)
        # LDIC's k_i(phi), q_i(phi) -- applied AFTER the shift, so the azimuth
        # map is the common frame's. Mean-preserving (see
        # _fit_azimuthal_affine), so this only removes the variation around the
        # limb that a scalar cal[s] cannot carry. Same correction on all three
        # channels: k is a gain on the incident light and q is a black-level
        # residual, which is one number per photosite at this point -- exactly
        # the argument that puts the shared pedestal before white balance.
        if _ldic.get(s) is not None:
            if _angmap is None:
                # Azimuth itself, not a segment index. 0.22.26 built a segment
                # INDEX here and looked k and q up in a 60-entry table, which
                # made a smooth function into a 60-step staircase: a hard gain
                # discontinuity every 6 degrees, running from the disc to the
                # frame edge. On one test set, where k spans 82%, the
                # steps between neighbouring segments reach ~17% and the whole
                # frame filled with radial wedges. Reported on 0.22.32.
                _yy = np.arange(H2, dtype=np.float32)[:, None] - 2.0 * cym
                _xx = np.arange(W2, dtype=np.float32)[None, :] - 2.0 * cxm
                # A 16384-entry index, not a per-pixel trig evaluation: eight
                # cos/sin passes over an 8100x5357 frame, once per tier, is
                # gigabytes of temporaries for nothing. At this table size the
                # residual step is 0.06% of k, three orders below the 17% the
                # 60-segment lookup was making.
                _angmap = ((np.arctan2(_yy, _xx) % (2 * np.pi))
                           / (2 * np.pi) * _LDIC_TABLE).astype(np.uint16)
                np.minimum(_angmap, _LDIC_TABLE - 1, out=_angmap)
                # ... and the radius, to keep the correction inside the band it
                # was actually fitted on (1.0-2.5 R). Beyond that it was pure
                # extrapolation applied at full strength out to the corners,
                # which is what put broad fans into the outer field even where
                # the steps were invisible. Cosine taper to identity over the
                # half-radius above the fit's outer edge.
                _rmapf = np.sqrt(_yy * _yy + _xx * _xx, dtype=np.float32)
                del _yy, _xx
                _r_in = np.float32(2.0 * _ldic_rout)          # half-res -> full
                _r_out = np.float32(2.0 * _ldic_rout + _Rseed)
                _t = np.clip((_rmapf - _r_in) / max(float(_r_out - _r_in), 1e-6),
                             0.0, 1.0)
                _ldic_amp = (0.5 * (1.0 + np.cos(np.pi * _t))).astype(np.float32)
                del _t
                # AND THE SAME AT THE INNER EDGE, which this did not have.
                #
                # The fit's band is 1.0-2.5 R. The taper above stopped the
                # extrapolation past 2.5 R and nothing stopped it below 1.0 R,
                # so the full correction ran all the way to r = 0 -- straight
                # through the occulted disc, where there is no signal at all.
                # `q` is an OFFSET, so what it writes there is not a small
                # correction to something: it IS the something. rgb = 0*k + q
                # leaves q(phi) standing on its own, which prints as a
                # pinwheel centred on the Moon, and an order-4 trigonometric
                # polynomial is exactly what a pinwheel looks like.
                #
                # Measured on a FITS test set's exported 1/4 s tier, azimuthal swing
                # of the median in 24 sectors: 60% at 0.2-0.6 R and 55% at
                # 0.6-0.95 R, inside a disc that should be featureless. The
                # composite hides it under the disc mask; an exported tier does
                # not, and neither does anything that samples across the limb.
                #
                # Faded to identity BELOW 1.0 R rather than at it, so the
                # corona from the limb outward -- the part the fit is actually
                # for, and where the detail layers are most sensitive -- is
                # untouched.
                _ri_hi = np.float32(2.0 * _Rseed)                 # 1.0 R
                _ri_lo = np.float32(2.0 * _Rseed * 0.85)          # 0.85 R
                _ti = np.clip((_ri_hi - _rmapf) / max(float(_ri_hi - _ri_lo), 1e-6),
                              0.0, 1.0)
                _ldic_amp *= (0.5 * (1.0 + np.cos(np.pi * _ti))).astype(np.float32)
                del _rmapf, _ti
            _kk, _qq, _ck, _cq = _ldic[s]
            _ktab, _qtab = _ldic_tables(_kk, _qq, _ck, _cq)
            # gain first, then offset, each freed before the next -- these are
            # full-frame float32 arrays and the merge loop is already the
            # memory high-water mark of the run
            _kf = _ktab[_angmap]
            _kf -= np.float32(1.0)             # taper to identity (k=1, q=0)
            _kf *= _ldic_amp                   # outside the fitted band
            _kf += np.float32(1.0)
            rgb *= _kf[:, :, None]
            del _kf
            _qf = _qtab[_angmap]
            _qf *= _ldic_amp
            rgb += _qf[:, :, None]
            del _qf
        # THE MERGE WEIGHT NEEDS BOTH ENDS, NOT JUST THE TOP.
        #
        # This was a high-end shoulder alone: full weight for every pixel below
        # the knee, including one holding nothing but read noise. Every source
        # says otherwise. Druckmuller, Rusin & Minarovjech 2006, requirement (b)
        # on p.134: "w = 0 in substantially underexposed OR overexposed parts of
        # the corona". Druckmullerova's thesis p.48: the weight is "equal to one
        # on a majority of the dynamic range, equal to zero in the highest AND
        # THE LOWEST part of the dynamic range, with gradual and continuous
        # transitions", because "the lowest part of the dynamic range contains
        # mostly noise. Adding it to the composed image would only increase its
        # noise". The talk's slide shows the same trapezoid.
        #
        # It matters here more than it would elsewhere because _pick_weight_alpha
        # settled on alpha = 0.55, and for s < 1 that gives the SHORT tiers MORE
        # relative weight than alpha = 1 would -- deliberately, since it buys
        # +106% coherent detail at the limb. The cost was paid in the outer
        # field, where those same tiers hold no signal at all. A per-pixel floor
        # is what lets the exponent buy the limb without paying out there; one
        # global exponent cannot separate the two.
        #
        # MEASURED by rebuilding the merge from the reference set's exported tiers (all
        # 14) and looking at azimuthal scatter about a smooth profile, which in
        # a shell that should be smooth is noise:
        #
        #   shell        as shipped   floor 0.002  floor 0.005  floor 0.01
        #   1.2-1.8 R      0.3189       0.3189       0.3189      0.3190
        #   1.8-2.6 R      0.1162       0.1150       0.1140      0.1129
        #   2.6-3.4 R      0.0299       0.0289       0.0282      0.0276
        #   3.4-4.2 R      0.0135       0.0127       0.0123      0.0119
        #
        # Monotone, nothing lost where the corona is bright, and the gain grows
        # with radius exactly as the mechanism predicts: -2.8%, -7.7%, -11.9%.
        #
        # CAVEAT, stated because it is not a clean test: that reconstruction ran
        # on the sRGB-encoded 8-bit-decoded exports at quarter resolution, not on
        # the real linear merge, and its "noise" includes any real azimuthal
        # structure finer than the 9-bin smooth. The DIRECTION is supported by
        # three independent sources and by the measurement; the exact magnitude
        # is not something this test can pin down. Hence a conservative floor.
        knee = _MERGE_KNEE * sat_level
        wsat = 0.5 * (1.0 + np.tanh((knee - cmax) / (0.06 * sat_level)))
        # Kept separately, and shifted with the weight, because the feather
        # below must not carry weight across it. See _feather_weight.
        _valid = (cmax <= 0.97 * sat_level).astype(np.float32)
        wsat[cmax > 0.97 * sat_level] = 0.0
        _lo = _MERGE_FLOOR * sat_level
        if _lo > 0:
            wsat *= 0.5 * (1.0 + np.tanh((cmax - _lo) / (0.5 * _lo)))
        wsat = _place(wsat, ady, adx, order=1, mode="nearest", cval=0, unsq=_uq(s))
        _valid = _place(_valid, ady, adx, order=1, mode="nearest", cval=0, unsq=_uq(s))
        # s**alpha, not s: alpha is 1.0 unless the trial above measured that
        # tilting toward the shorter, sharper tiers buys limb detail without
        # costing the outer field. See _pick_weight_alpha.
        _wf = _feather_weight(wsat, _valid, _feather, _fm)
        if _fm == "plain" and k > 0:
            # THE BLENDED EDGE'S LEAK IS MADE ACHROMATIC (0.23.8).
            #
            # The plain blur hands this tier weight where it is clipped, and
            # a clipped pixel under-reports -- that is the documented trade
            # above, and the luminance error is what covers the rings. But the
            # three channels do not clip together. Measured on one test set's
            # raws (1/8 s at 1.02-1.08 R): R and G on the plateau in 90-96% of
            # photosites, B in 17-48%, because the raw channels sit at
            # G:R:B = 1:1:0.25. So the leaked value has R and G capped and B
            # not: a magenta pixel. A two-tier merge of 1/125 and 1/8 s put
            # R/G 0.83 -> 0.90 and B/G 0.40 -> 0.59 at 1.02 R, and the full
            # 12-tier merge, where four clipped tiers leak at up to 4.6x the
            # weight, doubled B/G in a 35 px band at the limb: the diffuse
            # magenta ring that was reported. The exact edge does not do it.
            #
            # Here the clipped pixel keeps ITS OWN brightness -- so the
            # luminance leak, and with it the ring cover, is unchanged
            # (measured 0.78 of truth at 1.02 R against 0.76 before) -- but
            # takes the chroma of the tiers already merged, which are the
            # shorter ones, unclipped there. Bench: R/G 0.829 against a truth
            # of 0.832, B/G 0.413 against 0.404. Tiers merge shortest first,
            # so `acc / wsum` at this point is exactly that composite; where no
            # shorter tier has weight (wsum == 0) nothing is touched.
            _inv = (_valid < 0.5) & (wsum > 0)
            if _inv.any():
                _cmp = acc[_inv] / wsum[_inv][:, None]
                _lc = (0.2126 * _cmp[:, 0] + 0.7152 * _cmp[:, 1]
                       + 0.0722 * _cmp[:, 2])
                _own = rgb[_inv]
                _lt = (0.2126 * _own[:, 0] + 0.7152 * _own[:, 1]
                       + 0.0722 * _own[:, 2])
                _g = _lc > 0
                _own[_g] = _cmp[_g] * (_lt[_g] / _lc[_g])[:, None]
                rgb[_inv] = _own
                del _cmp, _lc, _own, _lt, _g
            del _inv
        # TODO 21: the weight asks the MEASURED exposure (s * cal[s]) when the
        # headers clearly disagree with the data, the stated one otherwise
        _wexp = s * float(cal.get(s, 1.0)) if _weight_exposure_mode(cal, progress) == "measured" else s
        w = np.float32(_wexp ** _walpha) * _wf
        if _mosaic:
            # this exposure's own data: its frame less its invalid border, with
            # a ramp inward, placed as the exposure is
            _e = _edge.get(s, [0.0, 0.0, 0.0, 0.0])
            _rw = np.float32(max(8.0, _COV_RAMP * max(H2, W2)))
            # (+1: the outermost own pixel still counts a little, so the frame's
            # last row and column are not left without any exposure)
            _cv = np.clip((np.minimum(np.minimum(_yv[:, None] - np.float32(_e[0]), np.float32(H2 - 1 - _e[1]) - _yv[:, None]),
                                      np.minimum(_xv[None, :] - np.float32(_e[2]), np.float32(W2 - 1 - _e[3]) - _xv[None, :]))
                           + np.float32(1.0)) / _rw, 0.0, 1.0).astype(np.float32)
            w *= _place(_cv, ady, adx, order=1, mode="constant", cval=0.0, unsq=_uq(s))
            del _cv
        mw = moon_weight(s)
        if mw is not None:
            w *= mw
        if k == 0:
            # Remember where the shortest tier's weight is EXACTLY zero, and
            # this tier's value there. Exact zero happens only inside a tier's
            # clipping contour (and, with the taper, one feather-width inside
            # it); everywhere else the weight is small but positive. The lunar
            # disc is excluded -- every tier's weight is zero there by design
            # and that region is meant to stay black.
            _hz = _wf <= 0.0
            if mw is not None:
                _hz &= mw > 0.0
            _fill_idx = np.nonzero(_hz.ravel())[0]
            _fill_rgb = (rgb.reshape(-1, 3)[_fill_idx].copy()
                         if _fill_idx.size else None)
            del _hz
        del _wf
        if mw is not None:
            del mw
        if export_tiers:
            _write_tier_tiff(folder, s, cal[s], sat_level, _tier_hi,
                             rgb[crop_origin[0]:crop_origin[0] + _kh,
                                 crop_origin[1]:crop_origin[1] + _kw],
                             len(tiers[s]), tier_linear, progress)
        acc += w[:, :, None] * rgb
        wsum += w
        if accN is not None and noise_bayer.get(s) is not None:
            # the same linear steps as the tier itself; offsets (pedestal,
            # the per-channel q) cancel in a difference and are left out
            _rn = _cp_shift(_demosaic(noise_bayer[s].astype(np.float32), demosaic_method), _cp,
                            ady, adx, unsq=_uq(s))
            if _lfK is not None:
                _rn /= np.float32(s)
                _rn *= _lfK[s][None, None, :]
                _rn *= wb[None, None, :]
                _rn = (_rn.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
            else:
                _rn *= wb[None, None, :]
                _rn = (_rn.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
                _rn /= np.float32(s * cal[s])
            accN += w[:, :, None] * _rn
            del _rn
        # var(x) of a tier's rate x = ADU * rpa is x * rpa / (gain * n): photon
        # noise in ADU, scaled to rate units; the gain is calibrated later
        _rpa = (float(np.mean(_lfK[s])) / s) if _lfK is not None else 1.0 / (s * cal[s])
        _nfr = max(int(quality.get(s, {}).get("n_stacked", len(tiers[s]))), 1)
        _lt = np.clip(0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2], 0, None)
        vacc += (w * w) * _lt * np.float32(_rpa / _nfr)
        del _lt
        del rgb, w, wsat, cmax, _valid
        progress.log(f"merged tier {s:g}s", 0.55 + 0.3 * (k + 1) / n)
    _pf.close()
    # WHERE NO TIER HAS ANY WEIGHT, THE MERGE USED TO PRODUCE BLACK.
    #
    # `hdr = acc / max(wsum, 1e-9)` is 0/0 at every pixel that is clipped in all
    # tiers, and 0 is not a plausible value for the brightest thing in the frame
    # -- it is a hole. It showed on a test set in 0.22.35: the core
    # of a prominence came out as a black sliver inside the prominence.
    #
    # It appeared with 0.22.35 and was not caused by it. Measured on that set's
    # shortest tier (1/125 s), against the two saturation levels:
    #
    #     sat_level 13978 (<= 0.22.34)   threshold 13558 ADU        0 photosites
    #     sat_level 12925 (0.22.35)      threshold 12537 ADU      227 photosites
    #
    # The data on that body plateaus at 13255 ADU above black, so with the old
    # container-ceiling saturation level the clipping test could not fire AT ALL
    # -- `_valid` was 1 everywhere, the taper never tapered, and no pixel could
    # lose all its weight. The hole is what a working clipping test looks like
    # when the bracket does not reach short enough to hold the prominence core.
    #
    # Why only the Photometric ('taper') and 'masked' weights show it: those
    # multiply by `_valid` and are therefore exactly zero on a clipped pixel.
    # The Detail weight ('plain') is a plain Gaussian blur with no such factor,
    # so weight leaks in from unclipped neighbours and the hole fills itself --
    # with clipped, under-reporting data. That is not the weight being right; it
    # is the same leak that dragged the inner corona down and printed the pink
    # rim, doing something cosmetically useful for once.
    #
    # The fallback: use the SHORTEST tier's value, which is the least saturated
    # estimate that exists. It is a lower bound, not a measurement -- the true
    # value is somewhere above it -- but a lower bound in a prominence core
    # reads as a blown highlight, which is honest, while zero reads as a hole
    # that no amount of stretching can repair. The fix for the picture is a
    # shorter tier at the top of the bracket; the report says so.
    _nfill = 0
    _nowt = None            # the filled pixels, when there are any
    if _fill_idx is not None and _fill_idx.size and _fill_rgb is not None:
        _sel = wsum.ravel()[_fill_idx] <= 0.0
        _nfill = int(_sel.sum())
        if _nfill:
            _hidx = _fill_idx[_sel]
            acc.reshape(-1, 3)[_hidx] = _fill_rgb[_sel]
            wsum.ravel()[_hidx] = 1.0
            _nowt = np.zeros(wsum.shape, bool)
            _nowt.ravel()[_hidx] = True
            vacc.ravel()[_hidx] = 0.0
            del _hidx
        del _sel
    del _fill_idx, _fill_rgb
    stats["all_clipped_px"] = _nfill
    if _nfill:
        progress.log(
            f"[odd] {_nfill} px saturated in every tier (shortest "
            f"{_exp_name(secs[0])}): filled from that tier, lower bound only", None)
    hdr = acc / np.maximum(wsum[:, :, None], 1e-9)
    if accN is not None:
        try:
            _nz = accN / np.maximum(wsum[:, :, None], 1e-9)
            if _nowt is not None:
                _nz[_nowt] = 0.0
            if crop_origin != (0, 0) or (_kh, _kw) != (H2, W2):
                _nz = _nz[crop_origin[0]:crop_origin[0] + _kh, crop_origin[1]:crop_origin[1] + _kw]
            np.save(os.path.join(wd, "noise_lum.npy"),
                    (0.2126 * _nz[:, :, 0] + 0.7152 * _nz[:, :, 1] + 0.0722 * _nz[:, :, 2]).astype(np.float32))
            _nsc = float(np.std(_nz[::7, ::7])) or 1.0
            np.save(os.path.join(wd, "noise_rgb.npy"), (_nz / np.float32(_nsc)).astype(np.float16))
            json.dump({"rgb_scale": _nsc,
                       "tiers": {f"{x:g}": (quality.get(x, {}).get("noise_halves")) for x in secs},
                       "without": [f"{x:g}" for x in secs if noise_bayer.get(x) is None]},
                      open(os.path.join(wd, "noise_tiers.json"), "w"), indent=1)
            _wo = [x for x in secs if noise_bayer.get(x) is None]
            progress.log("noise map: half-stacks merged" + (
                f"; {len(_wo)} exposure(s) of one frame carry no measurement ("
                + ", ".join(_exp_name(x) for x in _wo) + ")" if _wo else ""), None)
            del _nz
        except Exception as _e:
            progress.log(f"[warn] noise map not written ({_e})", None)
        accN = None
    elif _halfstack and not _sub:
        progress.log("noise map: no exposure has two frames or more; nothing to measure", None)
    noise_bayer = {}
    if _sub:
        del acc, vacc
        return {"hdr": hdr, "wsum": wsum, "crop": (tuple(crop_origin), _kh, _kw),
                "offset": stats.get("bracket_offset"),
                "photometry": stats.get("photometry_applied")}
    # THE MERGE'S OWN NOISE (TODO 1e, 0.24). detail.photon_floor models the
    # noise as C/sqrt(L) with one C from the far field, i.e. as if every pixel
    # had been exposed like the far field. Near the limb the merge is carried
    # by the SHORT tiers and holds far fewer photons than its brightness says:
    # measured 14x too low at 1.03 R. Propagated here instead -- sum w^2 var /
    # (sum w)^2 -- as a relative sigma; detail.py scales it to photon_floor in
    # the far field and uses whichever is larger.
    _vmerge = vacc / np.maximum(wsum * wsum, 1e-18)
    _lmerge = (0.2126 * hdr[:, :, 0] + 0.7152 * hdr[:, :, 1] + 0.0722 * hdr[:, :, 2])
    _relnoise = np.where(_lmerge > 0, np.sqrt(np.maximum(_vmerge, 0)) / np.maximum(_lmerge, 1e-12), 0.0)
    del vacc, _vmerge, _lmerge
    # (_kh, _kw) can differ from (H2, W2) with crop_origin still (0,0) when the
    # trim is bottom/right only. The tier TIFFs were already being sliced in
    # that case while the render was not, so the two came out different sizes
    # and the render kept a band of edge-replicated pixels.
    if crop_origin != (0, 0) or (_kh, _kw) != (H2, W2):
        hdr = hdr[crop_origin[0]:crop_origin[0] + _kh,
                  crop_origin[1]:crop_origin[1] + _kw]
    del acc, wsum
    # A RADIANCE CANNOT BE NEGATIVE (0.22.79). Nothing in the merge itself can
    # produce one -- the weights and the data are non-negative -- so a negative
    # channel here always means an OFFSET was subtracted that should not have
    # been, and the only offsets in the chain are the shared pedestal and the
    # linear fit's per-channel q. It is worth saying out loud rather than
    # clipping in silence: on one long-focal-length test set this was 100% of the red
    # channel beyond 4 R, and it printed as a cyan ring nobody could explain
    # from the log.
    _neg = hdr < 0
    _nfrac = float(_neg.mean())
    if _nfrac > 1e-4:
        _worst = int(np.argmax([float(_neg[:, :, c].mean()) for c in range(3)]))
        progress.log(
            f"[warn] {100 * _nfrac:.1f}% of merged samples negative "
            f"(worst {'RGB'[_worst]} {100 * _neg[:, :, _worst].mean():.0f}%, "
            f"pedestal {pedestal:+.2f} ADU): clamped at zero", None)
        stats["merge_negative_frac"] = round(_nfrac, 5)
    np.clip(hdr, 0.0, None, out=hdr)
    if str(bracket_mode or "tiers").lower() == "hdr":
        if _bracket_of:
            from .bracketmode import hdr_per_bracket as _hpb
            hdr = _hpb(folder, wd, hdr, _bracket_of,
                       {p_: meta[p_]["sec"] for p_ in _bracket_of},
                       {p_: _epoch(meta[p_]["ts"]) for p_ in _bracket_of},
                       _run_kw,
                       {"stacks_half": stacks_half, "sat_half": sat_half,
                        "abs_shift": dict(abs_shift), "secs": list(secs),
                        "cp": _cp, "unsq": _unsq,
                        "crop": (tuple(crop_origin), _kh, _kw)},
                       progress, stats)
            np.clip(hdr, 0.0, None, out=hdr)
        else:
            progress.log("HDR per bracket: one bracket only (shot once through), "
                         "merged as usual", None)
            stats["bracket_hdr"] = {"used": False, "why": "one bracket"}
    stats["bracket_mode"] = str(bracket_mode or "tiers").lower()
    np.save(os.path.join(wd, "hdr_rgb.npy"), hdr.astype(np.float32))
    # the two hand-overs to the detail layers (TODO 0-b, 1e), cropped like hdr
    try:
        _cy0, _cx0 = crop_origin
        _sl = (slice(_cy0, _cy0 + hdr.shape[0]), slice(_cx0, _cx0 + hdr.shape[1]))
        # clipped: a tiny positive luminance made inf in float16, and one inf
        # became NaN layers through the Gaussian filters (audit 2026-10-10)
        np.save(os.path.join(wd, "merge_noise.npy"),
                np.clip(np.nan_to_num(_relnoise[_sl], nan=1.0, posinf=10.0), 0, 10).astype(np.float16))
        _nwp = os.path.join(wd, "nowt_mask.npy")
        if _nowt is not None:
            np.save(_nwp, _nowt[_sl])
        elif os.path.exists(_nwp):
            os.remove(_nwp)
    except Exception as _e:
        progress.log(f"[warn] merge noise map not written ({_e})", None)
    del _relnoise
    lum = (0.2126 * hdr[:, :, 0] + 0.7152 * hdr[:, :, 1] + 0.0722 * hdr[:, :, 2]).astype(np.float32)
    np.save(os.path.join(wd, "hdr_lum.npy"), lum)

    # --- short-exposure inner stack ---
    # Which tiers count as "short" is an EXPOSURE question, not a count. Taking
    # secs[:4] spans 4.3 EV on the 14-tier reference bracket but 6.4 EV on a
    # 6-tier one, and since the weight is proportional to exposure time the
    # 4th tier would then carry ~8x the weight of the 1st -- making this layer
    # a blown inner corona instead of the crisp one it exists to be. Capping at
    # 24x the shortest exposure reproduces exactly secs[:4] on the reference
    # set (its 4th tier is 20x; the 5th is 40x).
    inner_secs = [x for x in secs[:4] if x <= 24.0 * secs[0]] or secs[:1]
    if inner_secs != secs[:4]:
        progress.log(f"inner stack: {len(inner_secs)} tier(s) within 24x the "
                     f"shortest (to {_exp_name(inner_secs[-1])})", None)
    accn = None; accw = None
    for s in inner_secs:
        rgb = _cp_apply(_demosaic(stacks_bayer[s], demosaic_method), _cp)
        cmax = _cp_clip(cfa_clip_max(stacks_bayer[s]), _cp)   # see the merge loop
        if _fsat is not None:
            cmax *= _fsat
        rgb *= wb[None, None, :]
        rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
        lt = (0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2])
        del rgb
        ady, adx = abs_shift[s]; ady, adx = 2 * ady, 2 * adx
        # same interpolation as the merge, or the exported tiers are a softer
        # picture than the composite they are supposed to explain
        lt = _place(lt / (s * cal[s]), ady, adx, order=3, mode="nearest", unsq=_uq(s))
        wsat = 0.5 * (1.0 + np.tanh((0.82 * sat_level - cmax) / (0.08 * sat_level)))
        _lvalid = (cmax <= 0.97 * sat_level).astype(np.float32)
        del cmax
        wsat = _place(wsat, ady, adx, order=1, mode="nearest", cval=0, unsq=_uq(s))
        _lvalid = _place(_lvalid, ady, adx, order=1, mode="nearest", cval=0, unsq=_uq(s))
        # same leak as the main merge, milder because this wsat has no hard
        # zero -- its tanh is already ~0.01 at saturation -- but a blown tier
        # still has no business contributing here either
        # the merge's feather mode, as for the main merge (audit 2026-10-10:
        # without it this fell back to the plain blur and ignored _lvalid, so
        # near-clipped long frames outvoted the short ones at the limb)
        w = np.float32(s) * _feather_weight(wsat, _lvalid, 1.2 * _feather, _fm)
        mw = moon_weight(s)
        if mw is not None:
            w *= mw
            del mw
        accn = lt * w if accn is None else accn + lt * w
        accw = w if accw is None else accw + w
        del lt, w, wsat, _lvalid
    short_lum = (accn / np.maximum(accw, 1e-12)).astype(np.float32)
    if crop_origin != (0, 0) or short_lum.shape != lum.shape:
        short_lum = short_lum[crop_origin[0]:crop_origin[0] + lum.shape[0],
                              crop_origin[1]:crop_origin[1] + lum.shape[1]]
    np.save(os.path.join(wd, "short_lum.npy"), short_lum)
    _fsat = None                      # last user of it; ~180 MB on a 45 Mpx frame
    # Where the Moon is in THIS stack, taken from the fitted track rather than
    # from a limb fit on the stack itself.
    #
    # The limb fit locates the 50% crossing between the disc and the near-limb
    # corona. On the two fastest tiers there is no corona to cross against, so
    # it locks onto the chromosphere ring and its centre scatters by +-10 px in
    # the RAW frames, before any alignment. Two of those tiers build this stack,
    # which is how a fit on it landed 74 px from the merged limb -- further than
    # the Moon travels in the entire bracket. The straight-line track is fitted
    # across all fourteen tiers, so the unstable ones cannot drag it.
    try:
        if "_mtrack_line" in dir() and _mtrack_line is not None:
            _tw = [tier_time[x] for x in inner_secs]
            _t = float(np.mean(_tw))
            if _one_moon is not None:
                # every tier, the inner ones included, was merged with the
                # Moon of this one instant
                _t = float(_one_moon["t"])
            _cy = float(np.polyval(_mtrack_line[0], _t))
            _cx = float(np.polyval(_mtrack_line[1], _t))
            _cr = float(np.polyval(_mtrack_line[2], _t))
            if _unsq is not None:
                # the track is in the un-stretched frame: carry the disc over
                _cy, _cx = _unsq_point((_cy, _cx), _unsq)
                _cr = _cr * (1.0 + 0.5 * (_unsq["ratio"] - 1.0))   # mean radius -> round radius
            stats["inner_geom"] = {"cy": _cy - crop_origin[0],
                                   "cx": _cx - crop_origin[1], "R": _cr}
            progress.log(f"inner-stack lunar disc from the track: "
                         f"({_cy:.0f},{_cx:.0f}) R={_cr:.0f}px", None)
    except Exception as e:
        progress.log(f"[warn] inner-stack track geometry unavailable ({e})", None)
    progress.log("[ok] short-exposure inner stack done", 0.90)

    # --- disc center + limb radius: coarse fit on HDR luminance (robust),
    # then band-restricted refinement on the short stack (crisp limb) ---
    _d0 = find_disc(lum)
    if _d0 is not None:
        cy0, cx0, _R0 = _d0
    else:
        cy0, cx0 = find_center(lum)
        _R0 = None
    cyA, cxA, RA = fit_limb(lum, cy0, cx0, R0=_R0)
    # Two seeds, judged on their own merits. The gradient fit is only a seed:
    # never reject the half-level fit for disagreeing with it (that guard threw
    # away the good solution whenever the seed was bad, leaving the disc mask
    # tens of px off).
    Hs = min(lum.shape)
    cands = []
    # Fit on the MERGED luminance. short_lum blends the four shortest tiers, and
    # the Moon moves against the corona between tiers, so its limb sits tens of
    # px away from the merged limb the composite actually displays (measured on
    # this dataset: 71 px in y). Masking must follow the image being masked.
    for img in (lum, short_lum):
        for seed in ((cyA, cxA, RA), (cy0, cx0, _R0 or 0.12 * Hs)):
            try:
                f = fit_limb_rays(img, seed[0], seed[1], seed[2])
            except Exception:
                f = None
            if f is None:
                continue
            cyc, cxc, Rc, rms, nk, nt = f[:6]
            if (0.02 * Hs < Rc < 0.45 * Hs and rms < 0.08 * Rc and nk > 0.5 * nt
                    and 0 < cyc < lum.shape[0] and 0 < cxc < lum.shape[1]):
                cands.append((rms, f))
        if cands:
            break                   # merged-luminance fit succeeded; use it
    if cands:
        cands.sort(key=lambda t: t[0])
        fit = cands[0][1]
        cyf, cxf, R, rms, nk, nt, limb_prof = fit
        progress.log(f"limb half-level fit: centre ({cyf:.1f},{cxf:.1f}) R={R:.1f} px, "
                     f"rms {rms:.2f} px over {nk}/{nt} rays "
                     f"(seed R={RA:.0f})", None)
        # THE ACCEPTANCE TEST ABOVE ALLOWS rms < 0.08 R, WHICH IS VERY LOOSE.
        # One long-focal-length test fit came in at 32.77 px on R=587 -- 5.6%, comfortably
        # accepted, and the circle it describes is nothing like the Moon. The
        # three usable datasets sit at 0.41%, 0.30% and 1.16%, so there is a
        # wide empty band between "a real limb" and what the filter admits.
        # Warn in it rather than silently taking the fit.
        if R > 0 and rms > 0.02 * R:
            progress.log(
                f"[warn] limb fit rms {rms:.1f} px = {100 * rms / R:.1f}% "
                f"of R (real limb < 1%): limb smeared", None)
            stats["limb_fit_rms_bad"] = round(float(rms), 2)
    else:
        progress.log("[warn] half-level limb fit failed on every seed: gradient "
                     "fit used, check the disc mask",
                     None)
        cyf, cxf, R = cyA, cxA, RA
        if not (0.02 * Hs < R < 0.25 * Hs):
            R = 0.10 * Hs
            progress.log(f"[warn] gradient fit radius implausible: R={R:.0f} px used, "
                         "trim the disc mask manually", None)
        rms = 0.01 * R
        fit = None
        limb_prof = np.full(720, R, np.float32)
    # Cross-check the merged fit against what the individual tiers measured.
    #
    # The Moon's apparent radius is the same in every tier to within a few px --
    # it is the same object seconds apart. So the tiers give a consensus that a
    # single bad merged fit cannot outvote. On a run where partial-phase frames
    # had contaminated the merge this came out 857 px against a per-tier
    # consensus of 451, and the disc mask was drawn twice the right size with
    # only a soft warning.
    # A FLAT 15% IS THE WRONG TEST, and a real run showed why.
    #
    # One test set (0.15.1): the tiers agreed on R = 456 px with a
    # SPREAD OF 2 px, and the merged fit came out 470.2 px -- 3.1%, so this said
    # nothing. But against a 2 px spread, 14 px is seven sigma. The merged limb
    # ramp was 25 px where another set from the same source had 10, the alignment residual 7.9 px
    # full-res, and the disagreement rim 134 px wide: the merge was smeared, the
    # 50% crossing sat outside the real limb, and R came back too big.
    #
    # That matters far beyond the mask. R and the limb profile set the radial
    # profile MGN divides out, FNRGF's rings, the deband, and the tangential
    # filter's geometry. Build them on a circle 14 px too large and every one of them
    # prints concentric arcs -- which is exactly the ringing reported in MGN,
    # FNRGF and NAFE at once. One wrong circle, three layers showing it.
    #
    # So the test is now "large compared with how well the tiers agree", with a
    # 1%-of-R floor so a very tight spread cannot make it fire on nothing.
    # Against the three real datasets available:
    #
    #   set                consensus  spread  merged fit  |diff|  fires?
    #   reference set         617 px    7 px    619.1 px   2.1 px   no
    #   set C                 298 px    7 px    300.2 px   2.2 px   no
    #   set B                 456 px    2 px    470.2 px  14.2 px   YES
    #
    _rc = stats.get("R_consensus")
    _rcs = float(stats.get("R_consensus_spread") or 0.0)
    # R_consensus_spread is a p90-p10 RANGE, not a standard deviation, and the
    # test below wants sigma. Treating the range as sigma made the threshold
    # 2.6x too high, which is how one long-focal-length test set slipped through: 15
    # px range, 28 px disagreement -- under two of the real sigma, but the code
    # asked for four of the range and never fired. It was reported as "the moon
    # mask is too large and covers prominences", which is exactly what a limb 28
    # px large does. For a normal distribution p90-p10 = 2.563 sigma.
    _sig = _rcs / 2.563
    if _rc and R > 0 and abs(R - _rc) > max(4.0 * _sig, 0.01 * _rc) \
            and abs(R - _rc) / _rc <= 0.15:
        progress.log(
            f"[warn] merged limb fit R={R:.0f} px runs {abs(R - _rc):.0f} px "
            f"large vs tier consensus R={_rc:.0f} px (spread {_rcs:.0f} px)", None)
        stats["limb_fit_disputed"] = round(float(abs(R - _rc)), 1)
        # ...and now correct it, instead of only complaining.
        #
        # Five real datasets, every one biased the same way: the merged
        # half-level fit comes back LARGER than the tiers' own consensus, by an
        # amount that tracks the merged limb ramp and nothing else.
        #
        #   set                 consensus  spread   merged fit   bias   ramp
        #   reference set          617 px    7 px      619.1     +2.1     8
        #   set C                  298 px    7 px      300.3     +2.3     9
        #   set B                  456 px    2 px      470.4    +14.4    21
        #   set D                  525 px   15 px      553.0    +28.0    28
        #   set D (failed run)     525 px  226 px      587.3    +62.3    69
        #
        # The cause is not in dispute: the 50% crossing between disc and
        # near-limb corona sits OUTSIDE the true limb whenever the edge is soft,
        # and the merged edge is soft because the Moon moves against the corona
        # during the bracket. The per-tier fits use the same half-level method
        # but each on a single unsmeared tier, so they carry only their own much
        # narrower ramp -- which is why their median is the better estimate of
        # where the limb actually is.
        #
        # WHY AN OFFSET AND NOT A RESCALE. Both the lunar relief the profile
        # carries and the soft-edge bias are a fixed number of PIXELS, not a
        # fraction of R. Scaling the profile by _rc/R would shrink the relief
        # along with the radius and quietly flatten a real measurement; adding a
        # constant moves the circle and leaves the per-azimuth shape -- the only
        # thing the merged fit measures better than the tiers -- exactly intact.
        #
        # Applied only when the fit runs LARGE. A merged fit that came out SMALL
        # would be the expected direction for a brighter combined corona (the
        # crossing moves inward as the corona brightens, see the per-tier note
        # above), so there is nothing to correct there.
        if fit is not None and R > _rc:
            _off = float(_rc) - float(R)
            limb_prof = np.asarray(limb_prof, np.float32) + _off
            R = float(_rc)
            rms = float(np.hypot(rms, _sig))
            stats["limb_fit_corrected_px"] = round(_off, 1)
            progress.log(
                f"[ok] limb fit corrected {_off:+.1f} px to tier consensus "
                f"R={R:.0f} px (per-azimuth shape kept)", None)
    if _rc and R > 0 and abs(R - _rc) / _rc > 0.15:
        # This used to say "Using the tiers' value" unconditionally, and then
        # only actually use it past 30% or with no per-azimuth fit -- so between
        # 15% and 30% the log claimed an override that had not happened, on the
        # one line a user reads when the disc mask comes out wrong. Each branch
        # now says what it did.
        _took = fit is None or abs(R - _rc) / _rc > 0.30
        _head = (f"[warn] merged limb fit R={R:.0f} px vs tiers "
                 f"R={_rc:.0f} px "
                 f"({100 * (R / _rc - 1):+.0f}%): ")
        if _took:
            progress.log(_head + "tiers' value used (possibly mixed scenes)", None)
            R = float(_rc)
            limb_prof = np.full(720, R, np.float32)
            rms = 0.02 * R
            fit = None
        else:
            progress.log(_head + "merged fit kept (under 30%), check the disc mask", None)
    progress.log(f"lunar limb: center ({cyf:.1f},{cxf:.1f}) R={R:.1f}px", 0.91)
    # The real limb is not a circle: lunar relief, seeing, and the moon's drift
    # between tiers make it wander a few px about the fitted circle. Masks keyed
    # to the mean radius therefore leave a crescent of real limb visible on
    # whichever side runs large — the dark bow at the trailing edge. Rmask
    # covers the excursion.
    # The mask follows the measured limb per azimuth rather than a circle, so a
    # tight margin suffices: no crescent of unmasked limb where the true edge
    # runs large, and no chromosphere eaten where it runs small.
    # The disc mask has to cover the whole brightness TRANSITION, not just the
    # scatter of the circle fit.
    #
    # This used to be 0.8 * rms capped at 6 px. rms measures how circular the
    # limb is; it says nothing about how wide the edge is. The Moon moves during
    # the bracket, so the merged limb is a ramp -- 25 px on the reference set,
    # 39 px at the 90th percentile -- and a 4.6 px mask leaves ~20 px of half-lit
    # lunar edge inside the "corona" region. MGN and the inner layer then compute
    # their local mean and sigma over a steep gradient that is not corona at all,
    # which prints as a bright band on one side of the mask edge and a dark one
    # on the other. That is the rim.
    #
    # So measure the ramp and cover it. On a well-registered stack the ramp is a
    # couple of px and this stays as tight as before; it only opens up by as much
    # as the data actually demands.
    ramp = 0.0
    try:
        _lw = align.limb_transition_width(np.clip(lum[::2, ::2], 0, None),
                                          cyf / 2, cxf / 2, R / 2)
        if _lw:
            ramp = 2.0 * float(_lw["limb_width_p90"])
    except Exception as _e:
        progress.log(f"[warn] limb ramp not measurable ({_e}): disc mask from "
                     f"circle-fit rms", None)
    if ramp <= 0:
        progress.log("[warn] limb ramp not measurable: disc mask from the "
                     "circle-fit rms", None)
    margin = float(np.clip(max(0.8 * rms, 0.9 * ramp), 1.5, 0.08 * R))
    Rmask = float(R + margin)
    progress.log(f"merged limb ramp {ramp:.0f}px (p90) -> disc mask margin "
                 f"{margin:.1f}px", None)
    stats["W"], stats["H"] = int(lum.shape[1]), int(lum.shape[0])
    stats["geometry"] = {"cy": float(cyf), "cx": float(cxf), "R": float(R),
                         "Rmask": Rmask, "limb_margin": margin,
               "limb_prof": [float(x) for x in limb_prof], "rms": float(rms),
                         "rays_kept": int(fit[4]) if fit else None,
                         "rays": int(fit[5]) if fit else None,
                         # the refraction stretch the merge carries (see
                         # fit_limb_oval); C in this image's coordinates. The
                         # Moon layer and the prominence short frames, which
                         # come from the raw frames, apply the same one.
                         "unsquash": ({"S": _unsq["S"],
                                       "C": [float(_unsq["C"][0] - crop_origin[0]),
                                             float(_unsq["C"][1] - crop_origin[1])],
                                       "ratio": float(_unsq["ratio"]),
                                       "phi_short_deg": float(_unsq["phi_short_deg"])}
                                      if _unsq is not None else None)}
    stats.update(_report.measure_image(lum, cyf, cxf, R))
    # Before the sky fit, because that fit is per channel: run it on raw sensor
    # colour and it absorbs the sensor's own R:G:B imbalance into what it
    # reports as the sky's colour gradient.
    if stats.get("no_camera_wb"):
        try:
            neutralise_corona_colour(wd, cyf, cxf, R, stats, progress)
        except Exception as e:
            progress.log(f"[warn] corona white balance skipped ({e})", None)
    # THE SKY, SUBTRACTED (TODO 22, 0.24): an additive sky plane fitted
    # with the corona's own fall-off. Where it is applied it also takes the
    # sky's gradient (the plane's tilt), so the multiplicative gradient fit
    # below is not run on top of it -- on a sky-free far field it would fit noise.
    _skysub_done = False
    try:
        _ssi = subtract_sky(wd, cyf, cxf, R, stats, progress)
        _skysub_done = bool(_ssi and _ssi.get("applied"))
        if _skysub_done:
            lum = np.load(os.path.join(wd, "hdr_lum.npy"))
    except Exception as e:
        progress.log(f"[warn] sky subtraction skipped ({e})", None)
    # now that the corona's extent is measured, the sky beyond it can be fitted
    if _skysub_done:
        progress.log("sky gradient: covered by the sky-plane subtraction", None)
    else:
        try:
            remove_sky_gradient(wd, cyf, cxf, R, stats.get("corona_extent_R"),
                                stats, progress)
            lum = np.load(os.path.join(wd, "hdr_lum.npy"))
        except Exception as e:
            progress.log(f"[warn] sky gradient removal skipped ({e})", None)
    # AFTER the sky fit, for the same reason that fit runs after the white
    # balance: the renderer applies this to the picture the sky fit produced,
    # so the profile has to describe that picture and not the one before it.

    # --- how well did the tiers actually land on each other? ---
    # An image editor's 'Variance' stack mode, as a number. Aligned tiers disagree
    # only where the signal is genuinely different; misaligned ones disagree in
    # a broad ring around the limb, because that is where the image gradient is
    # steepest and a sub-pixel error shows up as a large brightness difference.
    # Saturated pixels are excluded first -- otherwise this measures clipping in
    # the long tiers rather than registration.
    try:
        al = []
        for s in secs:
            a = np.where(ndimage.binary_dilation(sat_half[s], iterations=2),
                         np.nan, stacks_half[s].astype(np.float32))
            a = a / max(float(cal.get(s, 1.0)), 1e-6) / s
            ady, adx = abs_shift[s]
            mk = np.isfinite(a).astype(np.float32)
            aw = ndimage.shift(np.nan_to_num(a), (ady, adx), order=1,
                               mode="constant", cval=0)
            mw = ndimage.shift(mk, (ady, adx), order=1, mode="constant", cval=0)
            al.append(np.where(mw > 0.9, aw / np.maximum(mw, 1e-6), np.nan))
        # al holds the UNCROPPED half-res tiers, so the centre has to have the
        # autocrop added back; lum on the next line is cropped and does not.
        _, aq = align.stack_variance(al, (cyf + crop_origin[0]) / 2,
                                     (cxf + crop_origin[1]) / 2, R / 2)
        lw = align.limb_transition_width(np.clip(lum[::2, ::2], 0, None),
                                         cyf / 2, cxf / 2, R / 2)
        if lw:
            aq.update(lw)
        # report in full-resolution pixels, which is what the user sees
        for kk in ("rim_width_px", "limb_width_med", "limb_width_p90"):
            if kk in aq:
                aq[kk] = float(aq[kk]) * 2.0
        stats["align_quality"] = aq
        if aq:
            progress.log(
                "alignment quality: limb variance %s, rim %s, "
                "merged limb 20-80%% %.1f px"
                % (("%.3f" % aq["cov_limb"]) if "cov_limb" in aq else "not measurable",
                   # "rim nan px" is what a GOOD result printed: with the tiers
                   # agreeing (cov 0.036 on one test set) there is no
                   # disagreement rim to measure a width from, and the nan was
                   # the honest answer wearing an alarming face. Say it.
                   ("%.0f px" % aq["rim_width_px"]
                    if np.isfinite(aq.get("rim_width_px", float("nan")))
                    else "not measurable" if aq.get("rim_unmeasurable") else "none detectable"),
                   aq.get("limb_width_med", float("nan"))), None)
            # TIERS THAT DISAGREE IN VALUE AT THE LIMB ARE A SECOND, SEPARATE
            # CAUSE OF RINGING -- and this number is the one that finds it.
            #
            # One test set rings, and none of the alignment guards
            # fire on it: network residual 0.66 px, limb spread 3 px, limb-fit
            # rms 0.95 px, track scatter 0/0. Geometrically it is a clean run.
            # What it has is limb variance 0.793 against 0.075, 0.067 and 0.052
            # on the other three real datasets -- ten times any of them.
            #
            # Measured on the cached layers, ring by ring, as the oscillation of
            # each layer's radial median about a 15-ring smooth, in percent of
            # that layer's own trend:
            #
            #   band          MGN            FNRGF          NAFE           inner
            #   1.02-1.15 R   19.4 / 9.9     10.9 / 2.5     13.9 / 2.7     15.1 / 4.6
            #   1.15-1.40 R    4.5 / 3.7      1.7 / 2.0      2.1 / 0.7      3.2 / 1.5
            #   1.40-1.80 R    3.2 / 3.0      0.6 / 1.5      0.9 / 0.6      1.9 / 1.3
            #                 (that set / reference set)
            #
            # The ringing lives in a band 1.02-1.15 R wide and is 2 to 5.3x the reference's,
            # while the merged luminance it is built from oscillates only 1.4%
            # there. So the filters are amplifying a real tier disagreement by
            # about ten, not inventing it.
            #
            # NAFE is the tell: it is 5.3x worse and it is the one layer that
            # does not use the limb fit or the disc mask at all. So this is not
            # geometry.
            #
            # WITHDRAWN, 0.22.17: the conclusion drawn from that -- veiling
            # glare, "a slow zoom flares far more than a long prime"
            # -- rested on cov_limb 0.793 for that set. Rebuilding the same
            # statistic from that run's own exported tiers gives 0.021. Its
            # tiers agree in the near-limb rim to 0.3-2.1% when compared ring by
            # ring, which is BETTER than another test set's 1.1-2.8%. See
            # stack_variance: with only two unclipped tiers between 1.00 and
            # 1.10 R, the n>=3 rule was measuring the dim tail of a third,
            # partly clipped one. The ringing in that band is real and still
            # unexplained; the glare story was an artifact of the diagnostic and
            # is no longer offered as the cause.
            _cv = aq.get("cov_limb")
            if _cv is not None and np.isfinite(_cv) and _cv > 0.30:
                progress.log(
                    "[warn] tiers disagree by %.2f (CoV) at the limb (typical "
                    "0.05-0.08), rim %.0f px: expect concentric rings"
                    % (_cv, aq.get("rim_width_px", float("nan"))), None)
                stats["limb_variance_bad"] = round(float(_cv), 3)
            _nt = aq.get("cov_limb_unmeasurable")
            if _nt is not None:
                progress.log(
                    "[warn] tier agreement at the limb not measurable: %.0f "
                    "unclipped tiers at 1.00-1.10 R, 3 needed" % _nt, None)
        del al
    except Exception as e:
        progress.log(f"[warn] alignment quality not measured ({e})", None)

    progress.log(f"disc mask radius {Rmask:.1f}px (limb {R:.1f} + {Rmask - R:.1f})", None)
    json.dump({"cy": float(cyf), "cx": float(cxf), "R": float(R),
               "inner_geom": stats.get("inner_geom"),
               "Rmask": Rmask, "limb_margin": margin,
               "limb_prof": [float(x) for x in limb_prof],
               "secs": [float(s) for s in secs],
               "cal": {str(k): v for k, v in cal.items()},
               "abs_shift": {str(k): v for k, v in abs_shift.items()},
               # where the layer grid sits inside the SENSOR frame. The master
               # flat is the one cached product that is neither aligned nor
               # trimmed, so the preview needs this to line it up.
               "crop_origin": [int(crop_origin[0]), int(crop_origin[1])],
               # the refraction stretch the merge carries (fit_limb_oval);
               # the Moon layer applies the same one to the raw frames
               "unsquash": stats["geometry"].get("unsquash")},
              open(os.path.join(wd, "geometry.json"), "w"), indent=1)
    del short_lum

    # --- earthshine stack: mid-long tiers (~0.25-1.0s) carry the best
    # glare-to-earthshine ratio; the longest tiers are deeper into scatter.
    # Off by default: it needs long tiers with real headroom over the scattered
    # glare, which most totality brackets simply do not have. ---
    earth_tiers = [s for s in secs if 0.25 <= s <= 1.0] if earthshine else []
    if earthshine and not earth_tiers:
        earth_tiers = [secs[-1]]
    accn = None; wtot = 0.0
    for s in earth_tiers:
        rgb = _cp_apply(_demosaic(stacks_bayer[s], demosaic_method), _cp)
        rgb *= wb[None, None, :]
        rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
        lt = (0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2])
        del rgb
        ady, adx = abs_shift[s]; ady, adx = 2 * ady, 2 * adx
        lt = _place(lt / (s * cal[s]), ady, adx, order=1, mode="nearest", unsq=_uq(s))
        accn = lt * s if accn is None else accn + lt * s
        wtot += s
        del lt
    lp = os.path.join(wd, "long_lum.npy")
    if accn is not None:
        # every other layer is in the cropped frame; this one was not, so the
        # earthshine model (built on the cropped grid) could not even broadcast
        # against it -- an outright crash at 99% on any run that trimmed.
        _ll = (accn / wtot).astype(np.float32)
        _ll = _ll[crop_origin[0]:crop_origin[0] + lum.shape[0],
                  crop_origin[1]:crop_origin[1] + lum.shape[1]]
        np.save(lp, _ll)
        del _ll
        progress.log("[ok] long-exposure earthshine stack done", 0.925)
    else:
        if os.path.exists(lp):
            os.remove(lp)
        # the earthshine is the Moon layer's (moonlayer.py, built after the
        # stack, "Moon layer: maria agreement ..."); this old stack is off for
        # good. Its log line read "earthshine disabled" and was taken for the
        # reason a picture showed no earthshine (2026-11-13).
        progress.log("old long-exposure stack not built (the Moon layer carries the earthshine)", 0.925)

    # --- COLOR stack for Halpha prominence detection ---
    # ONE tier only: the moon drifts against the corona between tiers, so
    # averaging smears the limb and dilutes the prominence colour. Prefer the
    # tier nearest 1/100 s among those <= 1/100 s (chromosphere unsaturated).
    fast = [s for s in secs if s <= 0.0101]
    prom_tier = max(fast) if fast else min(secs)
    s = prom_tier
    rgb = _cp_apply(_demosaic(stacks_bayer[s], demosaic_method), _cp)
    rgb *= wb[None, None, :]
    rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(H2, W2, 3)
    rgb /= np.float32(s * cal[s])
    ady, adx = abs_shift[s]; ady, adx = 2 * ady, 2 * adx
    for c in range(3):
        rgb[:, :, c] = _place(rgb[:, :, c], ady, adx, order=1, mode="nearest", unsq=_uq(s))
    # crop FIRST, then bin: the gate is upsampled x2 and laid over the cropped
    # composite, so an uncropped prominence stack paints every prominence
    # crop_origin px off the limb. crop_origin is even, so the half-res grid
    # stays in phase, and the limb seed below is in cropped coordinates too.
    rgb = rgb[crop_origin[0]:crop_origin[0] + lum.shape[0],
              crop_origin[1]:crop_origin[1] + lum.shape[1]]
    _ph, _pw = rgb.shape[0] // 2, rgb.shape[1] // 2
    prgb = rgb[:_ph * 2, :_pw * 2].reshape(_ph, 2, _pw, 2, 3).mean(axis=(1, 3))
    del rgb
    # float32: these are photometric rates that routinely exceed the float16
    # maximum (65504) -> silent inf, NaN redness, dead prominence gate.
    np.save(os.path.join(wd, "prom_rgb.npy"), prgb.astype(np.float32))
    plum = (0.2126 * prgb[:, :, 0] + 0.7152 * prgb[:, :, 1]
            + 0.0722 * prgb[:, :, 2]).astype(np.float32)
    del prgb
    # The prominence stack is ONE tier, so its Moon sits where that tier's Moon
    # sits — not where the merged limb is. Fit it separately or the gate's
    # radial window is offset by the lunar motion between tiers.
    pf = fit_limb_rays(plum, cyf / 2, cxf / 2, R / 2, decim=1)
    if pf is not None and 0.8 * R / 2 < pf[2] < 1.2 * R / 2:
        pgeo = {"cy": float(pf[0]), "cx": float(pf[1]), "R": float(pf[2]),
                "prof": [float(x) for x in pf[6]]}
        progress.log(f"prominence-tier limb: centre ({pf[0] * 2:.0f},{pf[1] * 2:.0f}) "
                     f"R={pf[2] * 2:.0f} px, {np.hypot(pf[0] * 2 - cyf, pf[1] * 2 - cxf):.0f} px "
                     f"from the merged limb", None)
    else:
        pgeo = None
    del plum
    progress.log(f"prominence colour stack from {prom_tier:g}s tier", 0.93)

    # --- sharp prominence stack for the prominence-layer export (promlayer.py) ---
    # All fast tiers (<= 1/50 s), each aligned onto the merge by its own red
    # excess (sector shifts -> similarity fit) and Richardson-Lucy deconvolved.
    # Only a crop around the disc is kept (~50 MB); a failure here costs the
    # export its sharp edges, never the run.
    try:
        from . import promlayer as _pl
        _pl_tiers = [x for x in secs if x <= 0.0201] or [min(secs)]

        def _pl_tier_box(s, box):
            by0, by1, bx0, bx1 = box
            oy, ox = crop_origin
            ady, adx = abs_shift[s]; ady, adx = 2 * ady, 2 * adx
            pad = int(np.ceil(max(abs(ady), abs(adx)))) + 8
            if _unsq is not None:
                # the stretch moves the box's content by up to (ratio - 1) x
                # its distance from C
                _dmax = float(max(np.hypot(y - _unsq["C"][0], x - _unsq["C"][1])
                                  for y in (by0 + oy, by1 + oy) for x in (bx0 + ox, bx1 + ox)))
                pad += int(np.ceil((_unsq["ratio"] - 1.0) * _dmax)) + 2
            if _tier_rot.get(s):
                _dmr = float(max(np.hypot(y - _rot_C[0], x - _rot_C[1])
                                 for y in (by0 + oy, by1 + oy) for x in (bx0 + ox, bx1 + ox)))
                pad += int(np.ceil(_rot_edge(s, _dmr))) + 2
            Y0, Y1, X0, X1 = by0 + oy - pad, by1 + oy + pad, bx0 + ox - pad, bx1 + ox + pad
            Y0c, Y1c, X0c, X1c = max(Y0, 0), min(Y1, H2), max(X0, 0), min(X1, W2)
            rgb = _cp_apply(_demosaic(stacks_bayer[s], demosaic_method), _cp)
            sub = np.zeros((Y1 - Y0, X1 - X0, 3), np.float32)
            sub[Y0c - Y0:Y1c - Y0, X0c - X0:X1c - X0] = rgb[Y0c:Y1c, X0c:X1c]
            del rgb
            cm = _cp_clip(cfa_clip_max(stacks_bayer[s]), _cp)
            csub = np.full((Y1 - Y0, X1 - X0), np.float32(sat_level), np.float32)
            csub[Y0c - Y0:Y1c - Y0, X0c - X0:X1c - X0] = cm[Y0c:Y1c, X0c:X1c]
            del cm
            sub *= wb[None, None, :]
            sub = (sub.reshape(-1, 3) @ cam2rgb.T).reshape(sub.shape).astype(np.float32)
            sub /= np.float32(s * cal[s])
            for c in range(3):
                sub[:, :, c] = _place(sub[:, :, c], ady, adx, order=3, mode="nearest",
                                      unsq=_uq(s), origin=(Y0, X0))
            valid = _place((csub <= 0.9 * sat_level).astype(np.float32), ady, adx,
                           order=1, mode="constant", cval=0, unsq=_uq(s), origin=(Y0, X0))
            return sub[pad:-pad, pad:-pad], valid[pad:-pad, pad:-pad]

        if _pl.layer_mode():
            # THE 0.24 PROMINENCE LAYER: the fast tiers AND any frames in a
            # short-exposure subfolder (find_short_dir), each registered on the
            # Sun -- see promlayer.build_short_stack. The short frames are used
            # for this and for nothing else: they carry no corona worth merging.
            _items = []
            for _s in _pl_tiers:
                def _tget(box, _s=_s):
                    _rgb, _valid = _pl_tier_box(_s, box)
                    return _rgb, _valid < 0.5
                _items.append({"name": f"tier {_s:g}s", "sec": float(_s), "get": _tget})
            _slab, _sp = short_frames(folder)
            if _sp:
                progress.log(f"prominence layer: {len(_sp)} frame(s) from "
                             f"'{_slab}' added to the fast tiers", None)
                stats["short_frames"] = {"dir": _slab, "n": len(_sp)}
            for _p in _sp:
                try:
                    _sec = float(read_exif(_p)[0])
                except Exception:
                    continue

                def _fget(box, _p=_p, _sec=_sec):
                    by0, by1, bx0, bx1 = box
                    oy, ox = crop_origin
                    rf = open_frame(_p)
                    # a margin for the stretch (the frames are registered by
                    # correlation afterwards, so only the stretch is applied here)
                    _pad = 0
                    if _unsq is not None:
                        _pad = 2 * (int(np.ceil((_unsq["ratio"] - 1.0) * 1.5 * R)) // 2 + 2)
                    Y0 = (by0 + oy - _pad) - (by0 + oy - _pad) % 2
                    X0 = (bx0 + ox - _pad) - (bx0 + ox - _pad) % 2
                    Y1, X1 = Y0 + (by1 - by0) + 2 + 2 * _pad, X0 + (bx1 - bx0) + 2 + 2 * _pad
                    Hb, Wb = rf.bayer.shape
                    cfa = np.zeros((Y1 - Y0, X1 - X0), np.float32)
                    clipm = np.ones((Y1 - Y0, X1 - X0), bool)
                    yA, yB, xA, xB = max(Y0, 0), min(Y1, Hb), max(X0, 0), min(X1, Wb)
                    if yB > yA and xB > xA:
                        cfa[yA - Y0:yB - Y0, xA - X0:xB - X0] = rf.bayer[yA:yB, xA:xB]
                        cm = cfa_clip_max(cfa)
                        clipm = cm >= 0.9 * float(rf.sat_level)
                        clipm[:yA - Y0, :] = True; clipm[yB - Y0:, :] = True
                        clipm[:, :xA - X0] = True; clipm[:, xB - X0:] = True
                    del rf
                    rgb = _cp_apply(_demosaic(cfa, demosaic_method), _cp)
                    rgb *= wb[None, None, :]
                    rgb = (rgb.reshape(-1, 3) @ cam2rgb.T).reshape(rgb.shape).astype(np.float32)
                    rgb /= np.float32(_sec)
                    if _unsq is not None:
                        for c in range(3):
                            rgb[:, :, c] = _place(rgb[:, :, c], 0.0, 0.0, order=3, mode="nearest",
                                                  unsq=_unsq, origin=(Y0, X0))
                        clipm = _place(clipm.astype(np.float32), 0.0, 0.0, order=1,
                                       mode="constant", cval=1.0, unsq=_unsq,
                                       origin=(Y0, X0)) > 0.01
                    dy0, dx0 = (by0 + oy) - Y0, (bx0 + ox) - X0
                    hh, ww = by1 - by0, bx1 - bx0
                    return rgb[dy0:dy0 + hh, dx0:dx0 + ww], clipm[dy0:dy0 + hh, dx0:dx0 + ww]
                _items.append({"name": os.path.basename(_p), "sec": _sec, "get": _fget})
            if not _pl.build_short_stack(wd, _items, cyf, cxf, R, lum.shape[0], lum.shape[1],
                                         progress):
                _pl.build_stack(wd, _pl_tiers, _pl_tier_box, cyf, cxf, R,
                                lum.shape[0], lum.shape[1], progress)
        else:
            _pl.build_stack(wd, _pl_tiers, _pl_tier_box, cyf, cxf, R,
                            lum.shape[0], lum.shape[1], progress)
    except Exception as _e:
        progress.log(f"[warn] prominence layer stack not built ({_e})", None)
    stacks_bayer = stacks_half = None    # freed; the names stay for the closures above

    # --- detail layers ---
    # prom_geom must be on disk BEFORE build_layers reads geometry.json. It was
    # written after, so a FIRST run always fell back to the merged limb for the
    # prominence gate and only a rebuild of the same folder used the prominence
    # tier's own limb: the same folder produced two different gates depending
    # on whether the cache was warm.
    if pgeo is not None:
        gj = json.load(open(os.path.join(wd, "geometry.json")))
        gj["prom_geom"] = pgeo
        json.dump(gj, open(os.path.join(wd, "geometry.json"), "w"), indent=1)
    from . import detail
    lstats = detail.build_layers(wd, progress, denoise=denoise,
                                 earthshine=earthshine,
                                 fnrgf_preset=fnrgf_preset,
                                 partialconv=partialconv)
    if isinstance(lstats, dict):
        stats.update(lstats)
    if _halfstack and os.path.exists(os.path.join(wd, "noise_lum.npy")):
        try:
            from . import noisemap as _nm
            stats["noise_map"] = _nm.summarize(wd, progress)
        except Exception as _e:
            progress.log(f"[warn] noise map summary failed ({_e})", None)
    else:
        for _f in ("noise_lum.npy", "noise_rgb.npy", "noise_tiers.json", "noise_map.json"):
            try:
                os.remove(os.path.join(wd, _f))     # an old map does not belong to this run
            except OSError:
                pass
    json.dump({"export_tiers": bool(export_tiers),
               "noise_map": bool(_halfstack),
               "tier_linear": bool(tier_linear),
               "inputs": input_fingerprint(folder),
               "short_inputs": short_fingerprint(folder),
               # the flats are inputs too: adding, replacing or removing one
               # has to invalidate the cache exactly as a light frame does
               "flat_dir": _flat_dir,
               "flat_inputs": _flat.fingerprint(_flat_dir),
               # whether it was actually APPLIED, not just requested: a run
               # that found the flats unusable leaves the cached master on
               # disk, and a contact frame loaded afterwards must not be
               # corrected with a flat the composite never saw
               "flat_applied": flat_master is not None,
               # bias and darks are inputs on exactly the same footing: they
               # change the stacked data, so adding, replacing or removing one
               # has to re-stack. `applied` and not merely `requested`, for the
               # reason given for the flat above.
               "bias_dir": _bias_dir, "dark_dir": _dark_dir,
               "bias_inputs": _dark.fingerprint(_bias_dir),
               "dark_inputs": _dark.fingerprint(_dark_dir),
               "bias_applied": bias_master is not None,
               "dark_applied": dark_rate is not None,
               "denoise": denoise, "earthshine": bool(earthshine),
               "despeckle": bool(despeckle), "frames": frames,
               # HDR per bracket replaces the merge; a key missing from an
               # older cache means stacking per exposure, the only order then
               "bracket_mode": str(bracket_mode or "tiers").lower(),
               # The photometric mode changes the merged data itself, so it
               # belongs in the cache key exactly as the merge weight does.
               # Without it, dropping linear_fit_photometry.txt into the folder and
               # pressing Start returns the previous merge and the setting
               # appears to do nothing -- the same trap the feather setting
               # fell into before 0.22.x.
               # the mode that was ASKED FOR, not the one that succeeded
               # (0.22.76). This recorded photometry_mode, which is set only
               # when _linfit_chain returns a usable fit; the server compares it
               # against "is the marker file there". So after a fallback -- the
               # chain logs "using the scalar chain" and carries on -- opts said
               # "scalar" while the server expected the fit, the keys never
               # matched again, and every Start re-stacked the whole folder with
               # nothing saying why. What was APPLIED is recorded separately.
               "photometry": ("linfit" if _photometry_requested(folder, photometry)
                            else "scalar"),
               "photometry_applied": stats.get("photometry_mode", "scalar"),
               # Both of these change the MERGED data, so both belong in the
               # cache key for exactly the reason the merge weight does: switch
               # one and reuse the previous merge and the setting appears to do
               # nothing. The feather is checked by the server against a key it
               # never wrote -- see the note there.
               "wb_source": str(wb_source),
               "demosaic": str(demosaic_method),
               "feather": str(feather),
               # 0.23.2's four selectors. Three of them change the MERGED data
               # -- the correlation flavour and the pre-filter change where every
               # tier lands, the tier combine changes what each tier IS -- so
               # they belong in the cache key for the same reason the merge
               # weight does. `fnrgf_preset` only changes a detail layer, and it
               # is here anyway: the layer is cached beside the merge and reusing
               # it after a preset change is the same silent staleness.
               "align_corr": str(align_corr),
               "align_filter": str(align_filter),
               "stack_combine": str(stack_combine),
               "fnrgf_preset": str(fnrgf_preset),
               # THESE THREE WERE NEVER WRITTEN, and the server compares all
               # three: intra_lock against a default of "moon" (so the 0.23.8
               # default "corona" never matched), photo_solve against "chain"
               # (so "network" never matched), tier_mode against "exposure".
               # Every Start on a folder stacked with Corona Align or the
               # network solve re-stacked the whole folder, silently --
               # 31 minutes each on the reference test set instead of a layer rebuild.
               # Found 21 Sep 2026 from the cached opts.json, which lacks them.
               "intra_lock": str(intra_lock),
               "photo_solve": str(photo_solve),
               "tier_mode": str(tier_mode),
               # where every tier lands: aligned here, or kept as the writer
               # registered it
               "align_mode": str(align_mode or "auto"),
               # what was decided: the server compares on this
               "prealigned": bool(_keep_reg),
               # changes the merged data, like everything above
               "colour_planes": str(colour_planes),
               # 0.25.1: sub-pixel intra-tier stacking changes every tier
               "intra_subpixel": bool(INTRA_SUBPIXEL),
               "switches": env_switches(),
               "stack_build": STACK_BUILD,
               "build": __version__},
              open(os.path.join(wd, "opts.json.tmp"), "w"))
    os.replace(os.path.join(wd, "opts.json.tmp"), os.path.join(wd, "opts.json"))
    import datetime
    stats["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
    # A step's cost is the gap to the NEXT log line, so the last step of the run
    # has never had one and has never been timed. On the first full report from
    # a real run the whole tangential-filter layer was simply absent from the list, and
    # the "steps under 1s" remainder quietly absorbed it. Close the interval
    # before measuring it.
    progress.log("assembling the run report...", None)
    _tm = _timing_summary(progress)
    if _tm:
        stats["timing"] = _tm
        progress.log("run time " + _fmt_dur(_tm["total_s"]), None)
    try:
        txt = _report.write(wd, stats)
        progress.log("[ok] report written: " + os.path.join(wd, "report.txt"), None)
    except Exception as _e:
        # a report that cannot be written must not turn a finished stack into
        # a failed run (audit 2026-10-10): the products are all on disk
        txt = ""
        progress.log(f"[warn] report not written ({_e}); the stack itself is complete", None)
        try:
            json.dump(stats, open(os.path.join(wd, "report.json"), "w"), indent=1, default=str)
        except Exception:
            pass
    # A few headline numbers from stats; the full report is in the file.
    try:
        _st = (stats.get("tiers") or []) if txt else []
        if _st:
            _sx = [float(t["sec"]) for t in _st]
            progress.log(f"{len(_st)} tiers, {sum(int(t['n']) for t in _st)}/"
                         f"{sum(int(t['n_avail']) for t in _st)} frames, "
                         f"{_exp_name(min(_sx))} to {_exp_name(max(_sx))} "
                         f"({np.log2(max(_sx) / min(_sx)):.1f} EV)", None)
        _g = stats.get("geometry") or {}
        if _g:
            progress.log(f"limb: centre ({_g['cy']:.1f},{_g['cx']:.1f}) "
                         f"R={_g['R']:.1f} px, rms {_g['rms']:.2f} px", None)
        if stats.get("align_residual") is not None:
            progress.log(f"alignment residual {stats['align_residual']:.2f} px "
                         f"(half-res)", None)
        _fl = stats.get("flat") or {}
        if _fl.get("applied"):
            _ft = "applied"
        elif _fl.get("dir"):
            _ft = "not applied (" + str(_fl.get("error", "no flat built")) + ")"
        else:
            _ft = "none"
        progress.log("flat: " + _ft, None)
        if stats.get("W"):
            progress.log(f"image {stats['W']}x{stats['H']} px", None)
    except Exception:
        pass
    # Written every run, before the "complete" line, so a tester reporting a
    # problem already has the one file that makes it diagnosable. See
    # diagnostics.py for what is and is not in it -- the short version is
    # profiles and 512px thumbnails of the detail layers, no raw data.
    try:
        from . import diagnostics as _diag
        _diag.write_bundle(wd, folder, stats, progress)
    except Exception:
        pass
    progress.log("[ok] pipeline complete", 1.0)
    progress.done = True


def fit_limb_rays(lum, cy0, cx0, R0, n_ang=720, iters=5, decim=2):
    """Limb fit from the 50% crossing between the occulted disc level and the
    near-limb corona level along each ray, fitted robustly as
    r(theta) = R + dx*cos(theta) + dy*sin(theta).

    Returns (cy, cx, R, rms, kept, total, profile) with the per-azimuth radius
    profile measured ABOUT THE RETURNED CENTRE — the fit runs one extra pass
    after convergence for exactly that reason. Building the profile from the
    pre-update pass instead leaves it carrying the last centre correction as a
    spurious sinusoid, which then drives every mask that uses it.

    The gradient estimator this replaced took the maximum of the RAW radial
    gradient, which peaks inside the bright inner corona rather than at the limb
    and does so further out where the corona is brighter — biasing R outward and
    dragging the centre toward the bright side. A per-ray half-level crossing is
    normalized by that ray's own contrast, so azimuthal brightness cannot move
    it."""
    sm = _pgauss(lum[::decim, ::decim], 2)
    H, W = sm.shape
    cy, cx, R = cy0 / decim, cx0 / decim, R0 / decim
    ang = np.linspace(0, 2 * np.pi, n_ang, endpoint=False)
    sa, ca = np.sin(ang), np.cos(ang)

    def measure(cy, cx, R, wide):
        lo_f, hi_f = (0.35, 1.9) if wide else (0.6, 1.4)
        rr = np.arange(lo_f * R, hi_f * R, 0.25, dtype=np.float32)
        if len(rr) < 20:
            return None
        ys = cy + rr[None, :] * sa[:, None]
        xs = cx + rr[None, :] * ca[:, None]
        inside = ((ys >= 0) & (ys <= H - 1) & (xs >= 0) & (xs <= W - 1)).all(axis=1)
        P = ndimage.map_coordinates(sm, [np.clip(ys, 0, H - 1).ravel(),
                                         np.clip(xs, 0, W - 1).ravel()],
                                    order=1).reshape(n_ang, -1)
        n_in = max(int(0.08 * len(rr)), 8)
        step = float(rr[1] - rr[0])
        A_, r_, i_ = [], [], []
        for i in range(n_ang):
            if not inside[i]:
                continue
            v = P[i]
            lo = float(np.median(v[:n_in])); hi = float(np.percentile(v, 95))
            if hi <= lo * 1.3:
                continue
            half = 0.5 * (lo + hi)
            j = int(np.argmax(v > half))
            if j <= 0:
                continue
            v0, v1 = float(v[j - 1]), float(v[j])
            f = 0.0 if v1 == v0 else (half - v0) / (v1 - v0)
            A_.append(ang[i]); r_.append(float(rr[j - 1]) + f * step); i_.append(i)
        if len(r_) < n_ang // 6:
            return None
        return np.array(A_), np.array(r_), np.array(i_)

    def solve(a, rad):
        M = np.stack([np.ones_like(a), np.cos(a), np.sin(a)], 1)
        keep = np.ones(len(rad), bool)
        c = res = None
        for _ in range(3):
            c, *_ = np.linalg.lstsq(M[keep], rad[keep], rcond=None)
            res = rad - M @ c
            sg = 1.4826 * np.median(np.abs(res[keep]))
            keep = np.abs(res) < 2.5 * max(sg, 1e-3)
        return c, res, keep

    for it in range(iters):
        m = measure(cy, cx, R, wide=(it == 0))
        if m is None:
            return None
        c, res, keep = solve(m[0], m[1])
        cx += c[1]; cy += c[2]; R = c[0]

    # final pass AT the converged centre: this is the frame the profile lives in
    m = measure(cy, cx, R, wide=False)
    if m is None:
        return None
    a, rad, idx = m
    c, res, keep = solve(a, rad)
    R = c[0] + 0.0                      # radius from this same pass
    prof = np.full(n_ang, R, np.float32)
    model = c[0] + c[1] * np.cos(ang) + c[2] * np.sin(ang)
    prof[:] = model
    for jj, rv, kp in zip(idx, rad, keep):
        if kp:
            prof[int(jj)] = rv
    prof = ndimage.gaussian_filter1d(np.concatenate([prof] * 3), 3.0,
                                     mode="nearest")[n_ang:2 * n_ang]
    # residual centre offset should now be ~0; fold whatever is left into
    # the returned centre and leave the profile alone
    cy += c[2]; cx += c[1]
    rms = float(np.std(res[keep])) * decim
    return (cy * decim, cx * decim, R * decim, rms, int(keep.sum()), len(rad),
            (prof * decim).astype(np.float32))


def fit_limb(lum, cy0, cx0, n_ang=720, R0=None):
    """Gradient-maximum limb fit. Only ever a SEED for fit_limb_rays.

    The search band used to be a fixed fraction of the frame -- R had to land
    between a tenth and a third of the short side. That is a statement about
    focal length, not about eclipses: on a 24 MP APS-C body it means the limb is
    only inside the band beyond about 320 mm, and on 24 MP full-frame beyond
    about 510 mm. A test set shot at a shorter focal length puts the disc at
    7.5% of the short side, below the floor, so the limb was never even
    looked at -- the fit returned R = 1005 px for a 301 px disc and every
    per-tier limb measurement failed with it,
    taking prominence anchoring and per-tier lunar masking down as well.

    The band now comes from the measured disc instead, so nothing here depends
    on how big the Moon happens to be in the frame.
    """
    sm = _pgauss(lum[::2, ::2], 2)
    cy, cx = cy0 / 2, cx0 / 2
    if R0 is None:
        d = find_disc(lum)
        if d is not None:
            cy, cx, R0 = d[0] / 2, d[1] / 2, d[2]
    rmax_est = (R0 / 2.0) if R0 else min(sm.shape) / 3
    rmin, rmax = rmax_est * 0.55, rmax_est * 1.8
    for _ in range(4):
        ang = np.linspace(0, 2 * np.pi, n_ang, endpoint=False)
        rr = np.arange(rmin, rmax, 0.5)
        ys = cy + rr[None, :] * np.sin(ang)[:, None]
        xs = cx + rr[None, :] * np.cos(ang)[:, None]
        ys = np.clip(ys, 0, sm.shape[0] - 1); xs = np.clip(xs, 0, sm.shape[1] - 1)
        prof = ndimage.map_coordinates(sm, [ys, xs], order=1)
        grad = np.gradient(prof, axis=1)
        ridx = np.argmax(grad, axis=1)
        redge = rr[ridx]
        strength = grad[np.arange(n_ang), ridx]
        m = strength > np.percentile(strength, 50)
        ye = cy + redge[m] * np.sin(ang[m]); xe = cx + redge[m] * np.cos(ang[m])
        A = np.c_[2 * xe, 2 * ye, np.ones(m.sum())]
        sol, *_ = np.linalg.lstsq(A, xe ** 2 + ye ** 2, rcond=None)
        cx, cy = sol[0], sol[1]
        # A degenerate fit (the true limb outside the [1/6, 1/3] search band, so
        # argmax picks noise inside the disc) makes the radicand negative, R NaN
        # and the NEXT iteration's np.arange(nan, nan, 0.5) raise -- killing the
        # run at 91% instead of reaching the plausibility check downstream, which
        # is written to handle exactly this. Bail with the seed instead.
        _rad = sol[2] + cx ** 2 + cy ** 2
        if not np.isfinite(_rad) or _rad <= 0:
            # rmax_est is half-res, like everything else in this loop; the
            # normal return scales back up the same way. The centre returned is
            # the measured disc's when there is one -- bailing out of the
            # refinement is no reason to throw away a good centre.
            return cy * 2, cx * 2, float(rmax_est * 2)
        R = np.sqrt(_rad)
        if not (0.02 * min(sm.shape) < R < 0.45 * min(sm.shape)):
            # rmax_est is half-res, like everything else in this loop; the
            # normal return scales back up the same way. The centre returned is
            # the measured disc's when there is one -- bailing out of the
            # refinement is no reason to throw away a good centre.
            return cy * 2, cx * 2, float(rmax_est * 2)
        rmin, rmax = R * 0.85, R * 1.15
    return cy * 2, cx * 2, R * 2


def prepare_contact(folder, raw_path, progress):
    """Decode a diamond-ring / Baily's-beads frame, align its lunar disc to the
    composite, tonemap, and cache as a screen-blendable layer."""
    from .raw import open_frame, demosaic as _demosaic, pick_wb
    wd = workdir(folder)
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    progress.log(f"decoding {os.path.basename(raw_path)}...", 0.1)
    rf = open_frame(raw_path)
    # how much of the frame the SENSOR clipped -- the ring's core cannot be
    # recovered there, whatever the encoding below does (2026-11-19)
    try:
        _nsat = int(np.count_nonzero(rf.bayer >= float(rf.sat_level)))
    except Exception:
        _nsat = -1
    # the contact frame goes through the same optics, so it gets the same flat
    # -- but only if the run that built the composite actually applied one
    _mf = os.path.join(wd, "masterflat.npy")
    _op = os.path.join(wd, "opts.json")
    _used_flat = False
    # The contact frame is screen-blended onto the composite, so it has to be
    # decoded the SAME way the composite was -- same white balance, same
    # demosaic -- or the ring arrives in a different colour from the corona it
    # sits on. Read from the run's own opts, not from today's defaults.
    _o = {}
    try:
        _o = json.load(open(_op))
        _used_flat = bool(_o.get("flat_applied", False))
    except Exception:
        pass
    if _used_flat and os.path.exists(_mf):
        try:
            _m = np.load(_mf)
            if _m.shape == rf.bayer.shape:
                rf.bayer /= _m
                progress.log("[ok] contact frame: flat correction applied", None)
            del _m
        except Exception as e:
            progress.log(f"[warn] contact frame: flat not applied ({e})", None)
    rgb = _demosaic(rf.bayer, _o.get("demosaic", "mhc"))
    _cwb, _ = pick_wb(rf, _o.get("wb_source", "camera"))
    rgb *= _cwb[None, None, :]
    rgb = (rgb.reshape(-1, 3) @ rf.cam2rgb.T).reshape(rgb.shape)
    H, W = rgb.shape[:2]
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]
    progress.log("fitting lunar limb on contact frame...", 0.5)
    cy, cx, R = fit_limb(np.clip(lum, 0, None), geo["cy"], geo["cx"])
    fit = fit_limb_rays(np.clip(lum, 0, None), cy, cx, R)
    if fit is not None and 0.5 * R < fit[2] < 1.5 * R:
        cy, cx, R = fit[0], fit[1], fit[2]
        progress.log(f"contact-frame limb (half-level): R={R:.0f}px, rms {fit[3]:.1f}px", None)
    dy, dx = geo["cy"] - cy, geo["cx"] - cx
    # THE LIMB FIT CANNOT BE TRUSTED ON A CONTACT FRAME, SO IT IS CHECKED.
    #
    # A totality frame is a dark disc inside a corona, which is what fit_limb
    # was written for. A 2nd/3rd-contact frame is not that. 99.4% of one
    # test contact frame is below the noise -- the sky is dark, the corona is short-
    # exposed to nothing, and the only structure in the frame is the blazing
    # crescent. A limb finder given that fits the CRESCENT'S arc, because it is
    # the only edge there is.
    #
    # Measured on that frame. The crescent sits 588 px from the composite's
    # lunar centre, and the limb is at R=619 -- so as shot, with no
    # registration at all, it is already within ~30 px of correct, which is
    # what you expect from a tracked sequence. The fit put the lunar centre at
    # (2915, 4248), essentially on top of the crescent, and the resulting shift
    # moved the layer 399 px UP AND LEFT: the crescent ended up 190 px from the
    # centre, well inside the disc where no crescent can be.
    #
    # So: attempt the fit, then check what it is asking for. A tracked sequence
    # needs a small correction or none. A fit demanding a large move has found
    # the wrong thing, and doing nothing is much closer to right than obeying
    # it. This replaces the 0.20.2 reasoning, which blamed a scale mismatch on
    # a different focal length -- the EXIF gives the same focal length for both, and the ratio
    # that story rested on came from circle-fitting a crescent, which is not a
    # circle. Wrong diagnosis, wrong fix.
    _rat = geo["R"] / R if R > 1 else 1.0
    _mv = float(np.hypot(dy, dx))
    _bad = (_mv > 0.25 * geo["R"]) or not (0.8 < _rat < 1.25)
    if _bad:
        progress.log(f"[warn] contact frame: limb fit move {_mv:.0f} px, scale "
                     f"x{_rat:.3f} (R={R:.0f} vs {geo['R']:.0f} px) implausible, "
                     f"overlaid as shot", None)
        dy, dx, sc = 0.0, 0.0, 1.0
    else:
        sc = _rat
    progress.log(f"aligning (shift {dy:+.1f},{dx:+.1f}px, R={R:.0f} vs {geo['R']:.0f}, "
                 f"auto-scale x{sc:.4f})", 0.7)
    for c in range(3):
        rgb[:, :, c] = ndimage.shift(rgb[:, :, c], (dy, dx), order=1, mode="nearest")
    if abs(sc - 1) > 1e-4:
        # scale about the composite disc center so the limbs match
        mat = np.array([[1 / sc, 0], [0, 1 / sc]], np.float64)
        off = [geo["cy"] * (1 - 1 / sc), geo["cx"] * (1 - 1 / sc)]
        for c in range(3):
            rgb[:, :, c] = ndimage.affine_transform(rgb[:, :, c], mat, offset=off,
                                                    order=1, mode="constant", cval=0)
    # DID THE ALIGNMENT ACTUALLY WORK? A crescent of photosphere is always
    # OUTSIDE the lunar limb -- the Moon is what is hiding the rest of it. So if
    # the aligned frame's bright arc lands inside the composite's disc, the
    # registration failed, whatever the fit residuals said. This is cheap, it is
    # geometry rather than taste, and it is what was missing when a test set's ring
    # came out 327px off centre with nothing in the log to say so.
    try:
        _al = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]
        _s = _al[::4, ::4]
        _m = _s >= np.percentile(_s, 99.98)
        _ys, _xs = np.nonzero(_m)
        if _ys.size > 200:
            _Y, _X = _ys * 4.0, _xs * 4.0
            _rr = np.hypot(_Y - geo["cy"], _X - geo["cx"])
            _med = float(np.median(_rr))
            # algebraic circle fit, valid however far the centre has drifted
            _A = np.stack([_X, _Y, np.ones_like(_X)], axis=1)
            _sol, *_ = np.linalg.lstsq(_A, _X * _X + _Y * _Y, rcond=None)
            _fx, _fy = _sol[0] / 2, _sol[1] / 2
            _fr = float(np.sqrt(max(_sol[2] + _fx * _fx + _fy * _fy, 0.0)))
            progress.log(f"contact frame: arc circle R={_fr:.0f} px, centre "
                         f"{np.hypot(_fy - geo['cy'], _fx - geo['cx']):.0f} px from the disc "
                         f"(limb R={geo['R']:.0f} px), arc at {_med:.0f} px", None)
            if _med < 0.90 * geo["R"]:
                progress.log("[warn] contact frame: ring lands inside the lunar disc, "
                             "not registered; check the contact-frame limb fit", None)
        del _al, _s, _m
    except Exception as _e:
        progress.log(f"[warn] contact frame: ring geometry not checked ({_e})", None)
    top = float(np.percentile(lum, 99.9))
    # ENCODED OVER THE FRAME'S OWN PEAK (2026-11-19), not clipped at its 99.9th
    # percentile: that clip, channel by channel, left 35 % of a test ring's
    # pixels with a channel at 1 and 14 % flat white, so the core had no
    # gradient and its edge went off-colour. `peak` (in units of `top`) goes
    # to contact.json; render.ring_light decodes lin = layer^2.2 x peak. The
    # peak is the brightest CHANNEL (red runs above the luminance in a warm
    # ring), taken slightly blurred so one hot pixel cannot set it; a few
    # single pixels above it clip, which nobody sees.
    _pk = max(float(ndimage.gaussian_filter(rgb[::2, ::2, _c], 1.5).max()) for _c in range(3))
    _pk = max(_pk / max(top, 1e-6), 1.0)
    _mx = float(np.max(rgb)) / max(top, 1e-6)
    disp = np.clip(rgb / (max(top, 1e-6) * _pk), 0, 1) ** (1 / 2.2)
    _frac = (_nsat / float(rf.bayer.size)) if _nsat >= 0 else None
    progress.log(f"contact frame: peak {_pk:.2f}x its 99.9th percentile, brightest channel "
                 f"{_mx:.2f}x" + (f", {_nsat} sensor pixels clipped ({100 * _frac:.3f} %)"
                                  if _frac is not None else ""), None)
    try:
        json.dump({"peak": _pk, "top": top, "max_channel": _mx, "sensor_clipped_px": _nsat,
                   "sensor_clipped_frac": _frac},
                  open(os.path.join(wd, "contact.json"), "w"), indent=1)
    except Exception as _e:
        progress.log(f"[warn] contact frame: contact.json not written ({_e})", None)
    # match the composite frame size if the sensor crop differs slightly
    Hc, Wc = load_big(os.path.join(wd, "hdr_lum.npy")).shape
    out = np.zeros((Hc, Wc, 3), np.float32)
    out[:min(H, Hc), :min(W, Wc)] = disp[:min(H, Hc), :min(W, Wc)]
    np.save(os.path.join(wd, "contact_rgb.npy"), out.astype(np.float16))
    progress.log("[ok] contact frame ready", 1.0)


def fit_limb_band(lum, cy0, cx0, R0, band=36, n_ang=720):
    """Refine a limb fit within +/-band px of a known solution (full-res units)."""
    sm = _pgauss(lum[::2, ::2], 2)
    cy, cx, R = cy0 / 2, cx0 / 2, R0 / 2
    b = band / 2
    for _ in range(3):
        ang = np.linspace(0, 2 * np.pi, n_ang, endpoint=False)
        rr = np.arange(R - b, R + b, 0.5)
        ys = np.clip(cy + rr[None, :] * np.sin(ang)[:, None], 0, sm.shape[0] - 1)
        xs = np.clip(cx + rr[None, :] * np.cos(ang)[:, None], 0, sm.shape[1] - 1)
        prof = ndimage.map_coordinates(sm, [ys, xs], order=1)
        grad = np.gradient(prof, axis=1)
        ridx = np.argmax(grad, axis=1)
        redge = rr[ridx]
        strength = grad[np.arange(n_ang), ridx]
        m = strength > np.percentile(strength, 50)
        ye = cy + redge[m] * np.sin(ang[m]); xe = cx + redge[m] * np.cos(ang[m])
        A = np.c_[2 * xe, 2 * ye, np.ones(m.sum())]
        sol, *_ = np.linalg.lstsq(A, xe ** 2 + ye ** 2, rcond=None)
        cx, cy = sol[0], sol[1]
        R = np.sqrt(sol[2] + cx ** 2 + cy ** 2)
    return cy * 2, cx * 2, R * 2
