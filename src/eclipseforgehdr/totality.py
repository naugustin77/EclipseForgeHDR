"""WHICH FRAMES BELONG TO TOTALITY, BY THEIR TIME STAMPS (2026-12-05).

A folder can hold frames that are not totality at all: tests and partial-phase
frames shot minutes before second contact, sometimes at another focal length.
On a tripod test set (73 frames) seven such frames, 6 to 42 min before
totality, went into the stack: the shoot read as 45 min long, the Moon's
reference moment fell 20 min before totality, one of them became a tier's
reference frame, and the run stopped on alignment links that contradicted each
other. The pre-check offered nothing; the frames had to be found by hand.

Two rules, both from the frames' clocks only (nothing is decoded):

  1. The totality frames are the densest stretch of at most WINDOW_S (longer
     than any totality), extended by every frame shot less than GAP_OUT_S
     after or before it -- continuous shooting stays together. A frame
     separated from that stretch by a pause of GAP_OUT_S or more is outside,
     and so is a small group (EDGE_FRAC) at the stretch's edge that a pause of
     EDGE_GAP_S cuts off (a test frame 6 min before second contact).
  2. With the site saved (observer.py): the predicted contacts. The camera
     clock's whole-hour offset is the one that puts the totality frames inside
     the predicted totality (contacts.shoot_contacts uses the same search).
     A frame more than SITE_OUT_S before second or after third contact is
     outside, even when shot without a pause. The margin leaves room for a
     camera clock that is minutes off.

Nothing is decided when fewer than three frames carry a time, or when the
densest stretch holds less than half of the timed frames.
"""
import math

WINDOW_S = 480.0       # longer than the longest totality (7.5 min)
GAP_OUT_S = 60.0       # a pause this long separates a frame from the totality frames
EDGE_GAP_S = 240.0     # ... and inside the window, a pause this long cuts off a small group at its edge
EDGE_FRAC = 0.2        # (at most this share of the window's frames)
SITE_OUT_S = 300.0     # this far outside the predicted totality: not totality
SLACK_S = 90.0         # the totality frames' middle may lie this far outside the prediction


def _fmt(s):
    s = abs(float(s))
    if s >= 90:
        return f"{s / 60:.0f} min"
    return f"{s:.0f} s"


def _hm(h):
    h = h % 24.0
    return f"{int(h):02d}:{int(round(h * 60)) % 60:02d}"


def split(epochs, stamps=None, site=None):
    """epochs: {name: seconds (any origin) or None}; stamps: {name: the camera
    time stamp string}, needed for the site rule; site: observer.load() dict.
    Returns None when nothing can be said, else a dict:
      inside    set of names (timed frames that belong to totality)
      outside   {name: reason}
      clock     None, or {offset_h, from ("site", "utc", "search"), site_offset_h,
                c2_ut, c3_ut}: the camera clock that fits the prediction
      no_clock  True when the site is saved but no whole-hour offset puts the
                totality frames inside the predicted totality
    """
    tm = sorted((float(t), n) for n, t in epochs.items() if t is not None)
    if len(tm) < 3:
        return None
    ts = [t for t, _ in tm]
    # 1. the densest stretch of at most WINDOW_S
    best, j = (0, 0, -1), 0
    for i in range(len(ts)):
        while ts[i] - ts[j] > WINDOW_S:
            j += 1
        if i - j + 1 > best[0]:
            best = (i - j + 1, j, i)
    cnt, a, b = best
    if cnt < max(3, 0.5 * len(ts)):
        return None
    # a small group at either edge of the window, cut off by a long pause, is
    # not totality either: a test frame 6 min before second contact fits into
    # an 8-min window (totality itself is never interrupted that long with only
    # a few frames on one side)
    while b - a + 1 >= 3:
        cut = False
        for k in range(a, b):
            if ts[k + 1] - ts[k] >= EDGE_GAP_S:
                if k - a + 1 <= EDGE_FRAC * (b - a + 1):
                    a, cut = k + 1, True
                    break
        for k in range(b, a, -1):
            if ts[k] - ts[k - 1] >= EDGE_GAP_S:
                if b - k + 1 <= EDGE_FRAC * (b - a + 1):
                    b, cut = k - 1, True
                    break
        if not cut:
            break
    # ... extended by continuous shooting
    while a > 0 and ts[a] - ts[a - 1] < GAP_OUT_S:
        a -= 1
    while b < len(ts) - 1 and ts[b + 1] - ts[b] < GAP_OUT_S:
        b += 1
    inside = {n for _, n in tm[a:b + 1]}
    outside = {}
    for k, (t, n) in enumerate(tm):
        if k < a:
            outside[n] = f"shot {_fmt(ts[a] - t)} before the totality frames, after a pause of {_fmt(ts[a] - ts[a - 1])}" \
                if k == a - 1 else f"shot {_fmt(ts[a] - t)} before the totality frames"
        elif k > b:
            outside[n] = f"shot {_fmt(t - ts[b])} after the totality frames"
    res = {"inside": inside, "outside": outside, "clock": None, "no_clock": False}
    # 2. the predicted contacts at the saved site
    if not site or site.get("lat") is None or not site.get("date") or not stamps:
        return res
    try:
        from . import eclipses as _ecl
        from .contacts import _cam_hours
        loc = _ecl.local(site["date"], site["lat"], site["lon"], site.get("height_m") or 0.0)
    except Exception:
        return res
    if not loc.get("total") or loc.get("c2_ut") is None:
        return res
    cam = {n: _cam_hours(stamps.get(n), site["date"]) for n in epochs if stamps.get(n)}
    cam = {n: v for n, v in cam.items() if v is not None}
    cin = sorted(cam[n] for n in inside if n in cam)
    if not cin:
        return res
    mid = 0.5 * (cin[0] + cin[-1])
    c2, c3 = float(loc["c2_ut"]), float(loc["c3_ut"])
    so = site.get("utc_offset")
    cands = ([(float(so), "site")] if so is not None else []) + [(0.0, "utc")] + \
        [(float(k), "search") for k in sorted(range(-12, 15), key=lambda k: abs(k - (so or 0.0)))]
    off = how = None
    for o, h in cands:
        if c2 - SLACK_S / 3600.0 <= mid - o <= c3 + SLACK_S / 3600.0:
            off, how = o, h
            break
    if off is None:
        res["no_clock"] = True
        return res
    res["clock"] = {"offset_h": off, "from": how, "site_offset_h": so, "c2_ut": c2, "c3_ut": c3}
    lim = SITE_OUT_S / 3600.0
    for n, v in cam.items():
        ut = v - off
        if ut < c2 - lim:
            outside[n] = (f"partial phase: {_fmt((c2 - ut) * 3600.0)} before second contact "
                          f"({_hm(ut)} UT on a camera clock of UTC{off:+g})")
            inside.discard(n)
        elif ut > c3 + lim:
            outside[n] = (f"partial phase: {_fmt((ut - c3) * 3600.0)} after third contact "
                          f"({_hm(ut)} UT on a camera clock of UTC{off:+g})")
            inside.discard(n)
        elif n in outside:
            # outside by the pause rule, inside the predicted totality: kept
            # out only if it is also well apart in time (a test shot during
            # totality is still totality)
            if c2 - SLACK_S / 3600.0 <= ut <= c3 + SLACK_S / 3600.0:
                del outside[n]
                inside.add(n)
    return res
