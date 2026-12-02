"""LIMB COVERAGE (lab, 2026-11-23): how much of the Sun's rim the Moon hid,
frame by frame, and how much of it the finished picture hides.

During totality the Moon slides across the Sun. Just after second contact it
barely covers the limb on its leading side, towards third contact the same on
the trailing side; in between it covers a band all round. The prominence layer
already takes each short frame only outside that frame's own Moon, so what a
frame saw is in the layer -- but the picture draws ONE Moon (at mid-totality),
and whatever lies inside that drawn disc does not show.

This module measures, per position angle round the Sun:
  * h_draw  -- the height above the Sun's limb hidden by the drawn Moon;
  * h_best  -- the lowest height any used frame saw (its Moon edge), and which
               frame that was;
  * the band between the two: seen by some frame, hidden in the picture.

INPUTS, MEASURED WHERE POSSIBLE
  * Moon centre per frame: the bracket tiers from report.json "moon_track"
    (pre-crop coordinates, shifted by the autocrop), the short frames from
    prom_short.json (each frame's own fitted Moon, registered on the
    prominences, i.e. on the Sun). Times: the tiers' track times, the short
    frames' EXIF times (whole seconds), all counted from the first stacked
    frame (report "shot_first"; the track's own zero is shifted onto it by
    moon_track "zero_from_first_s", the contacts by contacts.from_first_stacked).
  * Moon track: a straight-line fit of those centres against time.
  * Mid-totality: report.json "contacts" (mid_s, set from the contact frames
    or the site).
  * From the eclipse elements at the observing site (eclipses.py), the only
    MODEL inputs: the Sun's radius relative to the Moon's,
    rho_s / rho_m = (L1' + L2') / (L1' - L2'), and the Moon's closest
    approach to the Sun's centre, 2 m / (L1' - L2') Moon radii. The side of
    that small offset cannot be told from the image without the sky
    orientation, so the result is given for no offset and for both sides.
  * The Sun's centre: the fitted Moon position at mid-totality (+ the offset).
Heights in pixels and in km (the Sun's radius = 696 000 km).
"""
from __future__ import annotations
import json, math, os, datetime
import numpy as np

R_SUN_KM = 696000.0


def _site(folder):
    try:
        return json.load(open(os.path.join(folder, "eclipseforge_site.json")))
    except Exception:
        return None


def _site_dated(wd, folder):
    """The site as entered, with the eclipse's date filled in from the frames
    when the date field was left empty (2026-11-24: a site with position but
    no date gave no Sun model, so the statistics tab had no prominences, no
    Sun's size and no Moon track; the other cards already took the date from
    the frames). The frames' date is snapped to the nearest eclipse in the
    table within a day (a camera clock on local time)."""
    site = dict(_site(folder) or {})
    if site.get("date") or site.get("lat") is None:
        return site
    try:
        from . import polarmap as _pm
        from . import extras as _ex
        from . import eclipses as E
        import datetime as _dt
        d = _ex._date_of(_pm._time_jd(wd, folder), {})
        if not d:
            return site
        d0 = _dt.date.fromisoformat(d)
        best = None
        for k in E.ECLIPSES:
            try:
                dd = abs((_dt.date.fromisoformat(str(k)[:10]) - d0).days)
            except Exception:
                continue
            if dd <= 1 and (best is None or dd < best[0]):
                best = (dd, k)
        if best:
            site["date"] = best[1]
    except Exception:
        pass
    return site


