"""COMETS IN THE STACK (2026-11-27).

A comet near the Sun shows in a wide-field stack as a small fuzzy patch among
the stars. The star search (stars.py) leaves it alone on purpose: nothing in
the catalogue sits under it, so it is "unconfirmed" and stays in the picture.
This module finds such patches, lets the user say which one is a comet and
what it is called, and brightens a confirmed comet in the finished picture.

THE SEARCH (find). On the stack's luminance, binned so the Moon's radius is
about 130 px: a band-pass at two widths, each divided by the local noise, and
its peaks from Z_MIN up. A peak is a candidate when
  * it lies from RMIN lunar radii outwards (inside, corona structure gives
    the same kind of patch),
  * no catalogue star and no planet sits on it,
  * its light falls to half further out than the stars' of the same stack
    do: at least WIDER times their median radius and WIDER_P90 times the
    radius nine in ten of them stay under, at most WIDER_MAX times the
    median -- a star of any brightness has the stars' width, a comet's coma
    is wider, a knot in a streamer far wider,
  * it stands alone: the ring from 3 to 5 half-light radii around it, with
    its slope taken out, is level to LEVEL of the patch's height in each of
    eight sectors. A knot in a streamer has the streamer running through
    that ring.
The search needs the catalogue solution of the star check: without it there
is no star width to compare with and no way to tell a star from a patch.

Measured on the one stack with a comet at hand (120 mm, Moon radius 133 px):
the comet at 32 and 24 noise units in the two bands, every other peak without
a star beyond 2.5 lunar radii under 7.5; its half-light radius 5.1 px against
2.5 px for the stars; the ring around it level to 0.06 of its height. In a
second, sharper stack of the same frames its head is tighter: 4.2 px, 1.67
times the stars' median, while the forty brightest stars run from 2.05 to
3.33 px (nine in ten under 3.16). A fixed 1.6 times the median would have
passed it by 4 %; the limit is therefore set against the stars' own spread
(here 3.63 px). A comet with a head as tight as a star is not found. On four
other stacks (250 to 600 mm) every patch without a star that reached 7 noise
units was a streamer knot: ring uneven by 0.38 to 3.5 of its height, width 3
to 4.6 times the stars'. None of them is offered.

WHAT IS A COMET IS THE USER'S DECISION. A candidate is shown on the page and
becomes a comet when confirmed there, with a name if one is typed. The answer
is kept beside the frames (STATE), by the patch's place relative to the Moon,
so it holds for later stacks of the folder.

KNOWN is a short table of comets whose place at an eclipse is on record:
date, name, offset from the Sun. A candidate within the entry's radius gets
that name and counts as confirmed unless the user says otherwise -- found as
a fuzzy patch and at the recorded place are two independent findings.

THE KREUTZ PATH (kreutz.py). Most comets close to the Sun are small members
of one family and never get an orbit or a designation; no table can hold
them. For each candidate the search notes how far it lies from the family's
path on the sky at the eclipse's date. A candidate on the path is NOT
confirmed by that -- about 8 % of the sky from 2 to 5 degrees around the Sun
lies on it -- but once the user confirms it and types no name, it is called
KREUTZ_NAME instead of standing nameless. A known or a typed name comes
first.

THE STRENGTH CONTROL (overlay). On the finished, display-encoded picture: the
comet's light above its surroundings (a plane through the ring around it),
smoothed to half the coma's half-light radius, is added (strength - 1) times
more. At strength 1 nothing changes.
Only light clearly above the local grain is raised, so the grain of the sky
around the comet stays as it is and no disc shows. The page's cometOverlay
is the same formula.
"""
import json
import math
import os

import numpy as np

COMETS_BUILD = 3                        # 2: the width limit set against the stars' own spread
                                        # 3: each candidate's place against the Kreutz path
