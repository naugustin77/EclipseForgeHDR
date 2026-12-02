"""THE STATISTICS TAB'S CARDS (lab, 2026-11-23).

The tab is a page of cards to explore, each built from the run's own figures
(report.json, the caches) or computed for the observing site from the eclipse
elements. This module gathers what the cards show as one JSON-safe dict
(`data`) and draws the pictures they use (`image`). The page (gui.html) does
the interactive drawing. The sheet for print and social media is a product of
the Extras tab (stats.sheet).

Every figure says where it comes from: "measured" (from the frames),
"computed" (eclipse elements at the site) or "published" (literature).
A card whose data the run does not have carries {"why": "..."} instead.
"""
import os, json, math

import numpy as np
from scipy import ndimage
from PIL import Image

from . import stats as ST
from . import extras as X

R_SUN_KM = 696000.0
R_MOON_KM = 1737.4
R_EARTH_KM = 6371.0

# Flattening (Ludendorff) index a + b of the white-light corona, the values
# adopted in Pishkalo (2022), Solar Physics 297:40, Table 1 (29 eclipses).
PUBLISHED_FLATTENING = [
    ("1976-10-23", 0.41), ("1977-10-13", 0.31), ("1979-02-26", 0.15), ("1980-02-16", 0.09),
    ("1981-07-31", 0.21), ("1983-06-11", 0.26), ("1984-09-22", 0.35), ("1990-07-22", 0.12),
    ("1991-07-11", 0.00), ("1994-11-03", 0.27), ("1995-10-24", 0.27), ("1997-03-09", 0.27),
    ("1998-02-26", 0.22), ("1999-08-11", 0.04), ("2001-06-21", 0.07), ("2002-12-04", 0.09),
    ("2003-11-23", 0.23), ("2005-04-08", 0.23), ("2006-03-29", 0.17), ("2008-08-01", 0.21),
    ("2009-07-22", 0.24), ("2010-07-11", 0.24), ("2012-11-13", 0.014), ("2013-11-03", 0.042),
    ("2015-03-20", 0.22), ("2016-03-09", 0.12), ("2017-08-21", 0.26), ("2019-07-02", 0.266),
    ("2020-12-14", 0.273)]
# Later published values (other authors and methods than the table above):
# (date, index, uncertainty or None, short source)
LATER_FLATTENING = [
    ("2023-04-20", 0.109, 0.025, "Pangestu et al. 2024, Solar Physics 299, 58"),
    # the paper's value by the extrapolation technique most published values use
    # (0.0829 +- 0.0004), for a like-for-like comparison; its direct measurement
    # at 2 radii is 0.0761 +- 0.0007 (2026-11-24, reference updated 2026-12-02)
    ("2024-04-08", 0.083, None, "Penn et al. 2026, ApJL 1006, L25"),
]
# Minima and maxima of the sunspot cycles 21-25 (13-month smoothed sunspot
# number), SILSO, Royal Observatory of Belgium: (year, month).
CYCLE_MIN = [(1976, 3), (1986, 9), (1996, 8), (2008, 12), (2019, 12)]
CYCLE_MAX = [(1979, 12), (1989, 11), (2001, 11), (2014, 4), (2024, 10)]
FLATTENING_SPREAD = 0.08          # half the largest spread between authors for one eclipse (same paper)

_CACHE = {}


def _load(p, d=None):
    try:
        return json.load(open(p))
    except Exception:
        return d


def _year(iso):
    y, m, d = (int(v) for v in iso.split("-"))
    return y + (m - 1) / 12.0 + (d - 1) / 365.25