def sun_model(site):
    """rho_s/rho_m, closest approach (Moon radii), rate (Moon radii/s),
    duration (s) at the site from the eclipse elements; None without a site."""
    from . import eclipses as E
    try:
        date = str(site["date"]); lat = float(site["lat"]); lon = float(site["lon"])
        hm = float(site.get("height_m") or 0.0)
        EL = E.ECLIPSES[date]
    except Exception:
        return None
    loc = E.local(date, lat, lon, hm)
    if not loc.get("total"):
        return None
    D2R = math.pi / 180.0
    phi = lat * D2R
    U = math.atan(0.99664719 * math.tan(phi))
    h = hm / 6378140.0
    rsp = 0.99664719 * math.sin(U) + h * math.sin(phi)
    rcp = math.cos(U) + h * math.cos(phi)
    t = loc["mid_ut"] - EL["t0"] + EL["dT"] / 3600.0
    u, v, a, b, L1, L2, zeta, d, H = E._state(EL, t, rsp, rcp, lon)
    k = 2.0 / (L1 - L2)                    # Moon radii per fundamental-plane unit
    return dict(rs_rm=(L1 + L2) / (L1 - L2), offset_rm=math.hypot(u, v) * k,
                rate_rm_s=math.hypot(a, b) / 3600.0 * k, duration_s=loc["duration_s"],
                magnitude=loc["magnitude"])


def frame_moons(wd, which="prominence"):
    """[(label, t_s, cy, cx, R)] in the merge's coordinates.
    which="prominence": only what feeds the prominence layer (prom_short.json:
    the short frames and the fastest tiers, each with its own Moon fitted on
    the Sun-registered frame); "all": every bracket tier of the Moon track too
    (their limb is overexposed, so they do not show prominences)."""
    rep = json.load(open(os.path.join(wd, "report.json")))
    crop = rep.get("autocrop_px") or {}
    oy, ox = float(crop.get("top", 0)), float(crop.get("left", 0))
    out = []
    tiers = ((rep.get("moon_track") or {}).get("tiers") or {})
    # ONE ZERO (2026-12-01): the track's tier times count from the earliest tier's
    # mean time; shifted onto the first stacked frame (shot_first), the zero of the
    # short frames below and of the contacts (contacts.from_first_stacked)
    t_shift = float((rep.get("moon_track") or {}).get("zero_from_first_s") or 0.0)
    ps_names = set()
    try:
        ps_names = {it.get("name", "") for it in json.load(open(os.path.join(wd, "prom_short.json"))).get("items", [])
                    if it.get("used", True)}
    except Exception:
        pass
    for sec, d in tiers.items():
        lab = f"tier {sec} s"
        if which == "prominence" and ps_names and not any(n.startswith("tier") and abs(
                float(n.split()[1].rstrip("s")) - float(sec)) < 1e-6 for n in ps_names):
            continue
        out.append((lab, float(d["t"]) + t_shift, float(d["cy"]) - oy, float(d["cx"]) - ox, float(d["R"])))
    # short frames: their own fitted Moon (prom_short.json), EXIF time
    try:
        ps = json.load(open(os.path.join(wd, "prom_short.json")))
        tl = json.load(open(os.path.join(wd, "timeline_exif.json")))
        first = rep.get("shot_first")
        t0 = datetime.datetime.strptime(first, "%Y:%m:%d %H:%M:%S") if first else None
        for it in ps.get("items", []):
            nm = it.get("name", "")
            if nm.startswith("tier") or not it.get("used", True) or not it.get("moon"):
                continue
            ts = (tl.get(nm) or {}).get("ts")
            if not ts or t0 is None:
                continue
            t = (datetime.datetime.strptime(ts, "%Y:%m:%d %H:%M:%S") - t0).total_seconds()
            cy, cx, R = it["moon"]
            out.append((nm.rsplit(".", 1)[0], t, float(cy), float(cx), float(R)))
    except Exception:
        pass
    return sorted(out, key=lambda r: r[1])