FILE = "comets.json"                    # work folder: what the search found
STATE = "eclipseforge_comets.json"      # beside the frames: the user's answers
SIGMAS = (2.5, 4.0)                     # band-pass widths, binned px (R ~ 130 px)
R_BIN = 130.0
RMIN = 2.5                              # lunar radii
Z_MIN = 10.0
WIDER = 1.3                             # half-light radius over the stars' median ...
WIDER_P90 = 1.15                        # ... and over the radius nine in ten stars stay under
WIDER_MAX = 5.0                         # at most this times the median (a streamer's knot is far wider)
LEVEL = 0.25                            # the ring around the patch: sector medians within this of its height
STAR_CLEAR = 3.0                        # star half-light radii a candidate keeps from a star (min 15 px binned)
PLANET_CLEAR_DEG = 0.2
MAX_N = 3
SAME_R = 0.25                           # lunar radii: the same patch in a later stack
LIFT_R = 6.0                            # lift disc, half-light radii
LIFT_RING = 1.4                         # surroundings: LIFT_R .. LIFT_RING*LIFT_R
LIFT_SMOOTH = 0.5                       # smoothing sigma, half-light radii
LIFT_FLOOR = 2.0                        # only light this many grain sigmas up is raised
KREUTZ_NAME = "Kreutz sungrazer"        # a confirmed comet on the family's path without another name

# Comets with a recorded place at an eclipse: offset from the Sun in degrees
# (east and north on the sky), measured in one stack near mid-eclipse of the
# path. within_deg covers the comet's own motion over the eclipse's ground
# track (a sungrazer at this distance moves about 0.3 deg an hour).
KNOWN = [
    dict(date="2024-04-08", name="SOHO-5008", east_deg=2.43, north_deg=-0.76, within_deg=0.6),
]


def _log(progress, msg, frac=None):
    # the server hands its Progress object (with .log, as stars.py uses it);
    # a plain function works too
    if progress is None:
        print(msg)
    elif hasattr(progress, "log"):
        progress.log(msg, frac)
    else:
        progress(msg, frac)


def _folder(wd):
    return os.path.dirname(os.path.abspath(wd))


def _set_date(wd, cat=None):
    """The eclipse's date as YYYY-MM-DD: the observing site's, else the one the
    catalogue check took from the eclipse table, else the frames' own."""
    try:
        from . import observer as _ob
        s = _ob.load(_folder(wd))
        if s and s.get("ut"):
            return "%04d-%02d-%02d" % tuple(int(v) for v in s["ut"][:3])
    except Exception:
        pass
    src = str((cat or {}).get("date_source", ""))
    if src.startswith("eclipse table ("):
        return src[len("eclipse table ("):][:10].replace(":", "-")
    try:
        ts = json.load(open(os.path.join(wd, "report.json"))).get("shot_first")
        if ts:
            return str(ts)[:10].replace(":", "-")
    except Exception:
        pass
    try:
        tl = json.load(open(os.path.join(wd, "timeline_exif.json")))
        tss = sorted(str(v.get("ts")) for v in tl.values() if isinstance(v, dict) and v.get("ts"))
        return tss[0][:10].replace(":", "-") if tss else None
    except Exception:
        return None


def _jd(wd):
    try:
        from . import observer as _ob, starcat as _sc
        s = _ob.load(_folder(wd))
        if s and s.get("ut"):
            Y, M, D, h = s["ut"][:4]
            return _sc._jd(int(Y), int(M), int(D), float(h))
    except Exception:
        pass
    return None


def _jd_of_date(date):
    """Noon UT of a YYYY-MM-DD date as a Julian date; None if unreadable.
    For the Kreutz path a date is enough (kreutz.py)."""
    try:
        from . import starcat as _sc
        Y, M, D = (int(v) for v in str(date).split("-")[:3])
        return _sc._jd(Y, M, D, 12.0)
    except Exception:
        return None