def _hav_km(a, b):
    la1, lo1, la2, lo2 = (math.radians(v) for v in (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def _bearing(a, b):
    la1, lo1, la2, lo2 = (math.radians(v) for v in (a[0], a[1], b[0], b[1]))
    y = math.sin(lo2 - lo1) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
    return math.degrees(math.atan2(y, x)) % 360.0


def _dest(a, brg, km):
    la1, lo1, t, d = math.radians(a[0]), math.radians(a[1]), math.radians(brg), km / 6371.0
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(t))
    lo2 = lo1 + math.atan2(math.sin(t) * math.sin(d) * math.cos(la1), math.cos(d) - math.sin(la1) * math.sin(la2))
    return [math.degrees(la2), (math.degrees(lo2) + 540.0) % 360.0 - 180.0]


def _hms(s):
    s = int(round(s))
    return f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"


# ---------------------------------------------------------------- the cards' data
def _eclipse(D, rep, n=241):
    """The eclipse at the site, sampled from first to fourth contact."""
    st = D.get("site")
    if not st or not D.get("date"):
        return {"why": "needs the observing site and the date (tab 1)"}
    from . import eclipses as E
    if D["date"] not in E.ECLIPSES:
        return {"why": "this eclipse is not in the app's list"}
    loc = E.local(D["date"], st["lat"], st["lon"], st.get("height_m") or 0.0)
    if not loc.get("obscured"):
        return {"why": "no eclipse was seen from the site entered"}
    off = st.get("utc_offset")
    tr = ST.sky_path(D["date"], st["lat"], st["lon"], st.get("height_m") or 0.0, loc, n=n)
    for q in tr:
        q["cov"] = ST._covered(math.hypot(q["mx"], q["my"]), q["rm"])
    cont = []
    for key, tag, name in (("c1_ut", "C1", "First contact: the Moon touches the Sun"),
                           ("c2_ut", "C2", "Second contact: totality begins"),
                           ("mid_ut", "mid", "Mid-eclipse"),
                           ("c3_ut", "C3", "Third contact: totality ends"),
                           ("c4_ut", "C4", "Fourth contact: the Moon leaves the Sun")):
        if loc.get(key) is not None:
            cont.append(dict(tag=tag, name=name, ut=float(loc[key])))
    out = dict(kind=D["kind"], date=D["date"], date_long=D["title_date"], total=bool(loc.get("total")),
               duration_s=float(loc.get("duration_s") or 0.0), magnitude=float(loc["magnitude"]),
               sun_alt=float(loc["sun_alt"]), utc_offset=off, site=st, track=tr, contacts=cont,
               ratio=(tr[len(tr) // 2]["rm"] if tr else None), source="computed from the eclipse elements for your site")
    mid = next((q for q in tr if q["tag"] == "mid"), None)
    if mid:
        out["sun_az"] = mid["az"]
    try:
        rate = E.moon_rate(D["date"], st["lat"], st["lon"], st.get("height_m") or 0.0)
        out["moon_rate_rm_s"] = rate
    except Exception:
        pass
    # the user's frames on the same clock: mid-totality of the shoot = computed mid-eclipse
    from . import contacts as _ctm
    ct = _ctm.from_first_stacked(rep)        # on the frames' own zero
    fr = (D.get("timeline") or {}).get("frames") or []
    if fr and ct.get("mid_s") is not None and loc.get("mid_ut") is not None:
        out["frames"] = [dict(ut=float(loc["mid_ut"]) + (f["t"] - float(ct["mid_s"])) / 3600.0, sec=f["sec"],
                              role=f["role"]) for f in fr]
        out["frames_from"] = "your frames' clock times, set on the computed mid-eclipse"
    return out


def _place(D, ecl):
    """Where the site lay across the path of totality."""
    if "why" in ecl:
        return {"why": ecl["why"]}
    if not ecl.get("total"):
        return {"why": "the site lay outside the path of totality"}
    from . import eclipses as E
    st = D["site"]
    site = [float(st["lat"]), float(st["lon"])]
    P = E.path(D["date"], fine=True)
    C = P.get("central") or []
    if len(C) < 3:
        return {"why": "no path for this eclipse"}
    d = [_hav_km(site, c) for c in C]
    i = int(np.argmin(d))
    i = min(max(i, 1), len(C) - 2)
    # the foot of the perpendicular on the centre line, between the neighbours
    best = (1e18, C[i])
    for a, b in ((C[i - 1], C[i]), (C[i], C[i + 1])):
        for t in np.linspace(0, 1, 41):
            p = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]
            dk = _hav_km(site, p)
            if dk < best[0]:
                best = (dk, p)
    foot = best[1]
    along = _bearing(C[i - 1], C[i + 1])
    if not P.get("north") or not P.get("south"):
        return {"why": "no limits for this eclipse's path"}
    # The two sides of the centre line, named by the compass where the site is
    # (the path's own "north"/"south" limits are named for the whole track and
    # can be the other way round locally). cb: the cross direction of the side
    # called pos_side; the profile runs from neg_side (left) to pos_side (right).
    cb = (along - 90.0) % 360.0
    if abs(math.cos(math.radians(cb))) >= 0.26:
        if math.cos(math.radians(cb)) < 0:
            cb = (cb + 180.0) % 360.0
        pos_side, neg_side = "north", "south"
    else:
        if math.sin(math.radians(cb)) < 0:
            cb = (cb + 180.0) % 360.0
        pos_side, neg_side = "east", "west"

    def side_of(q):
        d_ = max(_hav_km(foot, q), 1.0)
        return 1.0 if _hav_km(_dest(foot, cb, d_), q) < _hav_km(_dest(foot, (cb + 180.0) % 360.0, d_), q) else -1.0
    lim = {}
    for L in (P["north"], P["south"]):
        q = min(L, key=lambda p: _hav_km(foot, p))
        lim[side_of(q)] = _hav_km(foot, q)
    if len(lim) < 2:
        return {"why": "the limits of the path could not be told apart here"}
    dn, ds = lim[1.0], lim[-1.0]
    side = side_of(site) if best[0] > 0.5 else 1.0
    half = max(dn, ds) * 1.12
    xs = np.linspace(-half, half, 81)
    prof = []
    for x in xs:
        p = _dest(foot, cb if x >= 0 else (cb + 180.0) % 360.0, abs(float(x)))
        try:
            lo = E.local(D["date"], p[0], p[1], 0.0)
            prof.append([float(x), float(lo.get("duration_s") or 0.0)])
        except Exception:
            prof.append([float(x), 0.0])
    cl = E.local(D["date"], foot[0], foot[1], 0.0)
    gmax = 0.0
    for c in C[::max(1, len(C) // 400)]:
        try:
            gmax = max(gmax, float(E.local(D["date"], c[0], c[1], 0.0).get("duration_s") or 0.0))
        except Exception:
            pass
    # the Moon's shadow on the ground at mid-totality where the site was
    sh = None
    try:
        mid = next((c["ut"] for c in ecl.get("contacts") or [] if c["tag"] == "mid"), None)
        ring_sh = E.shadow(D["date"], float(mid)) if mid is not None else []
        if len(ring_sh) >= 24:
            m2 = len(ring_sh) // 2
            long_km = max(_hav_km(a_, b_) for a_ in ring_sh[::3] for b_ in ring_sh[::3])
            wide_km = min(_hav_km(ring_sh[k], ring_sh[(k + m2) % len(ring_sh)]) for k in range(len(ring_sh)))
            sh = dict(ring=[[float(q[0]), float(q[1])] for q in ring_sh], ut=float(mid), long_km=float(long_km),
                      wide_km=float(wide_km), sun_alt=float(ecl.get("sun_alt") or 0.0),
                      complete=len(ring_sh) == 360)
    except Exception:
        sh = None
    # the map: the band near the site, and the towns of the app's list
    span = max(250.0, 2.2 * (dn + ds), 1.3 * sh["long_km"] if sh else 0.0)

    def near(L):
        return [[float(p[0]), float(p[1])] for p in L if _hav_km(site, p) < span * 1.6]
    # the band as one ring: north limit, the sunset end, the south limit backwards, the sunrise end
    ring = list(P["north"]) + list(P.get("end_cap") or []) + list(P["south"])[::-1] + list(P.get("start_cap") or [])[::-1]
    towns = []
    try:
        cities = json.load(open(os.path.join(os.path.dirname(__file__), "eclipse_cities.json"))).get(D["date"]) or []
        cand = [c for c in cities if _hav_km(site, [c["lat"], c["lon"]]) < span]
        cand.sort(key=lambda c: -(c.get("pop") or 0))
        for c in cand[:9]:
            towns.append(dict(name=c["name"], lat=c["lat"], lon=c["lon"], duration_s=c.get("duration_s")))
    except Exception:
        pass
    return dict(site=site, foot=foot, off_km=float(best[0]) * side, pos_side=pos_side, neg_side=neg_side,
                pos_km=float(dn), neg_km=float(ds), north_km=float(dn), south_km=float(ds),
                width_km=float(dn + ds), profile=prof, here_s=float(ecl["duration_s"]),
                centre_s=float(cl.get("duration_s") or 0.0), greatest_s=gmax, span_km=span,
                map=dict(ring=near(ring), central=near(C)), towns=towns, shadow=sh,
                source="computed from the eclipse elements (sea level along the profile)")


def _drift(D, rep, geo, scale):
    """Where the Sun sat on the sensor from one exposure step to the next (the
    alignment's own offsets), and the Moon's track across the Sun."""
    mt = rep.get("moon_track") or {}
    tiers = mt.get("tiers") or {}
    sh = geo.get("abs_shift") or {}
    if len(tiers) < 3 or not sh:
        return {"why": "needs a run with at least three exposure steps"}
    shf = {round(float(k), 6): v for k, v in sh.items()}
    pts = []
    for sec, d_ in tiers.items():
        s = shf.get(round(float(sec), 6))
        if s is None:
            continue
        # a point registered to (y, x) came from (y - dy, x - dx) of the step's
        # own frame, at half size: the Sun sat at -2 * shift from the reference
        pts.append(dict(t=float(d_["t"]), sec=float(sec), dx=-2.0 * float(s[1]), dy=-2.0 * float(s[0]),
                        mx=float(d_["cx"]), my=float(d_["cy"])))
    if len(pts) < 3:
        return {"why": "the exposure steps carry no times"}
    pts.sort(key=lambda p: p["t"])
    t = np.array([p["t"] for p in pts]); x = np.array([p["dx"] for p in pts]); y = np.array([p["dy"] for p in pts])
    x -= x.mean(); y -= y.mean()
    for p, a, b in zip(pts, x, y):
        p["dx"], p["dy"] = float(a), float(b)
    span = float(t.max() - t.min())
    out = dict(points=pts, span_s=span, arcsec_per_px=scale,
               p2p_px=float(max(np.ptp(x), np.ptp(y))), rms_px=float(np.sqrt(np.mean(x * x + y * y))),
               maxdev_px=float(np.sqrt(x * x + y * y).max()),
               source="measured: the alignment's offset of each exposure step on the corona")
    if span > 5:
        vx, vy = np.polyfit(t, x, 1)[0], np.polyfit(t, y, 1)[0]
        rx, ry = x - np.polyval(np.polyfit(t, x, 1), t), y - np.polyval(np.polyfit(t, y, 1), t)
        out.update(trend_px_s=float(math.hypot(vx, vy)), trend=[float(vx), float(vy)],
                   scatter_px=float(np.sqrt(np.mean(rx * rx + ry * ry))))
    # the Moon against the Sun
    mx = np.array([p["mx"] for p in pts]); my = np.array([p["my"] for p in pts])
    out["moon"] = dict(rate_px_s=mt.get("drift_px_per_s"), total_px=mt.get("drift_px_total"),
                       expected_px_s=mt.get("drift_expected_px_per_s"),
                       track=[[float(a - mx[0]), float(b - my[0])] for a, b in zip(mx, my)],
                       radius_px=float(np.median([d_["R"] for d_ in tiers.values()])),
                       source="measured: the Moon's edge fitted in every exposure step, on the Sun-registered frames")
    return out


STAR_CARD_N = 10         # stars shown and listed on the star card, the brightest


def _sky_lines_px(sj, cat, geo, W, H):
    """THE SKY'S LINES IN THE STAR CARD'S PICTURE (2026-12-01): the ecliptic,
    the coordinate grid (J2000, about six lines across the longer side) and
    the constellation figures, in the stack's pixels, through the same map
    of the sky in the picture as the overlay (extras._sky_map). None without
    a solved star match."""
    from . import extras as _ex, skyview as _sv
    m = _ex._sky_map(sj, cat, geo, 1.0)
    if not m:
        return None
    ctx = {"skymap": m}
    deg_px = 1.0 / math.sqrt(abs(m["ax"][1] * m["ay"][2] - m["ax"][2] * m["ay"][1]))
    reach = min(75.0, math.hypot(W, H) * deg_px)
    keep = lambda x, y, ok: [[round(float(a), 1), round(float(b), 1)] for a, b, o in zip(x, y, ok) if o]   # noqa: E731
    out = dict(ecliptic=[], grid=[], const=[])
    # the ecliptic: the great circle through the Sun along the ecliptic of J2000
    ce, se = math.cos(_sv.EPS_J2000), math.sin(_sv.EPS_J2000)
    a0, d0 = math.radians(m["ra0"]), math.radians(m["de0"])
    v0 = (math.cos(d0) * math.cos(a0), math.cos(d0) * math.sin(a0), math.sin(d0))
    l0 = math.atan2(v0[1] * ce + v0[2] * se, v0[0])
    b0 = math.asin(max(-1.0, min(1.0, -v0[1] * se + v0[2] * ce)))
    tq = np.radians(np.linspace(-reach, reach, 181))
    lq, bq = l0 + tq, b0 * np.cos(tq)
    ex, ey, ez = np.cos(bq) * np.cos(lq), np.cos(bq) * np.sin(lq), np.sin(bq)
    x, y, ok = _ex._sky_xy(ctx, np.degrees(np.arctan2(ey * ce - ez * se, ex)), np.degrees(np.arcsin(np.clip(ey * se + ez * ce, -1, 1))))
    out["ecliptic"] = keep(x, y, ok)
    # the grid: declination every `step` degrees, right ascension every `hstep` minutes
    span = max(W, H) * deg_px
    step = next((q for q in (0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30) if span / q <= 7), 30)
    cosd = max(0.2, math.cos(math.radians(m["de0"])))
    hstep = next((q for q in (0.5, 1, 2, 5, 10, 15, 20, 30, 60, 120) if span / cosd / (q / 4.0) <= 7), 120)
    de_lo, de_hi = m["de0"] - reach, m["de0"] + reach
    for de in np.arange(math.floor(de_lo / step) * step, de_hi + step, step):
        if abs(de) >= 89.9:
            continue
        ras = m["ra0"] + np.linspace(-reach / cosd, reach / cosd, 241)
        x, y, ok = _ex._sky_xy(ctx, ras % 360.0, np.full(len(ras), float(de)))
        pts = keep(x, y, ok)
        if len(pts) > 1:
            out["grid"].append(dict(k="dec", v=round(float(de), 2), pts=pts))
    ra_step = hstep / 4.0
    for ra in np.arange(math.floor((m["ra0"] - reach / cosd) / ra_step) * ra_step, m["ra0"] + reach / cosd + ra_step, ra_step):
        des = np.linspace(max(-89.0, de_lo), min(89.0, de_hi), 241)
        x, y, ok = _ex._sky_xy(ctx, np.full(len(des), float(ra) % 360.0), des)
        pts = keep(x, y, ok)
        if len(pts) > 1:
            out["grid"].append(dict(k="ra", v=round(float(ra) % 360.0, 3), pts=pts))
    # the constellation figures
    r1, d1, r2, d2 = _sv.constellation_segments()
    if len(r1):
        xa, ya, oka = _ex._sky_xy(ctx, r1, d1)
        xb, yb, okb = _ex._sky_xy(ctx, r2, d2)
        sel = oka & okb & (np.maximum(xa, xb) > -0.2 * W) & (np.minimum(xa, xb) < 1.2 * W) & (np.maximum(ya, yb) > -0.2 * H) & (np.minimum(ya, yb) < 1.2 * H)
        out["const"] = [[round(float(xa[i]), 1), round(float(ya[i]), 1), round(float(xb[i]), 1), round(float(yb[i]), 1)] for i in np.nonzero(sel)[0]]
    out.update(dec_step=step, ra_step_min=hstep)
    return out


def _stars(wd, D, rep):
    sj = _load(os.path.join(wd, "stars.json"), {}) or {}
    cat = sj.get("catalogue") or {}
    shape = sj.get("shape") or [rep.get("H"), rep.get("W")]
    moon = sj.get("moon") or [None, None, None]
    lst = []
    for s in sj.get("stars") or []:
        c = s.get("catalogue")
        if s.get("class") != "star" or not c:
            continue
        nm = (c.get("name") or "").strip() or c.get("label") or "star"
        ids = [v for v in ((f"HR {c['hr']}" if c.get("hr") else ""), (f"HD {c['hd']}" if c.get("hd") else ""),
                           (f"SAO {c['sao']}" if c.get("sao") else ""), (f"HIP {c['hip']}" if c.get("hip") else "")) if v]
        lst.append(dict(x=float(s["x"]), y=float(s["y"]), name=nm, ids=[i for i in ids if i != nm],
                        mag=round(float(c["mag"]), 2), r_moon=float(s.get("r") or 0.0),
                        snr=float(s.get("flux_snr") or s.get("z") or 0.0), resid_px=c.get("resid_px")))
    if not lst:
        return {"why": "no stars were matched to the catalogue in this run", "found": int(sj.get("n_star") or 0)}
    asp = cat.get("arcsec_per_px")
    for s in lst:
        if asp and moon[2]:
            s["sep_deg"] = s["r_moon"] * float(moon[2]) * float(asp) / 3600.0
    lst.sort(key=lambda s: s["mag"])
    comets = []
    try:                                   # confirmed comets (comets.py)
        from . import comets as _cm
        comets = [dict(x=float(c["x"]), y=float(c["y"]), name=str(c.get("name") or ""),
                       sep_deg=c.get("sep_deg"), r_moon=float(c.get("r") or 0.0)) for c in _cm.confirmed(wd)]
    except Exception:
        comets = []
    planets = []
    try:                                   # planets with a signal at their place (planets.py)
        from . import planets as _pl
        planets = [dict(x=p["x"], y=p["y"], name=p["name"], mag=p["mag"], sep_deg=p["sep_deg"], r_moon=p["r"],
                        snr=p.get("z")) for p in _pl.in_frame(wd)]
    except Exception:
        planets = []
    # THE TEN BRIGHTEST, NOT ALL (2026-11-28): a wide-field stack matched 110
    # stars, and 110 rings with their names covered the picture and each
    # other. The card shows the brightest STAR_CARD_N with the comets and
    # planets; how many were matched in all is said in its text.
    n_all, faintest = len(lst), max(s["mag"] for s in lst)
    lst = lst[:STAR_CARD_N]
    try:
        lines_ = _sky_lines_px(sj, cat, _load(os.path.join(wd, "geometry.json"), {}) or {}, float(shape[1]), float(shape[0]))
    except Exception:
        lines_ = None
    return dict(sky_lines=lines_, stars=lst, n_stars=n_all, comets=comets, planets=planets,
                W=float(shape[1]), H=float(shape[0]),
                arcsec_per_px=asp, fov_deg=cat.get("fov_deg"), north_cw=cat.get("north_deg_cw_from_up"),
                zenith_cw=cat.get("zenith_deg_cw_from_up"), faintest=faintest,
                source="measured: found in the stack and matched to the star catalogue")


def _scales(D, rep, stars, ecl):
    sz = D.get("sizes")
    if not sz:
        return {"why": "needs the Sun's size from the run (the Moon's track and the eclipse at the site)"}
    km = float(sz["km_per_px"])
    out = dict(km_per_px=km, sun_px=2 * float(sz["Rs_px"]), moon_px=2 * float(sz["Rm_px"]),
               ratio=float(sz["Rm_px"]) / float(sz["Rs_px"]), earth_px=2 * R_EARTH_KM / km,
               W=rep.get("W"), H=rep.get("H"))
    sun_am = D.get("sun_arcmin")
    if sun_am:
        out["sun_arcmin"] = float(sun_am)
        out["arcsec_per_px"] = float(sun_am) * 60.0 / out["sun_px"]
        out["arcsec_from"] = "the Sun's size in the picture and in the sky"
        sd = math.radians(sun_am / 120.0)
        out["sun_km"] = R_SUN_KM / math.sin(sd)
        out["light_min"] = out["sun_km"] / 299792.458 / 60.0
        out["moon_km"] = R_MOON_KM / math.sin(sd * out["ratio"])
    if isinstance(stars, dict) and stars.get("arcsec_per_px"):
        out["arcsec_per_px_stars"] = float(stars["arcsec_per_px"])
    asp = out.get("arcsec_per_px")
    if asp and out.get("W"):
        out["fov_deg"] = [out["W"] * asp / 3600.0, out["H"] * asp / 3600.0]
        out["fov_suns"] = out["W"] / out["sun_px"]
    pr = D.get("proms") or []
    if pr:
        top = max(pr, key=lambda p: p["top_km"])
        out["tallest_km"] = float(top["top_km"])
    out["source"] = "measured in the picture; distances computed from the sizes in the sky"
    return out


def _polar(wd, D, q=8):
    """The linear corona brightness round the Sun: (radii in Sun radii, image
    angles in degrees, brightness [radius, angle]) from the merge's luminance,
    reduced q times. None when the run has no such file."""
    key = ("polar", wd, os.path.getmtime(os.path.join(wd, "report.json")))
    if key in _CACHE:
        return _CACHE[key]
    fp = os.path.join(wd, "corona_lum.npy")
    g = D.get("geom")
    if not os.path.exists(fp) or not g:
        return None
    L = np.load(fp, mmap_mode="r")
    Hq, Wq = L.shape[0] // q, L.shape[1] // q
    A = np.zeros((Hq, Wq), np.float32)
    for i in range(q):                                   # the mean of q x q, a row offset at a time
        A += np.asarray(L[i:Hq * q:q, :Wq * q], np.float32).reshape(Hq, Wq, q).mean(2)
    A /= q
    cy, cx, R = g["S"][0] / q, g["S"][1] / q, g["Rs"] / q
    ang = np.arange(0.0, 360.0, 1.0)
    rad = np.arange(1.04, 4.6, 0.01)
    a_ = np.radians(ang)[None, :]
    r_ = rad[:, None] * R
    Py, Px = cy - r_ * np.cos(a_), cx + r_ * np.sin(a_)
    ins = (Py > 1) & (Py < Hq - 2) & (Px > 1) & (Px < Wq - 2)
    P = ndimage.map_coordinates(A, [np.clip(Py, 0, Hq - 1), np.clip(Px, 0, Wq - 1)], order=1)
    P[~ins] = np.nan
    yy, xx = np.mgrid[0:Hq, 0:Wq]
    far = np.hypot(yy - cy, xx - cx) / R > 3.8
    sky = float(np.percentile(A[far], 2)) if far.sum() > 500 else 0.0
    res = (rad, ang, P, sky)
    _CACHE.clear()
    _CACHE[key] = res
    return res


def _light(wd, D, rep):
    tiers = [dict(sec=float(t["sec"]), n=int(t.get("n") or 0)) for t in (rep.get("tiers") or []) if t.get("sec")]
    if not tiers:
        return {"why": "no exposure steps in the run's report"}
    tiers.sort(key=lambda t: t["sec"])
    run = D.get("run") or {}
    out = dict(tiers=tiers, total_s=float(sum(t["sec"] * t["n"] for t in tiers)),
               n_frames=int(sum(t["n"] for t in tiers)),
               stops=math.log2(tiers[-1]["sec"] / tiers[0]["sec"]) if tiers[-1]["sec"] > tiers[0]["sec"] else 0.0,
               range_ev=rep.get("hdr_range_ev"), iso=run.get("iso"), f_number=run.get("f_number"),
               span_s=run.get("span_s"), n_short=run.get("n_short"),
               source="measured: your frames and the merged, linear picture")
    try:
        pl = _polar(wd, D)
    except Exception:
        pl = None
    if pl is not None:
        rad, ang, P, sky = pl
        with np.errstate(all="ignore"):
            full = np.isfinite(P).mean(1) > 0.97
            med = np.nanmedian(P, axis=1)
        rr, vv = [], []
        for r0 in np.arange(1.06, 4.41, 0.04):
            i = int(round((r0 - rad[0]) / 0.01))
            if i < len(rad) and full[i] and med[i] > 0:
                rr.append(round(float(r0), 2)); vv.append(float(med[i]))
        if len(rr) > 8:
            # THE SKY TAKEN OFF (audit 2026-11-24): the median round the Sun is
            # corona and sky together, and with the Sun 7 deg high the sky was
            # 65 % of it at 3 radii -- "127x fainter at 3 radii" described the
            # sky. The sky: the darkest 2 % of the frame beyond 3.8 radii
            # (_polar). Fall-offs only where the corona is at least as bright as
            # that sky (median >= 2 x sky); the curve is drawn with the sky
            # level, and the corona alone up to there.
            ref = float(np.interp(1.1, rr, vv))
            out["radial"] = dict(r=rr, v=[v / ref for v in vv])
            sk = float(sky) if sky and 0 < sky < 0.5 * ref else 0.0
            out["sky_rel"] = sk / ref if sk else None
            cr, cv = [], []
            for r_, v_ in zip(rr, vv):
                if v_ < 2.0 * sk:
                    break
                cr.append(r_); cv.append((v_ - sk) / (ref - sk))
            if sk and len(cr) > 4:
                out["corona"] = dict(r=cr, v=cv)
                out["corona_rmax"] = cr[-1]
            for rq in (1.5, 2.0, 3.0):
                if cr and cr[0] <= rq <= cr[-1]:
                    out[f"fall_{str(rq).replace('.', '_')}"] = 1.0 / float(np.interp(rq, cr, cv))
    return out


def _moon(wd, rep):
    mj = _load(os.path.join(wd, "moon_layer.json"), {}) or {}
    ck = mj.get("maria_check") or ((rep.get("earthshine") or {}).get("check"))
    if not mj or not os.path.exists(os.path.join(wd, "moon_layer.npy")):
        return {"why": "this run built no Moon layer (it needs long frames with the dark Moon in them)"}
    out = dict(frames=mj.get("frames"), exposures=mj.get("exposures"), psf_alpha=mj.get("psf_alpha"),
               structure_rel=mj.get("structure_rel"), halves=mj.get("maria_agreement"),
               half_frames=mj.get("half_frames"), share=mj.get("maria_share"),
               # the longest exposure step, left out of the Moon stack (moonlayer.py) when it is
               # longer than every exposure used
               left_out=(lambda ts, ex: (max(ts) if ts and ex and max(ts) > max(ex) + 1e-9 else None))(
                   [float(t["sec"]) for t in rep.get("tiers") or [] if t.get("sec")], mj.get("exposures") or []),
               source="measured: the long frames stacked on the Moon; compared with the map of the real Moon")
    # THE LAYER THE PICTURE USES (2026-11-24, a 2024 test set): all frames
    # together did not match the real Moon (0.35, rejected), the first half of
    # them did (0.60, confirmed), and "Force earthshine" was on -- the picture
    # showed the confirmed half, the card the rejected whole (noise). The card
    # now shows the forced layer and its check when the picture uses it.
    used = _moon_used(wd, mj)
    out["forced"] = used["forced"]
    if used["forced"]:
        ck = used["check"] or ck
        out["forced_source"] = used["source"]
        out["all_frames_check"] = mj.get("maria_check")
    if ck:
        from . import lunarcheck as LCK
        out["check"] = dict(ck)
        out["n_drawings"] = 2 * len(LCK.LIBRATION) ** 2 * (360 // LCK.STEP_DEG)
        out["n_random"] = LCK.N_RANDOM
    return out


def _shape(wd, folder, D):
    """Isophotes of the corona and the flattening (Ludendorff) index."""
    try:
        from . import polarmap as PM
        o = PM.orientation(wd, folder, north="solar")
    except Exception as e:
        return {"why": f"the direction of solar north is not known ({e})"}
    if o.get("origin") != "solar":
        return {"why": "needs the direction of the Sun's north pole in your picture, which comes from the star match"}
    pl = _polar(wd, D)
    if pl is None:
        return {"why": "the run has no linear brightness of the corona"}
    rad, ang, P0, sky = pl
    g = D["geom"]
    P = P0 - sky
    ok = np.isfinite(P)
    P = ndimage.uniform_filter1d(np.nan_to_num(P, nan=0.0), 7, axis=1, mode="wrap")
    P = ndimage.uniform_filter1d(P, 3, axis=0, mode="nearest")
    P[~ok] = np.nan
    pa = np.array([(o["sgn"] * (o["zero_cw"] - a)) % 360.0 for a in ang])      # solar position angle

    def iso(level):
        out = np.full(len(ang), np.nan)
        for j in range(len(ang)):
            col = P[:, j]
            fin = np.isfinite(col)
            if not fin[:25].any():
                continue
            i0 = int(np.nanargmax(np.where(fin, col, -np.inf)[:25]))      # the brightest point just off the limb
            below = np.flatnonzero(fin & (col < level) & (np.arange(len(col)) > i0))
            if len(below) == 0 or col[i0] < level:
                continue
            i = below[0]
            if not np.isfinite(col[i - 1]):
                continue
            t = (col[i - 1] - level) / (col[i - 1] - col[i] + 1e-30)
            out[j] = rad[i - 1] + t * 0.01
        return out

    def mean_at(rk, centres):
        v = []
        for c in centres:
            for d_ in (-22.5, 0.0, 22.5):
                v.append(rk[int(np.argmin(np.abs((pa - (c + d_) + 180.0) % 360.0 - 180.0)))])
        return float(np.mean(v)) if np.isfinite(v).all() else float("nan")
    rows, curves = [], []
    with np.errstate(all="ignore"):
        for r0 in np.arange(1.10, 3.21, 0.05):
            lv = float(np.nanmedian(P[int(round((r0 - rad[0]) / 0.01))]))
            if not np.isfinite(lv) or lv <= 0:
                continue
            rk = iso(lv)
            req, rpol = mean_at(rk, (90.0, 270.0)), mean_at(rk, (0.0, 180.0))
            if np.isfinite(req) and np.isfinite(rpol) and rpol > 0:
                rows.append([round(float(r0), 2), req, rpol, req / rpol - 1.0])
                curves.append((round(float(r0), 2), rk))
    if len(rows) < 6:
        return {"why": "the isophotes do not close round the Sun in this picture (clouds, or the frame cuts the corona)"}
    R = np.array(rows)
    ipk = int(np.argmax(R[:, 3]))
    m = np.arange(len(R)) <= max(ipk, 2)
    b, a = np.polyfit(R[m, 1] - 1.0, R[m, 3], 1)
    # how much the reading at two radii moves with the choice of the inner isophotes
    alt = []
    for k in (-1, 0, 1, 2):
        mk = np.arange(len(R)) <= max(ipk + k, 2)
        if mk.sum() >= 3:
            bb, aa = np.polyfit(R[mk, 1] - 1.0, R[mk, 3], 1)
            alt.append(float(aa + bb))
    out = dict(rows=[[float(v) for v in r] for r in rows], classic=float(a + b), a=float(a), b=float(b),
               fit_to=float(R[m, 1].max()), peak=[float(R[ipk, 1]), float(R[ipk, 3])],
               classic_range=[min(alt), max(alt)],
               at2=(float(np.interp(2.0, R[:, 1], R[:, 3])) if R[0, 1] <= 2.0 <= R[-1, 1] else None),
               spread=FLATTENING_SPREAD,
               published=[[d, _year(d), v] for d, v in PUBLISHED_FLATTENING],
               others=[[d, _year(d), v, e, src] for d, v, e, src in LATER_FLATTENING],
               cycle_min=[y + (mth - 0.5) / 12.0 for y, mth in CYCLE_MIN],
               cycle_max=[y + (mth - 0.5) / 12.0 for y, mth in CYCLE_MAX],
               year=(_year(D["date"]) if D.get("date") else None),
               source="measured: lines of equal brightness in the merged, linear picture; "
                      "published values: Pishkalo (2022), Solar Physics 297:40, Pangestu et al. (2024), Solar Physics 299:58, "
                      "Penn et al. (2026), ApJL 1006:L25; method: Dani et al. (2016), "
                      "J. Phys.: Conf. Ser. 771, 012005; cycle dates: SILSO, Royal Observatory of Belgium")
    own = next((v for d, v in PUBLISHED_FLATTENING if d == D.get("date")), None)
    if own is None:
        own = next((v for d, v, _e, _s in LATER_FLATTENING if d == D.get("date")), None)
    if own is not None:
        out["published_own"] = own
    # a few isophotes for the picture, as fractions of the frame
    W_, H_ = float(D["frame"][0]), float(D["frame"][1])
    pick = []
    for want in (1.2, 1.4, 1.7, 2.0, 2.4, 2.8, 3.2):
        c = min(curves, key=lambda c: abs(c[0] - want))
        if abs(c[0] - want) < 0.03 and np.isfinite(c[1]).mean() > 0.9:
            rk = c[1]
            pts = []
            for a_img, r in zip(ang, rk):
                if np.isfinite(r):
                    t = math.radians(a_img)
                    pts.append([(g["S"][1] + r * g["Rs"] * math.sin(t)) / W_, (g["S"][0] - r * g["Rs"] * math.cos(t)) / H_])
            pick.append(dict(r=c[0], pts=pts))
    out["isophotes"] = pick
    # the solar axis and equator in the picture (image angles, clockwise from up)
    out["north_cw"] = float(o["zero_cw"] % 360.0)
    out["east_cw"] = float((o["zero_cw"] - o["sgn"] * 90.0) % 360.0)
    out["sun"] = [g["S"][1] / W_, g["S"][0] / H_, g["Rs"] / W_, g["Rs"] / H_]
    return out


# HOW RADIAL IS YOUR CORONA? (2026-11-25). The direction of the fine
# structure, measured where it stands above the noise while the Directional
# contrast layer is built (detail.THREAD_DIR_FILE), as its tilt from the
# radial direction about the Sun's centre. Shown in ring sectors of
# RAD_SECTOR_DEG x RAD_RING_R (the chart's own cells wrapped round the Sun;
# chosen over square cells and a smooth map), and by solar latitude and
# distance when solar north is known. A cell counts when RAD_CELL_SHARE of it
# is measured. Published reference: The Astrophysical Journal 895:123 (2020),
# 14 eclipses 2001-2019: tilted 10 deg or more out to 3 R, radial by ~4 R;
# near minimum two lobes of 15-60 deg at 15-75 deg latitude.
RAD_SECTOR_DEG = 7.5
RAD_RING_R = 0.1
RAD_R0 = 1.05
RAD_CELL_SHARE = 0.4
RAD_RADIAL_DEG = 10.0
RAD_ZONES = ((1.05, 1.5), (1.5, 2.0), (2.0, 3.0), (3.0, 4.0))


def _radial(wd, folder, D):
    p = os.path.join(wd, "thread_dir.npz")
    if not os.path.exists(p):
        return {"why": "needs the direction map that is made with the Directional contrast layer: "
                       "open the set again (the layer is built from the cached corona) or run it again"}
    g = D.get("geom")
    if not g:
        return {"why": "the run has no geometry of the Sun"}
    z = np.load(p)
    th = z["theta"].astype(np.float32)
    k = float(z["scale"])
    Sy, Sx = float(g["S"][0]), float(g["S"][1])
    Rs = float(g["Rs"])
    Hh, Wh = th.shape
    Y = (np.arange(Hh, dtype=np.float32)[:, None] + 0.5) * k - 0.5 - Sy
    X = (np.arange(Wh, dtype=np.float32)[None, :] + 0.5) * k - 0.5 - Sx
    r = np.sqrt(X * X + Y * Y) / Rs
    ok = np.isfinite(th)
    if ok.sum() < 500:
        return {"why": "too little fine structure stands above the noise in this picture to read its direction"}
    tilt = np.degrees(np.abs((th - np.arctan2(Y, X) + np.pi / 2) % np.pi - np.pi / 2))
    cw = np.degrees(np.arctan2(X, -Y)) % 360.0                    # image angle, clockwise from up
    try:
        from . import polarmap as PM
        o = PM.orientation(wd, folder, north="solar")
    except Exception:
        o = dict(zero_cw=0.0, sgn=1, origin="up", p=0.0)
    solar = o.get("origin") == "solar"
    pa = (o["sgn"] * (o["zero_cw"] - cw)) % 360.0                 # from solar north through east (or image up)
    infr = r >= 1.0
    # ring sectors
    rmax = float(np.ceil((np.nanmax(np.where(ok, r, np.nan)) - RAD_R0) / RAD_RING_R)) * RAD_RING_R + RAD_R0
    rmax = min(rmax, 6.0)
    n_s = int(round(360.0 / RAD_SECTOR_DEG))
    n_r = max(1, int(round((rmax - RAD_R0) / RAD_RING_R)))
    ri = np.floor((r - RAD_R0) / RAD_RING_R).astype(np.int32)
    si = np.floor(pa / RAD_SECTOR_DEG).astype(np.int32) % n_s
    inr = infr & (ri >= 0) & (ri < n_r)
    cid = ri * n_s + si
    n_all = np.bincount(cid[inr], minlength=n_r * n_s)
    m = inr & ok
    n_ok = np.bincount(cid[m], minlength=n_r * n_s)
    s_ok = np.bincount(cid[m], weights=tilt[m], minlength=n_r * n_s)
    good = (n_ok >= RAD_CELL_SHARE * np.maximum(n_all, 1)) & (n_ok >= 4)
    cells = np.where(good, s_ok / np.maximum(n_ok, 1), np.nan).reshape(n_r, n_s)
    # a cell with no measured neighbour (rings +-1, sectors +-1, round the circle) is residue, not structure
    fin = np.isfinite(cells)
    nb = np.zeros_like(fin, dtype=np.int32)
    for dj in (-1, 0, 1):
        for dk in (-1, 0, 1):
            if dj == 0 and dk == 0:
                continue
            sh = np.roll(fin, dk, axis=1)
            if dj:
                sh = np.roll(sh, dj, axis=0)
                if dj > 0:
                    sh[:dj] = False
                else:
                    sh[dj:] = False
            nb += sh
    cells[fin & (nb == 0)] = np.nan
    out = dict(n_sector=n_s, r0=RAD_R0, dr=RAD_RING_R, n_ring=n_r,
               cells=[[None if not np.isfinite(v) else round(float(v), 1) for v in row] for row in cells],
               zero_cw=float(o["zero_cw"] % 360.0), sgn=int(o["sgn"]), solar=bool(solar),
               p_angle=(round(float(o.get("p", 0.0)), 1) if solar else None),
               sun=[Sx / float(D["frame"][0]), Sy / float(D["frame"][1]), Rs / float(D["frame"][0]), Rs / float(D["frame"][1])],
               source="measured: the direction of the fine structure where it stands above the noise "
                      "(line averages in many directions, as for Directional contrast), as its tilt from the radial "
                      "direction about the Sun's centre; latitude in the plane of the sky; published reference: "
                      "The Astrophysical Journal 895:123 (2020)")
    # zones
    zones = []
    for a, b in RAD_ZONES:
        zz = infr & (r > a) & (r < b)
        mm = zz & ok
        share = float(mm.sum()) / max(int(zz.sum()), 1)
        if mm.sum() >= 200 and share >= 0.1:
            zones.append([a, b, round(float(np.median(tilt[mm])), 1), round(share, 2),
                          round(float(np.mean(tilt[mm] > RAD_RADIAL_DEG)), 2)])
    out["zones"] = zones
    # where it turns radial: the first ring from which every measured ring stays below RAD_RADIAL_DEG
    rings = []
    for j in range(n_r):
        a = RAD_R0 + j * RAD_RING_R
        zz = infr & (r >= a) & (r < a + RAD_RING_R)
        mm = zz & ok
        if mm.sum() >= 100 and mm.sum() >= 0.1 * zz.sum():
            rings.append([round(a + RAD_RING_R / 2, 2), float(np.median(tilt[mm]))])
    out["rings"] = [[a, round(v, 1)] for a, v in rings]
    out["measured_to"] = rings[-1][0] if rings else None
    turn = None
    for j in range(len(rings)):
        if all(v < RAD_RADIAL_DEG for _a, v in rings[j:]):
            turn = rings[j][0]
            break
    out["radial_from"] = turn if (turn is not None and turn < (rings[-1][0] if rings else 0)) else None
    # (2026-11-26) the chart beside the map draws these same cells, unrolled: no second grid
    # with its own thresholds, so the two always agree
    return out


def _sky(D, ecl):
    """The sky round the eclipsed Sun at mid-eclipse from the site: planets
    and the brightest stars (skyview.py)."""
    st = D.get("site")
    if not st or not D.get("date") or not isinstance(ecl, dict) or ecl.get("why"):
        return {"why": "needs the observing site and the date (tab 1)"}
    mid = next((c["ut"] for c in ecl.get("contacts") or [] if c["tag"] == "mid"), None)
    if mid is None:
        return {"why": "the time of mid-eclipse at the site is not known"}
    from . import skyview as SV
    from . import starcat as SCAT
    y, m, d = (int(x) for x in str(D["date"])[:10].split("-"))
    JD = SCAT._jd(y, m, d, float(mid))
    out = SV.sky(JD, float(st["lat"]), float(st["lon"]))
    out["total"] = bool(ecl.get("total"))
    out["mid_ut"] = float(mid)
    out["utc_offset"] = ecl.get("utc_offset")
    out["label_mag"] = SV.LABEL_MAG
    out["site"] = {"lat": float(st["lat"]), "lon": float(st["lon"]), "height_m": float(st.get("height_m") or 0.0)}
    out["source"] = ("computed for your site at mid-eclipse: planets from JPL's Keplerian elements for approximate "
                     "positions (good to a few arc minutes), magnitudes after Meeus (Saturn without its rings: "
                     "about), the stars to magnitude 5.5 from the Hipparcos catalogue, the constellation lines drawn for this app "
                     "on the Bright Star Catalogue's positions")
    return out


def _field(wd, D, ecl, mag_max=9.0, half_w=7.0, half_h=4.5):
    """THE STARS ROUND THE ECLIPSED SUN (lab, 2026-11-24), for "The Moon
    crosses the Sun": the catalogue stars (starcat, to V mag_max) near the
    Sun at mid-eclipse, as offsets from the Sun's centre in Sun radii, x to
    the right and y up with the zenith up (gnomonic, the same view as the
    card). The ones the run found in the stack are marked."""
    st = D.get("site")
    if not st or not D.get("date") or not isinstance(ecl, dict) or ecl.get("why"):
        return {"why": "needs the observing site and the date (tab 1)"}
    mid = next((c["ut"] for c in ecl.get("contacts") or [] if c["tag"] == "mid"), None)
    if mid is None:
        return {"why": "the time of mid-eclipse at the site is not known"}
    from . import starcat as SCAT
    from . import skyview as SV
    cat = SCAT.load_catalogue()
    if cat is None:
        return {"why": "no star catalogue"}
    y, m, d = (int(x) for x in str(D["date"])[:10].split("-"))
    JD = SCAT._jd(y, m, d, float(mid))
    lat, lon = float(st["lat"]), float(st["lon"])
    sra, sde = SCAT.sun_j2000(JD)
    sd = 0.26656 / float(np.linalg.norm(SV._helio("Earth", JD)))      # the Sun's radius, deg
    yrs = (JD - 2451545.0) / 365.25
    dec = cat["dec"] + cat["pmdec"].astype(np.float64) * yrs / 3.6e6
    ra = cat["ra"] + cat["pmra"].astype(np.float64) * yrs / 3.6e6 / np.maximum(np.cos(np.radians(cat["dec"])), 1e-6)
    near = (np.abs(dec - sde) < 3.0) & (np.abs(((ra - sra + 180.0) % 360.0) - 180.0) * math.cos(math.radians(sde)) < 3.5) \
        & (cat["mag"] <= mag_max)
    idx = np.nonzero(near)[0]
    if not len(idx):
        return dict(stars=[], sd_deg=sd)
    salt, saz = SCAT.altaz_of_date_j2000(sra, sde, JD, lat, lon)
    alt, az = SCAT.altaz_of_date_j2000(ra[idx], dec[idx], JD, lat, lon)
    alt, az = np.atleast_1d(alt), np.atleast_1d(az)
    R = math.pi / 180.0

    def vec(a_, h_):
        return np.stack([np.cos(h_ * R) * np.sin(a_ * R), np.cos(h_ * R) * np.cos(a_ * R), np.sin(h_ * R)])
    c0 = vec(np.array([saz]), np.array([salt]))[:, 0]
    up = np.array([-math.sin(salt * R) * math.sin(saz * R), -math.sin(salt * R) * math.cos(saz * R), math.cos(salt * R)])
    rt = np.array([math.cos(saz * R), -math.sin(saz * R), 0.0])
    v = vec(az, alt)
    k = c0 @ v
    x = (rt @ v) / k / math.tan(sd * R)
    yv = (up @ v) / k / math.tan(sd * R)
    sj = _load(os.path.join(wd, "stars.json"), {}) or {}
    found = set()
    for s_ in sj.get("stars") or []:
        c_ = s_.get("catalogue") or {}
        if s_.get("class") == "star" and c_:
            found.add(("hip", int(c_.get("hip") or 0)))
            found.add(("hd", int(c_.get("hd") or 0)))
    out = []
    for j, i in enumerate(idx):
        if abs(x[j]) > half_w or abs(yv[j]) > half_h:
            continue
        nm = str(cat["name"][i]).strip() or str(cat["label"][i]).strip() or (f"HD {int(cat['hd'][i])}" if cat["hd"][i] else "")
        hit = (("hip", int(cat["hip"][i])) in found and cat["hip"][i]) or (("hd", int(cat["hd"][i])) in found and cat["hd"][i])
        out.append(dict(x=round(float(x[j]), 3), y=round(float(yv[j]), 3), mag=round(float(cat["mag"][i]), 2),
                        name=nm, found=bool(hit)))
    out.sort(key=lambda q: q["mag"])
    return dict(stars=out, sd_deg=sd, mag_max=mag_max)


def run_stamp(wd):
    """What the cards depend on beyond the run itself: the report, and the
    "Force earthshine" switch (it changes which Moon layer is shown)."""
    st = 0.0
    # ... and the comet answers (comets.py): a comet confirmed or renamed
    # after the run shows in the star card and on the sheet
    for f in ("report.json", "moon_force.json", "comets.json",
              os.path.join(os.path.dirname(os.path.abspath(wd)), "eclipseforge_comets.json")):
        try:
            st = max(st, os.path.getmtime(os.path.join(wd, f)))
        except Exception:
            pass
    return st


def data(wd, folder):
    """Everything the cards show. Kept until the run's report changes."""
    stamp = run_stamp(wd)
    key = ("data", wd, stamp)
    if key in _CACHE:
        return _CACHE[key]
    rep = _load(os.path.join(wd, "report.json"), {}) or {}
    geo = _load(os.path.join(wd, "geometry.json"), {}) or {}
    D = ST.collect(wd, folder)
    D["frame"] = [rep.get("W") or 1, rep.get("H") or 1]
    out = dict(title=dict(kind=D["kind"], date_long=D["title_date"], mid_local=D.get("mid_local")), stamp=stamp)

    def card(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = {"why": f"could not be worked out: {e}"}
    card("eclipse", lambda: _eclipse(D, rep))
    card("place", lambda: _place(D, out["eclipse"]))
    card("stars", lambda: _stars(wd, D, rep))
    card("scales", lambda: _scales(D, rep, out["stars"], out["eclipse"]))
    sc = out["scales"].get("arcsec_per_px_stars") or out["scales"].get("arcsec_per_px")
    card("drift", lambda: _drift(D, rep, geo, sc))
    card("light", lambda: _light(wd, D, rep))
    card("moon", lambda: _moon(wd, rep))
    card("shape", lambda: _shape(wd, folder, D))
    card("radial", lambda: _radial(wd, folder, D))
    card("sky", lambda: _sky(D, out["eclipse"]))
    card("field", lambda: _field(wd, D, out["eclipse"]))
    # prominences along the limb
    pr = D.get("proms") or []
    # ONE CARD FOR THE SUN'S EDGE (2026-11-24): the prominences and what the
    # Moon hid share the unrolled limb; it is shown whenever the limb is
    # there, with or without prominences found
    if D.get("geom") and D.get("coverage") and os.path.exists(os.path.join(wd, "prom_short.npy")):
        lst = sorted(pr, key=lambda p: -p["top_km"])
        cov, o = D["coverage"], D["orient"]
        grid = np.arange(0.0, 360.0, 1.0)
        pimg = np.array([ST._inv_orient(o, a) for a in grid])
        hd = np.interp(pimg, cov["pa_img"], cov["h_draw_km"], period=360.0)
        hb = np.interp(pimg, cov["pa_img"], cov["h_best_km"], period=360.0)
        out["proms"] = dict(items=[dict(i=i, pa_img=p["pa_img"], pa_sky=p["pa_sky"], top_km=p["top_km"],
                                        width_deg=p.get("width_deg"), earths=p["top_km"] / (2 * R_EARTH_KM))
                                   for i, p in enumerate(lst)],
                            known=o["origin"] in ("solar", "celestial"), origin=o["origin"],
                            hmax_km=max(60000.0, max([p["top_km"] for p in pr] or [0]) * 1.15),
                            moon_edge_km=[round(float(v)) for v in hd], lowest_edge_km=[round(float(max(v, 0.0))) for v in hb],
                            source="measured: the short frames' stack round the limb; heights above the Sun's edge")
    else:
        out["proms"] = {"why": D.get("proms_error") or "no prominences were found (it needs a run with the "
                                                      "prominence layer and the Sun's size at the site)"}
    if D.get("geom"):
        g, (W_, H_) = D["geom"], D["frame"]
        out["geom"] = dict(sx=g["S"][1] / W_, sy=g["S"][0] / H_, rs=g["Rs"] / W_, aspect=H_ / float(W_),
                           zenith_cw=(D.get("stars") or {}).get("zenith_cw"))
    out["pictures"] = dict(limb=bool(pr and D.get("coverage") and os.path.exists(os.path.join(wd, "prom_short.npy"))),
                           ladder=True)
    out["run"] = D.get("run")
    _CACHE[key] = out
    _CACHE[("D", wd, stamp)] = D
    return out


def _D(wd, folder):
    d = data(wd, folder)
    return _CACHE.get(("D", wd, d["stamp"])) or ST.collect(wd, folder)


# ---------------------------------------------------------------- the cards' pictures
def _limb(wd, D):
    lb = ST.Limb(wd, D)
    return lb if lb.ok else None


def strip_image(wd, D, ncol=1440, nrow=230):
    """The limb unrolled, the real pixels, without lettering: columns run
    with the sky angle 0..360 (as on the sheet), rows from hmax down to the
    Sun's edge."""
    limb = _limb(wd, D)
    if limb is None:
        raise ValueError("no short-frame stack in this run")
    o, cov = D["orient"], D["coverage"]
    km = D["sizes"]["km_per_px"]
    proms = D.get("proms") or []
    hmax_km = max(60000.0, max([p["top_km"] for p in proms] or [0]) * 1.15)
    pa_img = np.array([ST._inv_orient(o, a) for a in np.linspace(0.0, 360.0, ncol, endpoint=False)])
    st, hs = limb.strip(pa_img, 0.0, hmax_km / km, nrow)
    hb = np.interp(pa_img, cov["pa_img"], np.array(cov["h_best_km"]) / km, period=360.0)
    hd = np.interp(pa_img, cov["pa_img"], np.array(cov["h_draw_km"]) / km, period=360.0)
    img = ST._tone(st, k=7.0, ref=float(np.percentile(st.mean(2), 99.95)))
    img = img * np.clip((hs[:, None] - hb[None, :]) / 1.5, 0, 1)[..., None]
    # hidden behind the Moon in the picture (between the two edges): shown, darker
    img = np.where((hs[:, None] < hd[None, :])[..., None], img * 0.55, img)
    return Image.fromarray((img * 255 + 0.5).astype(np.uint8))


def loupe_image(wd, D, i, size=440):
    """One prominence enlarged, as in the picture (not turned), with the
    Sun's edge dashed and the Earth to scale."""
    limb = _limb(wd, D)
    if limb is None:
        raise ValueError("no short-frame stack in this run")
    lst = sorted(D.get("proms") or [], key=lambda p: -p["top_km"])
    p = lst[int(i)]
    img, z, (py_, px_), hw = limb.loupe(p["pa_img"], p["top_px"], size)
    pn = ST.Pane(size, size)
    pn.im.paste(Image.fromarray((img * 255 + 0.5).astype(np.uint8)).resize((size * ST.SS, size * ST.SS), Image.LANCZOS))
    Sy, Sx = D["geom"]["S"]
    Rs = D["geom"]["Rs"]
    a = math.radians(p["pa_img"])
    rc = Rs + 0.5 * p["top_px"]
    cyl, cxl = Sy - rc * math.cos(a), Sx + rc * math.sin(a)
    px = size / 22.0
    for a0 in np.arange(0.0, 360.0, 0.25):
        pts = []
        for aa in (a0, a0 + 0.14):
            ar = math.radians(aa)
            X_, Y_ = size / 2 + (Sx + Rs * math.sin(ar) - cxl) * z, size / 2 + (Sy - Rs * math.cos(ar) - cyl) * z
            if 2 < X_ < size - 2 and 2 < Y_ < size - 2:
                pts.append((X_, Y_))
        if len(pts) == 2:
            pn.line(pts, ST.GOLD, 1.4)
    km = D["sizes"]["km_per_px"]
    er = R_EARTH_KM / km * z
    # the Earth in the corner away from the Sun
    ex = size / 2 + math.sin(a) * size * 0.30 + math.cos(a) * size * 0.26
    ey = size / 2 - math.cos(a) * size * 0.30 + math.sin(a) * size * 0.26
    ex, ey = min(max(ex, er + px * 3.2), size - er - px * 3.2), min(max(ey, er + px), size - er - px)
    pn.circle(ex, ey, er, fill=(70, 130, 200), outline=(190, 220, 255), w=1.0)
    left = ex > size / 2
    pn.text((ex + (-(er + px * 0.4) if left else (er + px * 0.4)), ey), "Earth", px * 0.8, col=(235, 240, 250),
            anchor=("rm" if left else "lm"))
    return pn.image()


def _disc(layer, cy, cx, R, n):
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float64)
    u = (yy - (n - 1) / 2) / ((n - 1) / 2)
    v = (xx - (n - 1) / 2) / ((n - 1) / 2)
    y0, y1 = int(max(0, cy - R - 4)), int(cy + R + 5)
    x0, x1 = int(max(0, cx - R - 4)), int(cx + R + 5)
    a = ndimage.gaussian_filter(np.asarray(layer[y0:y1, x0:x1], np.float64), max(R / n * 0.7, 0.5))
    return ndimage.map_coordinates(a, [cy - y0 + u * R, cx - x0 + v * R], order=1, mode="nearest"), np.hypot(u, v)


def _moon_used(wd, mj):
    """Which Moon layer the picture uses: the forced one ("Force earthshine"
    on and available: moonlayer.MOON_FORCE_FILE, its own check) or the plain one."""
    fj = _load(os.path.join(wd, "moon_force.json"), {}) or {}
    fo = mj.get("force") or {}
    fp = os.path.join(wd, "moon_layer_forced.npy")
    if fj.get("on") and fo.get("available") and os.path.exists(fp):
        return dict(forced=True, path=fp, check=fo.get("check"), source=fo.get("source"))
    return dict(forced=False, path=os.path.join(wd, "moon_layer.npy"), check=mj.get("maria_check"), source=None)


def moon_images(wd, n=420):
    """(your Moon, the map of the real Moon drawn the same way round), both
    n x n, grey; the Moon as the layer holds it (0.5 = no structure)."""
    from . import lunarcheck as LCK
    geo = _load(os.path.join(wd, "geometry.json"), {}) or {}
    mj = _load(os.path.join(wd, "moon_layer.json"), {}) or {}
    used = _moon_used(wd, mj)
    ck = used["check"] or mj.get("maria_check") or {}
    L = np.load(used["path"], mmap_mode="r")
    d, r = _disc(L, geo["cy"], geo["cx"], geo["R"], n)
    x = d - 0.5
    s = float(np.percentile(np.abs(x[r < 0.9]), 99.0)) or 1.0
    own = np.clip(0.42 + 0.36 * x / s, 0, 1)
    own[r >= 1.0] = 0.0
    own_im = Image.fromarray((own * 255 + 0.5).astype(np.uint8))
    ref_im = None
    if ck:
        A = LCK._load_map()
        lb = ck.get("libration") or [0, 0]
        base = LCK._render(A, n, lb[0], lb[1], bool(ck.get("mirrored")))
        t = ndimage.rotate(base, float(ck.get("pa_deg") or 0.0), reshape=False, order=1, mode="nearest")
        m = r < 0.95
        lo, hi = np.percentile(t[m], 1), np.percentile(t[m], 99)
        ref = np.clip(0.12 + 0.7 * (t - lo) / max(hi - lo, 1e-9), 0, 1)
        ref[r >= 1.0] = 0.0
        ref_im = Image.fromarray((ref * 255 + 0.5).astype(np.uint8))
    return own_im, ref_im


# ONE FRAME AS SHOT FOR "THE MOON CROSSES THE SUN" (lab, 2026-11-24): closer
# to what the eye saw than the finished picture. Chosen among the run's
# exposure steps (one frame each, the sharpest, as the ladder shows them, as
# shot: the data against the sensor's full scale with the sRGB curve): the
# step whose corona between 1.2 and 1.5 Sun radii has a median (brightest
# channel) nearest VISUAL_LEVEL of 255 -- the inner corona bright and just
# burnt at the edge, the outer corona fading out. On the 600 mm set the steps
# measured 1/8 s: 231, 1/5 s: 245, 1/3.2 s: 254 there.
VISUAL_LEVEL = 210.0
_VIS = {}


def visual_frame(wd, folder):
    """{sec, level, levels: [[sec, level]], sx, sy, rs} for the chosen frame
    (sx, sy: the Sun's centre as fractions of the frame's width and height;
    rs: its radius as a fraction of the width), and the frame's path under
    "_path"; or {"why": ...}."""
    key = (wd, run_stamp(wd))
    if key in _VIS:
        return _VIS[key]
    rep = _load(os.path.join(wd, "report.json"), {}) or {}
    geo = _load(os.path.join(wd, "geometry.json"), {}) or {}
    crop = rep.get("autocrop_px") or {}
    Wf = float(rep.get("W") or 0) + float(crop.get("left") or 0) + float(crop.get("right") or 0)
    Hf = float(rep.get("H") or 0) + float(crop.get("top") or 0) + float(crop.get("bottom") or 0)
    if not (Wf > 0 and Hf > 0 and geo.get("R")):
        return {"why": "the run has no geometry of the Sun"}
    levels = []
    for sec, im in ST.frame_tiles(wd, folder, kind="thumb"):
        a = np.asarray(im.convert("RGB"), np.float32).max(-1)
        n = a.shape[0]
        R = n / 6.0                                   # the tiles are cut 3 radii round the Sun
        yy, xx = np.mgrid[:n, :n]
        r = np.hypot(xx - n / 2.0 + 0.5, yy - n / 2.0 + 0.5) / R
        ring = a[(r > 1.2) & (r < 1.5)]
        if ring.size:
            levels.append([float(sec), float(np.median(ring))])
    if not levels:
        return {"why": "none of the frames could be read"}
    sec, lev = min(levels, key=lambda q: (abs(q[1] - VISUAL_LEVEL), q[0]))
    from . import frameselect as _fs
    paths = {}
    for _role, _title, _force, _d, ps in _fs.groups(folder, None, None, None):
        for p_ in ps:
            paths.setdefault(os.path.basename(p_), p_)
    best = next((t.get("best") for t in rep.get("tiers") or [] if t.get("sec") and abs(float(t["sec"]) - sec) < 1e-9), None)
    path = paths.get(str(best or ""))
    if not path:
        return {"why": "the chosen frame is not in the folder"}
    out = dict(sec=sec, level=lev, levels=levels, target=VISUAL_LEVEL,
               sx=(float(geo["cx"]) + float(crop.get("left") or 0)) / Wf,
               sy=(float(geo["cy"]) + float(crop.get("top") or 0)) / Hf,
               rs=float(geo["R"]) / Wf, _path=path)
    if len(_VIS) > 6:
        _VIS.clear()
    _VIS[key] = out
    return out


def image(name, wd, folder, tiles=None):
    """A card's picture by name: "strip", "loupe<i>", "limb", "ladder",
    "moon_own", "moon_map". Returns a PIL image."""
    D = _D(wd, folder)
    if name == "strip":
        return strip_image(wd, D)
    if name.startswith("loupe"):
        return loupe_image(wd, D, int(name[5:] or 0))
    if name == "limb":
        limb = _limb(wd, D)
        if limb is None or "coverage" not in D:
            raise ValueError("no short-frame stack in this run")
        im = ST.panel_limb(D, limb, 1800, 600, px=34)
        return im.crop((0, 100, im.width, im.height))          # the card carries the title
    if name == "ladder":
        if tiles is None:
            tiles = ST.frame_tiles(wd, folder, kind="thumb")
        try:
            contact = ST.contact_tile(wd, D)
        except Exception:
            contact = None
        return ST.panel_ladder(D, tiles, 1800, 473, px=34, contact=contact, head=False,
                               contact_at=ST.contact_side(wd, D) if contact is not None else None)
    if name == "visual":
        v = visual_frame(wd, folder)
        if "why" in v:
            raise ValueError(v["why"])
        from . import frameselect as _fs
        return Image.open(_fs.preview(v["_path"], "big", os.path.join(wd, "framepreviews"), mode="exposed")).convert("RGB")
    if name in ("moon_own", "moon_map"):
        own, ref = moon_images(wd)
        im = own if name == "moon_own" else ref
        if im is None:
            raise ValueError("the run has no comparison with the map")
        return im
    raise ValueError(f"unknown picture {name!r}")