def coverage(wd, folder, step_deg=1.0, offset_sign=0, which="prominence"):
    """Per position angle (image angle, 0 = up, clockwise): h_draw, h_best,
    best frame. offset_sign: 0 (none), +1 / -1 (the two sides)."""
    rep = json.load(open(os.path.join(wd, "report.json")))
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    fr = frame_moons(wd, which)
    # the TRACK (and with it the Sun's centre) from every frame that measured
    # the Moon; the coverage from the frames in `which` only
    fa = frame_moons(wd, "all")
    t = np.array([f[1] for f in fa]); y = np.array([f[2] for f in fa]); x = np.array([f[3] for f in fa])
    t_cov = np.array([f[1] for f in fr])
    # ONE Moon radius for every frame: the Moon's size does not change during
    # totality, but the fitted edge does -- the long tiers' fits come out 6-8 px
    # smaller (608-611 px against 617-619 px on the 600 mm set), the bright
    # inner corona pulling the edge inward. The short frames' fits (no
    # corona glare) give the radius.
    _short = [f[4] for f in fr if not f[0].startswith("tier")]
    _fast = [f[4] for f in fr if f[0].startswith("tier") and f[1] <= min(t_cov) + 20]
    Rm = float(np.median(_short or _fast or [f[4] for f in fr]))
    fr = [(f[0], f[1], f[2], f[3], Rm) for f in fr]
    # straight-line track. ONE INSTANT (2026-11-25): when every tier carries
    # the Moon of one reference instant (tiers stacked per frame on the lunar
    # track), all the times are equal and a line through them is undefined:
    # on the 2023 test set it put the Sun's centre 50 000 px off the frame,
    # and every card drawn about it (strip, close-ups, corona shape) failed.
    # Then the Moon of that instant is the place, and there is no track.
    if len(t) < 2 or float(np.ptp(t)) < 1.0:
        Ay = np.array([0.0, float(np.mean(y))]); Ax = np.array([0.0, float(np.mean(x))])
    else:
        Ay = np.polyfit(t, y, 1); Ax = np.polyfit(t, x, 1)
    vel = np.array([Ay[0], Ax[0]])
    res = np.hypot(y - np.polyval(Ay, t), x - np.polyval(Ax, t))
    from . import contacts as _ct
    ct = _ct.from_first_stacked(rep) or {}          # the contacts on the frames' zero
    t_mid = float(ct.get("mid_s", np.mean(t)))
    model = sun_model(_site_dated(wd, folder) or {})
    if model is None:
        raise RuntimeError("no observing site / eclipse elements: the Sun's size is unknown")
    Rs = model["rs_rm"] * Rm
    S = np.array([np.polyval(Ay, t_mid), np.polyval(Ax, t_mid)])
    if offset_sign:
        n = np.array([-vel[1], vel[0]]) / (np.hypot(*vel) or 1.0)
        S = S + offset_sign * model["offset_rm"] * Rm * n
    # the drawn Moon (geometry) and every frame's Moon, along rays from S
    th = np.deg2rad(np.arange(0.0, 360.0, step_deg))
    uy, ux = -np.cos(th), np.sin(th)          # 0 = up, clockwise (y grows down)

    def edge(cy, cx, R):
        dy, dx = S[0] - cy, S[1] - cx
        bq = dy * uy + dx * ux
        c = dy * dy + dx * dx - R * R
        return -bq + np.sqrt(np.maximum(bq * bq - c, 0.0))   # far root: S is inside

    h_draw = edge(float(geo["cy"]), float(geo["cx"]), float(geo["R"])) - Rs
    H = np.array([edge(f[2], f[3], f[4]) - Rs for f in fr])
    ib = np.argmin(H, axis=0)
    h_best = H[ib, np.arange(H.shape[1])]
    km = R_SUN_KM / Rs
    return dict(pa=np.rad2deg(th), h_draw=h_draw, h_best=h_best, best=[fr[i][0] for i in ib],
                best_t=np.array([fr[i][1] for i in ib]), km_per_px=km, Rs=Rs, Rm=Rm, S=S,
                vel=vel, track_rms=float(np.sqrt(np.mean(res ** 2))), t_mid=t_mid, model=model,
                frames=fr, draw=(float(geo["cy"]), float(geo["cx"]), float(geo["R"])))