def sky_offset(cat, cy, cx, y, x):
    """(east_deg, north_deg) of picture point (y, x) from (cy, cx), with the
    catalogue solution's scale and directions; None without a solution."""
    try:
        tn = math.radians(float(cat["north_deg_cw_from_up"]))
        te = math.radians(float(cat["east_deg_cw_from_up"]))
        sc = float(cat["arcsec_per_px"]) / 3600.0
    except Exception:
        return None
    dx, dy = float(x) - float(cx), float(y) - float(cy)
    return ((dx * math.sin(te) - dy * math.cos(te)) * sc,
            (dx * math.sin(tn) - dy * math.cos(tn)) * sc)


def _half_radius(Lb, y, x, rmax=24):
    """Radius (px of Lb) at which the light around (y, x), above the median of
    the ring 2/3..1 rmax, falls to half its central value; None if no clear
    centre. Ring medians, so a neighbour or a trail's end does not count."""
    H, W = Lb.shape
    y, x = int(round(y)), int(round(x))
    if not (rmax <= y < H - rmax and rmax <= x < W - rmax):
        return None
    p = np.asarray(Lb[y - rmax:y + rmax + 1, x - rmax:x + rmax + 1], np.float32)
    yy, xx = np.mgrid[-rmax:rmax + 1, -rmax:rmax + 1]
    rr = np.hypot(yy, xx)
    bg = float(np.median(p[(rr >= rmax * 2 / 3.0) & (rr <= rmax)]))
    c0 = float(p[rr < 1.5].mean()) - bg
    if not c0 > 0:
        return None
    prev_r, prev_v = 0.0, c0
    for k in range(1, rmax):
        m = (rr >= k - 0.5) & (rr < k + 0.5)
        v = float(np.median(p[m])) - bg
        if v < 0.5 * c0:
            t = (prev_v - 0.5 * c0) / max(prev_v - v, 1e-30)
            return float(prev_r + t * (k - prev_r))
        prev_r, prev_v = float(k), v
    return None


def _ring_unevenness(Lb, y, x, half, a=3.0, b=5.0, n=8):
    """How uneven the surroundings are: the ring a..b half-light radii round
    (y, x), a plane fitted to it and taken out, in n sectors -- the largest
    sector median over the patch's central height. None near the border."""
    rmax = int(math.ceil(b * half)) + 1
    y, x = int(round(y)), int(round(x))
    H, W = Lb.shape
    if not (rmax <= y < H - rmax and rmax <= x < W - rmax):
        return None
    p = np.asarray(Lb[y - rmax:y + rmax + 1, x - rmax:x + rmax + 1], np.float64)
    yy, xx = np.mgrid[-rmax:rmax + 1, -rmax:rmax + 1]
    rr = np.hypot(yy, xx)
    ring = (rr >= a * half) & (rr <= b * half)
    if int(ring.sum()) < 8 * n:
        return None
    co = np.linalg.lstsq(np.c_[np.ones(int(ring.sum())), yy[ring], xx[ring]], p[ring], rcond=None)[0]
    res = p - (co[0] + co[1] * yy + co[2] * xx)
    c0 = float(res[rr < 1.5].mean())
    if not c0 > 0:
        return None
    th = np.arctan2(yy, xx)
    worst = 0.0
    for k in range(n):
        m = ring & (th >= -np.pi + k * 2 * np.pi / n) & (th < -np.pi + (k + 1) * 2 * np.pi / n)
        if m.any():
            worst = max(worst, abs(float(np.median(res[m]))))
    return worst / c0


def find(wd, progress=None):
    """Search the stack for fuzzy patches that are no star. Returns the dict
    written to FILE: status, candidates (full-resolution picture px)."""
    from scipy import ndimage
    out = {"build": COMETS_BUILD, "candidates": []}
    try:
        st = json.load(open(os.path.join(wd, "stars.json")))
    except Exception:
        out["status"] = "no star search result"
        return out
    out["stars_mtime"] = os.path.getmtime(os.path.join(wd, "stars.json"))
    cat = st.get("catalogue") or {}
    if cat.get("status") != "solved":
        out["status"] = "the star check has no catalogue solution here"
        return out
    try:
        g = json.load(open(os.path.join(wd, "geometry.json")))
        cy, cx, R = float(g["cy"]), float(g["cx"]), float(g["R"])
        L = np.load(os.path.join(wd, "hdr_lum.npy"), mmap_mode="r")
    except Exception as e:
        out["status"] = f"stack not readable ({e})"
        return out
    f = max(1, int(round(R / R_BIN)))
    H, W = L.shape[0] // f * f, L.shape[1] // f * f
    Lb = np.asarray(L[:H, :W], np.float32)
    if f > 1:
        Lb = Lb.reshape(H // f, f, W // f, f).mean(axis=(1, 3))
    Hb, Wb = Lb.shape
    cyb, cxb, Rb = (cy - (f - 1) / 2.0) / f, (cx - (f - 1) / 2.0) / f, R / f
    yy, xx = np.ogrid[:Hb, :Wb]
    rr = np.hypot(yy - cyb, xx - cxb) / Rb
    # the stars' own width, measured the same way as a candidate's
    stars_ = [(c["y"] / f, c["x"] / f, float(c.get("flux_snr", 0) or 0)) for c in st.get("stars", [])
              if c.get("class") == "star" and c.get("catalogue")]
    stars_.sort(key=lambda t: -t[2])
    hw = [h for h in (_half_radius(Lb, y, x) for y, x, _ in stars_[:40]) if h]
    if len(hw) < 3:
        out["status"] = "too few stars to compare a patch's width with"
        return out
    star_half = float(np.median(hw))
    wide_from = max(WIDER * star_half, WIDER_P90 * float(np.percentile(hw, 90)))
    clear = max(15.0, STAR_CLEAR * star_half)
    planets = []
    JD = _jd(wd)
    if JD is not None:
        try:
            from . import skyview as _sv, starcat as _sc
            ra0, de0 = _sc.sun_j2000(JD)
            for p in _sv.planets(JD):
                ra, de = float(p["ra"]), float(p["dec"])
                planets.append((((ra - ra0 + 180) % 360 - 180) * math.cos(math.radians(de0)), de - de0))
        except Exception:
            planets = []
    peaks = {}
    b = 64
    for sg in SIGMAS:
        D = ndimage.gaussian_filter(Lb, sg) - ndimage.gaussian_filter(Lb, 3 * sg)
        nb_y, nb_x = Hb // b, Wb // b
        if nb_y < 3 or nb_x < 3:
            out["status"] = "picture too small for the search"
            return out
        blk = D[:nb_y * b, :nb_x * b].reshape(nb_y, b, nb_x, b)
        med = np.median(blk, axis=(1, 3))
        mad = np.median(np.abs(blk - med[:, None, :, None]), axis=(1, 3)) * 1.4826
        rms = ndimage.zoom(ndimage.median_filter(mad, 5), (Hb / nb_y, Wb / nb_x), order=1)[:Hb, :Wb]
        Z = D / np.maximum(rms, 1e-30)
        Z[rr < RMIN] = 0
        m_ = 40
        Z[:m_] = 0; Z[-m_:] = 0; Z[:, :m_] = 0; Z[:, -m_:] = 0
        mx = ndimage.maximum_filter(Z, 25)
        for y, x in np.argwhere((Z == mx) & (Z >= Z_MIN)):
            key = next((k for k in peaks if math.hypot(k[0] - y, k[1] - x) < 12), None)
            if key is None or peaks[key] < float(Z[y, x]):
                if key is not None:
                    del peaks[key]
                peaks[(int(y), int(x))] = float(Z[y, x])
        del D, Z
    cands = []
    for (y, x), z in sorted(peaks.items(), key=lambda t: -t[1]):
        if any(math.hypot(y - a, x - b_) < clear for a, b_, _ in stars_):
            continue
        half = _half_radius(Lb, y, x)
        if half is None or not (wide_from <= half <= WIDER_MAX * star_half):
            continue
        lv = _ring_unevenness(Lb, y, x, half)
        if lv is None or lv > LEVEL:
            continue
        Y, X = y * f + (f - 1) / 2.0, x * f + (f - 1) / 2.0
        off = sky_offset(cat, cy, cx, Y, X)
        if off and any(math.hypot(off[0] - pe, off[1] - pn) < PLANET_CLEAR_DEG for pe, pn in planets):
            continue
        c = dict(y=round(float(Y), 1), x=round(float(X), 1), z=round(z, 1),
                 r=round(float(math.hypot(Y - cy, X - cx) / R), 2),
                 half_px=round(float(half * f), 2), star_half_px=round(float(star_half * f), 2))
        if off:
            c["east_deg"], c["north_deg"] = round(off[0], 3), round(off[1], 3)
            c["sep_deg"] = round(math.hypot(*off), 3)
        cands.append(c)
        if len(cands) >= MAX_N:
            break
    date = _set_date(wd, cat)
    for c in cands:
        for k in KNOWN:
            if k["date"] == date and "east_deg" in c and math.hypot(
                    c["east_deg"] - k["east_deg"], c["north_deg"] - k["north_deg"]) <= k["within_deg"]:
                c["known"] = k["name"]
                break
    JDk = JD if JD is not None else _jd_of_date(date)
    if JDk is not None:
        try:
            from . import kreutz as _kr
            for c in cands:
                if "east_deg" in c:
                    kr = _kr.nearest(JDk, c["east_deg"], c["north_deg"])
                    if kr:
                        c["kreutz"] = kr
        except Exception:
            pass
    out.update(status="searched", candidates=cands, moon=[cy, cx, R], date=date,
               star_half_px=round(star_half * f, 2), wide_from_px=round(wide_from * f, 2))
    if cands:
        _log(progress, "comets: " + "; ".join(
            f"fuzzy patch at {c['r']:.1f} lunar radii"
            + (f" ({c['sep_deg']:.2f} deg from the Sun)" if "sep_deg" in c else "")
            + (f", at the recorded place of {c['known']}" if c.get("known") else "")
            + (f", on the Kreutz sungrazers' path ({c['kreutz']['off_deg']:.2f} deg off)"
               if (c.get("kreutz") or {}).get("on_path") else "")
            for c in cands) + " -- see Stars on the page")
    return out


def load(wd, progress=None):
    """The search result for this stack, searched now if there is none yet or
    the star file is newer."""
    p = os.path.join(wd, FILE)
    try:
        d = json.load(open(p))
        sm = os.path.getmtime(os.path.join(wd, "stars.json"))
        if d.get("build") == COMETS_BUILD and abs(float(d.get("stars_mtime", -1)) - sm) < 1e-3:
            return d
    except Exception:
        pass
    d = find(wd, progress)
    try:
        json.dump(d, open(p, "w"), indent=1)
    except Exception:
        pass
    return d


def _answers(wd):
    try:
        a = json.load(open(os.path.join(_folder(wd), STATE))).get("answers", [])
        return [x for x in a if isinstance(x, dict)]
    except Exception:
        return []


def _rel(c, moon):
    cy, cx, R = moon
    return (float(c["y"]) - cy) / R, (float(c["x"]) - cx) / R


def _answer_for(c, moon, answers):
    dy, dx = _rel(c, moon)
    for a in answers:
        try:
            if math.hypot(dy - float(a["dy_R"]), dx - float(a["dx_R"])) <= SAME_R:
                return a
        except Exception:
            continue
    return None


def _kreutz_name(c):
    return KREUTZ_NAME if (c.get("kreutz") or {}).get("on_path") else ""


def listing(wd, progress=None):
    """Candidates with the user's answers: each gets id, status ("open",
    "comet", "no") and name."""
    d = load(wd, progress)
    moon = d.get("moon")
    ans = _answers(wd)
    out = []
    for i, c in enumerate(d.get("candidates", [])):
        c = dict(c, id=i)
        a = _answer_for(c, moon, ans) if moon else None
        if a is not None:
            c["status"] = "comet" if a.get("comet") else "no"
            c["name"] = str(a.get("name") or c.get("known") or _kreutz_name(c)) if a.get("comet") else ""
        elif c.get("known"):
            c["status"], c["name"] = "comet", c["known"]
        else:
            c["status"], c["name"] = "open", ""
        out.append(c)
    return out


def confirmed(wd):
    return [c for c in listing(wd) if c["status"] == "comet"]


def answer(wd, cid, comet, name=""):
    """Record the user's answer for candidate cid; returns the new listing."""
    d = load(wd)
    cid = int(cid)
    if not 0 <= cid < len(d.get("candidates", [])):
        raise ValueError("no such candidate")
    c = d["candidates"][cid]
    moon = d["moon"]
    dy, dx = _rel(c, moon)
    ans = [a for a in _answers(wd)
           if math.hypot(dy - float(a.get("dy_R", 9e9)), dx - float(a.get("dx_R", 9e9))) > SAME_R]
    ans.append(dict(dy_R=round(dy, 4), dx_R=round(dx, 4), comet=bool(comet),
                    name=str(name or "").strip()[:60]))
    json.dump({"answers": ans}, open(os.path.join(_folder(wd), STATE), "w"), indent=1)
    return listing(wd)


def patches(wd, q=1):
    """Confirmed comets on a grid decimated q times: (cy, cx, half) each."""
    return [((c["y"] - (q - 1) / 2.0) / q, (c["x"] - (q - 1) / 2.0) / q, max(c["half_px"] / q, 1.0))
            for c in confirmed(wd)]


def overlay(rgb, comets_, P):
    """Raise the confirmed comets in a finished (display-encoded) picture, in
    place. comets_: (cy, cx, half) per comet on this picture's grid."""
    s = float(P.get("cometStrength", 1.0) or 1.0)
    if s <= 1.0 + 1e-6 or not comets_:
        return
    from scipy import ndimage
    H, W = rgb.shape[:2]
    for cy, cx, half in comets_:
        ra = LIFT_R * half
        ro = LIFT_RING * ra
        y0, y1 = int(math.floor(cy - ro)) - 1, int(math.ceil(cy + ro)) + 2
        x0, x1 = int(math.floor(cx - ro)) - 1, int(math.ceil(cx + ro)) + 2
        if y0 < 0 or x0 < 0 or y1 > H or x1 > W:
            continue                       # too close to the border for a clean ring
        sub = rgb[y0:y1, x0:x1]
        yy, xx = np.mgrid[y0:y1, x0:x1]
        rr = np.hypot(yy - cy, xx - cx)
        ring = (rr >= ra) & (rr <= ro)
        if int(ring.sum()) < 20:
            continue
        sg = max(LIFT_SMOOTH * half, 0.5)
        t = np.clip((ra - rr) / (0.35 * ra), 0, 1)
        w = (t * t * (3 - 2 * t)).astype(np.float32)
        # the surroundings as a plane through the ring: near the Sun, or on a
        # vignetted corner, the sky under the comet slopes, and a level taken
        # as the ring's median left that slope in the "grain" the floor is
        # measured from -- the comet then never rose above it
        A = np.c_[np.ones(int(ring.sum())), (yy - cy)[ring], (xx - cx)[ring]].astype(np.float64)
        AtA = A.T @ A
        for ch in range(3):
            co = np.linalg.solve(AtA, A.T @ sub[..., ch][ring].astype(np.float64))
            plane = co[0] + co[1] * (yy - cy) + co[2] * (xx - cx)
            e = ndimage.gaussian_filter((sub[..., ch] - plane).astype(np.float64), sg, mode="nearest", truncate=3.0)
            m0 = float(np.median(e[ring]))
            floor = m0 + LIFT_FLOOR * 1.4826 * float(np.median(np.abs(e[ring] - m0)))
            sub[..., ch] += np.float32(s - 1.0) * w * np.clip(e - floor, 0, None)
        np.clip(sub, 0, 1, out=sub)
