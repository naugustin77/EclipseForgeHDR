"""STATISTICS (lab, 2026-11-23): the user's own eclipse in figures and plots.

Everything shown here is measured from the run's own data or computed from
the observing site with the eclipse elements, and every figure says which.
Nothing is modelled to fill a gap: a panel whose data is missing is left out
(no site: no Sun/Moon sizes, no km; no star match: angles from the picture's
top, no image scale from the stars).

THE PANELS
  edge      the Sun's edge as a ring: how high above it the drawn Moon hid,
            the lowest any short frame saw (limbcover.py), and every
            prominence with its height above the Sun's edge
  sizes     the Sun and the Moon to scale as at mid-totality, with the Moon's
            measured path from the first to the last frame
  sky       the Sun's height above the horizon and its direction
  timeline  the frames against totality: second contact, mid, third contact
  numbers   a grid of the run's figures

SCALE. The Sun's radius in pixels is the measured Moon radius times the
Sun/Moon size ratio of the eclipse elements at the site (limbcover). The star
match gives a second scale; both are reported when both exist.

OUTPUT. One sheet per format: A4 portrait (2480 x 3508, 300 dpi), story
(1080 x 1920, kept clear of the apps' own lettering), and 4:5 post slides
(1080 x 1350, one panel each, for a carousel). Drawn at three times the size
and reduced, so lines and text are smooth.
"""
from __future__ import annotations
import datetime
import json
import math
import os

import numpy as np
from PIL import Image
from scipy import ndimage

from . import extras as X
from . import limbcover as LC

GOLD = X.GOLD
INK, TEXT, MUTED = X.INK, X.TEXT, X.MUTED
BLUE = (110, 185, 235)
SUNC = (255, 196, 110)
MOONC = (26, 26, 30)
FAINT = (70, 70, 76)
BG = (6, 6, 8)
SS = 3                     # drawn at this many times the size, then reduced
R_SUN_KM = 696000.0


# ---------------------------------------------------------------- data
def _load(p, d=None):
    try:
        return json.load(open(p))
    except Exception:
        return d


def _ts(s):
    return datetime.datetime.strptime(s, "%Y:%m:%d %H:%M:%S")


def find_prominences(wd, cov, min_deg=0.75):
    """Prominences from the prominence layer (prom_light.npy, the
    prominence light alone), around the Sun's centre: position angle (image,
    0 = up, clockwise), width, top height above the Sun's edge (where the
    light falls under 5 % of the prominence's own peak), lowest height seen,
    and a brightness share. [] without the layer."""
    lp = os.path.join(wd, "prom_light.npy")
    meta = _load(os.path.join(wd, "prom_light.json"), {}) or {}
    if not os.path.exists(lp) or not meta.get("box"):
        return []
    y0, _y1, x0, _x1 = meta["box"]
    P = np.load(lp, mmap_mode="r")
    L = np.asarray(P, np.float32) @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    S, Rs = cov["S"], cov["Rs"]
    step = 0.25
    pa = np.arange(0.0, 360.0, step)
    th = np.deg2rad(pa)
    hs = np.arange(0.0, 0.30 * Rs, 0.5)
    rr = Rs + hs[:, None]
    yy = S[0] - rr * np.cos(th)[None, :] - y0
    xx = S[1] + rr * np.sin(th)[None, :] - x0
    Ls = np.clip(ndimage.map_coordinates(L, [yy, xx], order=1, mode="constant", cval=0.0), 0, None)
    col = Ls.max(0)
    pk = float(col.max())
    if pk <= 0:
        return []
    thr = max(0.01 * pk, 5.0 * float(np.median(col)))
    m = col > thr
    # across the 0/360 seam: roll so the seam falls in a gap
    if m[0] and m[-1] and not m.all():
        sh = int(np.argmin(m))
    else:
        sh = 0
    mr = np.roll(m, -sh)
    lab, n = ndimage.label(mr)
    out = []
    tot = float(Ls.sum())
    for i in range(1, n + 1):
        idx = (np.where(lab == i)[0] + sh) % len(pa)
        if len(idx) * step < min_deg:
            continue
        sub = Ls[:, idx]
        p = float(sub.max())
        rows = np.where(sub.max(1) > 0.05 * p)[0]
        if not len(rows):
            continue
        a = np.unwrap(np.deg2rad(pa[idx]))
        mid = float(np.rad2deg(np.average(a, weights=sub.sum(0) + 1e-12)) % 360.0)
        out.append(dict(pa_img=round(mid, 1), width_deg=round(len(idx) * step, 1),
                        top_px=float(hs[rows.max()]), base_px=float(hs[rows.min()]),
                        share=float(sub.sum() / max(tot, 1e-12)),
                        _pa=[float(pa[j]) for j in idx]))
    try:
        _tops_from_red(wd, S, Rs, out, m, pa)
    except Exception:
        pass                         # the 5 % rule stands
    for d in out:
        d.pop("_pa", None)
    out.sort(key=lambda d: -d["share"])
    return out


LOUPE_K = 6.0          # the close-ups' stretch (asinh); was 3
LOUPE_SAT = 3.0        # and their colour, times the picture's ...
LOUPE_CHROMA = 0.30    # ... capped softly: a bright prominence does not go magenta
TOP_Z = 3.0            # the red excess over its neighbours that still counts as prominence
TOP_GAP_PX = 3.0       # a gap this long (stack px) ends the prominence
TOP_MAX_W = 6.0        # deg: a wider prominence has no clean neighbours beside it


def _tops_from_red(wd, S, Rs, proms, mask, pa):
    """THE TOP, CHECKED IN THE SHORT FRAMES (audit 2026-11-24). The 5 % rule
    on the prominence light can run past what the frames show: on the 600 mm
    set two of the ten tallest stood 7 000-10 000 km above any red that
    differs from the corona beside them. Here the red excess R - (G+B)/2 of
    the short-frame stack (prom_short.npy) is followed up the prominence, in
    a window of its own width, against windows of the same width beside it
    that hold no other prominence; the top is the last height where it
    stands TOP_Z scatters above them, followed up from its strongest red
    without a gap longer than TOP_GAP_PX. It only ever lowers the 5 % top. A
    prominence wider than TOP_MAX_W, or without enough clean neighbours,
    keeps the 5 % top."""
    meta = _load(os.path.join(wd, "prom_short.json"), {}) or {}
    fp = os.path.join(wd, "prom_short.npy")
    if not meta.get("box") or not os.path.exists(fp):
        return
    y0, _y1, x0, _x1 = meta["box"]
    A = np.asarray(np.load(fp, mmap_mode="r"), np.float32)
    E = A[..., 0] - 0.5 * (A[..., 1] + A[..., 2])
    step_h = 0.5
    hs = np.arange(0.0, 0.30 * Rs, step_h)
    rr = Rs + hs
    busy = np.zeros(len(pa), bool)
    busy[mask] = True
    busy = ndimage.binary_dilation(busy, iterations=2) if busy.any() else busy
    dpa = float(pa[1] - pa[0])

    def col(a):
        th = math.radians(a)
        return ndimage.map_coordinates(E, [S[0] - rr * math.cos(th) - y0, S[1] + rr * math.sin(th) - x0],
                                       order=1, mode="constant", cval=np.nan)

    def is_busy(a0, a1):
        i0, i1 = int(math.floor(a0 / dpa)), int(math.ceil(a1 / dpa))
        return bool(busy[np.arange(i0, i1 + 1) % len(pa)].any())

    for d in proms:
        w = d["width_deg"]
        if w > TOP_MAX_W or not d.get("_pa"):
            d["top_rule"] = "5 % of the prominence's peak (too wide for the check beside it)"
            continue
        mid = d["pa_img"]
        offs = np.arange(-w / 2, w / 2 + 1e-6, 0.25)
        win = lambda c: np.nanmax(np.array([col(c + o) for o in offs]), 0)
        own = win(mid)
        nb, sides = [], [0, 0]
        for si, sgn in enumerate((-1, 1)):
            for dd in np.arange(1.5, 8.01, 0.5):
                c = mid + sgn * (w + dd)
                if not is_busy(c - w / 2, c + w / 2):
                    nb.append(win(c))
                    sides[si] += 1
        # both sides: the corona's own red changes round the Sun, and one
        # side alone would read that change as the prominence ending
        if min(sides) < 3:
            d["top_rule"] = "5 % of the prominence's peak (no clean corona on both sides to check against)"
            continue
        nb = np.array(nb)
        mu = np.nanmedian(nb, 0)
        sd = 1.4826 * np.nanmedian(np.abs(nb - mu), 0) + 1e-12
        mu = ndimage.uniform_filter1d(mu, 9); sd = ndimage.uniform_filter1d(sd, 9)
        # smoothed over 2.5 px of height: one noisy sample neither ends nor extends it
        z = ndimage.uniform_filter1d(np.nan_to_num((own - mu) / sd, nan=-1.0), 5)
        # the run of red that holds the prominence's strongest red, followed
        # upward across gaps no longer than TOP_GAP_PX
        k = int(np.argmax(z[:max(1, int(d["top_px"] / step_h) + 1)]))
        last, gap = (k if z[k] > TOP_Z else None), 0
        while last is not None and k < len(hs):
            if z[k] > TOP_Z:
                last, gap = k, 0
            else:
                gap += 1
                if gap * step_h > TOP_GAP_PX:
                    break
            k += 1
        d["top_px_5pc"] = d["top_px"]
        if last is None:
            d["top_rule"] = "5 % of the prominence's peak (no red over the corona beside it to follow)"
        elif hs[last] < d["top_px"]:
            d["top_px"] = float(hs[last])
            d["top_rule"] = "red over the corona beside it, in the short frames"
        else:
            d["top_rule"] = "5 % of the prominence's peak (the red reaches at least as high)"


def collect(wd, folder):
    """Every figure the panels draw, with where it came from. JSON-safe."""
    rep = _load(os.path.join(wd, "report.json"), {}) or {}
    geo = _load(os.path.join(wd, "geometry.json"), {}) or {}
    D = dict(have={})
    try:
        ctx = X.context(wd, folder, geo)
    except Exception:
        ctx = None
    site = (ctx or {}).get("site") or {}
    D["date"] = (ctx or {}).get("date") or ""
    D["kind"] = X._eclipse_kind(ctx) if ctx else "Solar eclipse"
    D["title_date"] = X._long_date(D["date"]) if D["date"] else ""
    D["site"] = ({k: site.get(k) for k in ("lat", "lon", "height_m", "utc_offset")}
                 if site.get("lat") is not None else None)
    D["mid_local"] = X._mid_totality_local(ctx) if ctx else None
    # the eclipse at the site (computed from the elements)
    loc = None
    try:
        from . import eclipses as _E
        if site.get("lat") is not None and D["date"] in _E.ECLIPSES:
            loc = _E.local(D["date"], site["lat"], site["lon"], site.get("height_m") or 0.0)
    except Exception:
        loc = None
    if loc and loc.get("total"):
        D["eclipse"] = dict(duration_s=float(loc["duration_s"]), magnitude=float(loc["magnitude"]),
                            sun_alt=float(loc["sun_alt"]))
    if loc and loc.get("obscured") and site.get("lat") is not None:
        try:
            D["skypath"] = sky_path(D["date"], site["lat"], site["lon"], site.get("height_m") or 0.0, loc)
        except Exception as e:
            D["skypath_error"] = str(e)
    try:
        if ctx and ctx.get("JD") is not None:
            from . import polarmap as _pmm
            D["sun_arcmin"] = 2.0 * _pmm.solar_sd_arcsec(ctx["JD"]) / 60.0
    except Exception:
        pass
    # orientation (star match or by hand)
    cat = (ctx or {}).get("cat") or {}
    o = (ctx or {}).get("o") or {"origin": "up", "zero_cw": 0.0, "sgn": 1}
    D["orient"] = dict(origin=o.get("origin", "up"), zero_cw=float(o.get("zero_cw", 0.0)),
                       sgn=int(o.get("sgn", 1)))
    if (ctx or {}).get("solved"):
        # found: the stars found on catalogue stars, as the star card counts
        # them; matches: those of them that fixed the scale and north
        D["stars"] = dict(matches=int(cat.get("matches", 0)), found=sum(1 for s_ in (ctx.get("stars") or []) if not (s_.get("comet") or s_.get("planet"))),
                          arcsec_per_px=cat.get("arcsec_per_px"),
                          sun_alt=cat.get("sun_alt"), sun_az=cat.get("sun_az"),
                          zenith_cw=cat.get("zenith_deg_cw_from_up"),
                          north_cw=cat.get("north_deg_cw_from_up"))
    try:                                   # confirmed comets (comets.py), stack pixels
        from . import comets as _cm
        D["comets"] = [dict(y=float(c["y"]), x=float(c["x"]), name=str(c.get("name") or ""),
                            sep_deg=c.get("sep_deg")) for c in _cm.confirmed(wd)]
    except Exception:
        D["comets"] = []
    try:                                   # planets with a signal at their place (planets.py)
        from . import planets as _pl
        D["planets"] = [dict(y=p["y"], x=p["x"], name=p["name"], mag=p["mag"], sep_deg=p["sep_deg"])
                        for p in _pl.in_frame(wd, folder)]
    except Exception:
        D["planets"] = []
    # the catalogue stars of the picture, brightest first, for a few names on the sheet
    D["bright_stars"] = []
    try:
        _sj = _load(os.path.join(wd, "stars.json"), {}) or {}
        for _s in _sj.get("stars") or []:
            _c = _s.get("catalogue") or {}
            if _s.get("class") == "star" and _c.get("mag") is not None:
                _nm = (_c.get("name") or "").strip() or (_c.get("label") or "").strip()
                if _nm:
                    D["bright_stars"].append(dict(y=float(_s["y"]), x=float(_s["x"]), name=_nm, mag=float(_c["mag"])))
        D["bright_stars"].sort(key=lambda s_: s_["mag"])
    except Exception:
        D["bright_stars"] = []
    # limb coverage, the Sun's size and the Moon's track
    cov = None
    try:
        cov = LC.coverage(wd, folder, step_deg=0.5, which="prominence")
    except Exception as e:
        D["coverage_error"] = str(e)
    if cov is not None:
        km = cov["km_per_px"]
        D["coverage"] = dict(pa_img=[float(a) for a in cov["pa"]],
                             h_draw_km=[float(h * km) for h in cov["h_draw"]],
                             h_best_km=[float(max(h, 0.0) * km) for h in cov["h_best"]],
                             n_frames=len(cov["frames"]))
        md = cov["model"]
        D["geom"] = dict(S=[float(cov["S"][0]), float(cov["S"][1])], Rs=float(cov["Rs"]), Rm=float(cov["Rm"]),
                         draw=[float(v) for v in cov["draw"]])
        D["sizes"] = dict(Rm_px=cov["Rm"], Rs_px=cov["Rs"], ratio=md["rs_rm"], km_per_px=km,
                          offset_rm=md["offset_rm"], rate_pred_px_s=md["rate_rm_s"] * cov["Rm"],
                          rate_meas_px_s=float(np.hypot(*cov["vel"])), vel=[float(v) for v in cov["vel"]],
                          track_rms=cov["track_rms"], t_mid=cov["t_mid"],
                          frames_t=[float(f[1]) for f in cov["frames"]])
        if D.get("stars") and D["stars"].get("arcsec_per_px"):
            D["sizes"]["moon_arcmin_stars"] = 2 * cov["Rm"] * float(D["stars"]["arcsec_per_px"]) / 60.0
        try:
            D["proms"] = find_prominences(wd, cov)
            for p in D["proms"]:
                p["top_km"] = p["top_px"] * km
                p["pa_sky"] = _sky_pa(D["orient"], p["pa_img"])
        except Exception as e:
            D["proms_error"] = str(e)
    # frames against time
    tl = _load(os.path.join(wd, "timeline_exif.json"), {}) or {}
    first = rep.get("shot_first")
    used = set()
    for q in (rep.get("quality") or {}).values():
        used.update(q.get("used") or [])
    ps = _load(os.path.join(wd, "prom_short.json"), {}) or {}
    pused = {it.get("name") for it in ps.get("items", []) if it.get("used", True)}
    frames = []
    if first:
        t0 = _ts(first)
        # frames without a clock time: their tier's time on the Moon track
        ttier = {}
        _tsh = float((rep.get("moon_track") or {}).get("zero_from_first_s") or 0.0)     # onto shot_first's zero
        for sec_, d_ in ((rep.get("moon_track") or {}).get("tiers") or {}).items():
            try:
                ttier[round(float(sec_), 6)] = float(d_["t"]) + _tsh
            except Exception:
                pass
        for nm, v in tl.items():
            if not v.get("sec"):
                continue
            if v.get("ts"):
                t = (_ts(v["ts"]) - t0).total_seconds()
            elif nm in used and round(float(v["sec"]), 6) in ttier:
                t = ttier[round(float(v["sec"]), 6)]
            else:
                continue
            if -600 < t < 900:
                frames.append(dict(t=t, sec=float(v["sec"]),
                                   role="bracket" if nm in used else ("short" if nm in pused else "other")))
    # the contacts on the frames' own zero, the first STACKED frame
    # (contacts.from_first_stacked)
    from . import contacts as _ctm
    ct = _ctm.from_first_stacked(rep)
    # the contact frames: the contact folder and the phases folder (bursts at
    # second and third contact), by their clock time, within a minute of
    # totality. A whole second holds several frames of a burst: spread across it.
    if first and ct.get("c2_s") is not None and ct.get("c3_s") is not None:
        try:
            from .raw import list_raws
            from .timeline import _exif_table
            from .contacts import find_contact_dir
            try:
                from .frameprod import find_phases_dir
            except ImportError:            # a build without the frame products
                def find_phases_dir(folder):
                    return None
            t0 = _ts(first)
            lo, hi = float(ct["c2_s"]) - 60.0, float(ct["c3_s"]) + 60.0
            dirs = []
            for fn_ in (find_contact_dir, find_phases_dir):
                try:
                    d_ = fn_(folder)
                except Exception:
                    d_ = None
                if d_ and d_ not in dirs:
                    dirs.append(d_)
            seen = {}
            for d_ in dirs:
                raws = list_raws(d_, selected=False)
                tab = _exif_table(d_, raws, wd)
                for pth in raws:
                    sec_, ts_ = tab.get(os.path.basename(pth), (None, None))
                    if not ts_:
                        continue
                    try:
                        t = (_ts(ts_) - t0).total_seconds()
                    except Exception:
                        continue
                    if lo <= t <= hi:
                        seen.setdefault(t, []).append(float(sec_ or 0.0))
            if seen:
                names_c = set()
                frames = [f for f in frames if not (f["role"] == "other" and any(abs(f["t"] - t_) < 0.01 for t_ in seen))]
                for t_, secs in seen.items():
                    for i, sec_ in enumerate(secs):
                        frames.append(dict(t=t_ + (i + 0.5) / len(secs), sec=sec_, role="contact"))
                D["contact_frames"] = sum(len(v) for v in seen.values())
        except Exception as e:
            D["contact_error"] = str(e)
    D["timeline"] = dict(frames=frames, c2=ct.get("c2_s"), c3=ct.get("c3_s"), mid=ct.get("mid_s"))
    # the run's figures
    cam = rep.get("camera_info") or {}
    tiers = [float(t["sec"]) for t in (rep.get("tiers") or []) if t.get("sec")]
    D["run"] = dict(camera=cam.get("camera"), lens=cam.get("lens"), focal_mm=cam.get("focal_mm"),
                    f_number=cam.get("f_number"), iso=rep.get("iso"), n_files=rep.get("n_files"),
                    n_used=len(used) or None,
                    n_short=len([n for n in pused if n and not str(n).startswith("tier")]) or None,
                    exp_min=min(tiers) if tiers else None, exp_max=max(tiers) if tiers else None,
                    n_exposures=len(tiers) or None, range_ev=rep.get("hdr_range_ev"),
                    extent_rm=rep.get("corona_extent_R"), stars_found=rep.get("stars_found"),
                    span_s=(rep.get("brackets") or {}).get("span_s"))
    D["have"] = dict(edge="coverage" in D, sizes="sizes" in D,
                     sky=bool(D.get("stars", {}).get("sun_alt") is not None or D.get("eclipse")),
                     timeline=bool(frames), numbers=True)
    return D


def sky_path(date, lat, lon, height_m, loc, n=9):
    """The Sun's place in the sky and the Moon's place on it from first to
    fourth contact, computed from the eclipse elements at the site: a list of
    dicts {ut, alt, az, mx, my (the Moon's centre from the Sun's, in Sun
    radii, x to the right and y up as seen facing the Sun), rm (the Moon's
    radius in Sun radii), tag}. The contacts are in the list by name."""
    from . import eclipses as E
    EL = E.ECLIPSES[date]
    phi = math.radians(lat)
    U = math.atan(0.99664719 * math.tan(phi))
    h = (height_m or 0.0) / 6378140.0
    rsp = 0.99664719 * math.sin(U) + h * math.sin(phi)
    rcp = math.cos(U) + h * math.cos(phi)
    ts = []
    c1, c4 = loc.get("c1_ut"), loc.get("c4_ut")
    if c1 is None or c4 is None:
        return []
    for k in range(n):
        ts.append((c1 + (c4 - c1) * k / (n - 1.0), ""))
    for key, tag in (("c1_ut", "C1"), ("c2_ut", "C2"), ("mid_ut", "mid"), ("c3_ut", "C3"), ("c4_ut", "C4")):
        if loc.get(key) is not None:
            ts = [q for q in ts if q[1] or abs(q[0] - loc[key]) > (c4 - c1) / (n - 1.0) * 0.45]
            ts.append((float(loc[key]), tag))
    out = []
    for ut, tag in sorted(ts):
        t = ut - EL["t0"] + EL["dT"] / 3600.0
        u, v, _a, _b, L1, L2, _z, d, H = E._state(EL, t, rsp, rcp, lon)
        sa = math.sin(phi) * math.sin(d) + math.cos(phi) * math.cos(d) * math.cos(H)
        alt = math.degrees(math.asin(max(-1.0, min(1.0, sa))))
        az = math.degrees(math.atan2(-math.cos(d) * math.sin(H),
                                     math.sin(d) * math.cos(phi) - math.cos(d) * math.cos(H) * math.sin(phi))) % 360.0
        q = math.atan2(math.sin(H), math.tan(phi) * math.cos(d) - math.sin(d) * math.cos(H))
        kk = 2.0 / (L1 - L2)                      # Moon radii per unit
        rs = (L1 + L2) / (L1 - L2)                # the Sun's radius in Moon radii
        th = math.atan2(u, v)                     # position angle of the Moon from the Sun, north through east
        sep = math.hypot(u, v) * kk / rs          # in Sun radii
        out.append(dict(ut=ut, alt=alt, az=az, mx=-sep * math.sin(th - q), my=sep * math.cos(th - q),
                        rm=1.0 / rs, tag=tag))
    return out


def _sky_pa(orient, a_img):
    """Image angle (0 = up, clockwise) -> the diagram's angle: position angle
    from (solar or celestial) north through east when the orientation is
    known, else the image angle itself."""
    if orient.get("origin") in ("solar", "celestial"):
        return float((orient["sgn"] * (orient["zero_cw"] - a_img)) % 360.0)
    return float(a_img % 360.0)


# ---------------------------------------------------------------- drawing
class Pane:
    """A canvas drawn at SS times its size; .image() reduces it."""

    def __init__(self, w, h, bg=BG):
        self.w, self.h = int(w), int(h)
        self.im = Image.new("RGB", (self.w * SS, self.h * SS), bg)
        self.d = X.Draw(self.im)

    def f(self, px, bold=False):
        return X._font(px * SS, bold)

    def serif(self, px):
        return X._serif(px * SS)

    def text(self, xy, t, px, col=TEXT, anchor="la", bold=False, serif=False):
        fo = self.serif(px) if serif else self.f(px, bold)
        self.d.text((xy[0] * SS, xy[1] * SS), t, fill=col, font=fo, anchor=anchor)

    def label(self, xy, t, px, col=MUTED, anchor="la", track=0.16):
        self.d.tracked((xy[0] * SS, xy[1] * SS), t.upper(), fill=col, font=self.f(px, True), anchor=anchor,
                       track=track)

    def tw(self, t, px, bold=False):
        return self.d.textlength(t, font=self.f(px, bold)) / SS

    def line(self, pts, col, w=1.0):
        self.d.line([(x * SS, y * SS) for x, y in pts], fill=col, width=max(1, int(round(w * SS))))

    def circle(self, cx, cy, r, fill=None, outline=None, w=1.0):
        self.d.ellipse([(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS], fill=fill,
                       outline=outline, width=max(1, int(round(w * SS))))

    def poly(self, pts, fill=None, outline=None, w=1.0):
        self.d.polygon([(x * SS, y * SS) for x, y in pts], fill=fill, outline=outline,
                       width=max(1, int(round(w * SS))))

    def rect(self, x0, y0, x1, y1, fill=None, outline=None, w=1.0):
        self.d.rectangle([x0 * SS, y0 * SS, x1 * SS, y1 * SS], fill=fill, outline=outline,
                         width=max(1, int(round(w * SS))))

    def image(self):
        return self.im.resize((self.w, self.h), Image.LANCZOS)


def _mix(a, b, t):
    return tuple(int(round(a[i] * (1 - t) + b[i] * t)) for i in range(3))


def _fmt_km(km):
    if km >= 10000:
        return f"{round(km / 1000.0):.0f} 000 km"
    return f"{round(km / 100.0) * 100:.0f} km"


def _dirv(a_deg):
    """Diagram angle (0 = up, counter-clockwise like the sky with east left)
    -> unit vector (x right, y down)."""
    r = math.radians(a_deg)
    return -math.sin(r), -math.cos(r)


def _figs(pn, cols, x0, y, wid, px):
    """Label over value, in columns; the values shrink to fit their column."""
    cw = wid / len(cols)
    for i, (a, b) in enumerate(cols):
        x = x0 + i * cw
        lp = px * 0.5
        while pn.d.tracked_w(a.upper(), pn.f(lp, True), 0.16) / SS > cw - px * 0.6 and lp > px * 0.3:
            lp *= 0.93
        pn.label((x, y), a, lp)
        f = px * 0.95
        while pn.tw(b, f) > cw - px * 0.6 and f > px * 0.5:
            f *= 0.93
        pn.text((x, y + px * 0.65), b, f, col=INK)


def _caption(pn, w, yb, px, text):
    """A serif caption at the foot, right-aligned, wrapped to the width."""
    f = pn.serif(px * 0.5)
    lines = X._wrap(text, f, (w - px * 2.4) * SS, lambda t, fo: pn.d.textlength(t, font=fo))
    for i, ln in enumerate(reversed(lines)):
        pn.text((w - px * 1.2, yb - i * px * 0.75), ln, px * 0.5, col=MUTED, anchor="rs", serif=True)


def _head(pn, x, y, kicker, title, px, wmax=None):
    pn.label((x, y), kicker, px * 0.62, col=GOLD, track=0.22)
    pn.text((x, y + px * 1.0), title, px, col=INK)
    return y + px * 2.35


def panel_edge(D, w, h, px=None):
    """The Sun's edge as a ring, heights exaggerated (stated on the panel)."""
    px = px or w / 34.0
    pn = Pane(w, h)
    y = _head(pn, px * 1.2, px * 1.0, "The Sun's edge", "What the Moon hid", px)
    cov = D["coverage"]
    o = D["orient"]
    pa = np.array([_sky_pa(o, a) for a in cov["pa_img"]])
    hd = np.array(cov["h_draw_km"]); hb = np.array(cov["h_best_km"])
    proms = D.get("proms") or []
    hmax_km = max(60000.0, max([p["top_km"] for p in proms] or [0]) * 1.08)
    cx, cy = w / 2.0, y + (h - y - px * 1.8) / 2.0
    room = min(w * 0.5 - px * 6.0, (h - y - px * 1.8) / 2.0 - px * 2.4)
    Rd = room * 0.44
    band = room - Rd
    ex = (band / Rd) / (hmax_km / R_SUN_KM)

    def rpt(a, hkm):
        ux, uy = _dirv(a)
        r = Rd + band * min(hkm / hmax_km, 1.0)
        return cx + ux * r, cy + uy * r
    order = np.argsort(pa)
    pa_s, hd_s, hb_s = pa[order], hd[order], hb[order]
    # the Sun
    for k in range(24, 0, -1):
        pn.circle(cx, cy, Rd * (1 + 0.006 * k), fill=_mix(BG, (60, 40, 18), (24 - k) / 24 * 0.5))
    pn.circle(cx, cy, Rd, fill=(52, 34, 14))
    # seen by a frame, hidden in the picture: between the two curves
    ring_out = [rpt(a, v) for a, v in zip(pa_s, hd_s)]
    ring_in = [rpt(a, v) for a, v in zip(pa_s[::-1], hb_s[::-1])]
    pn.poly(ring_out + ring_in, fill=(36, 72, 98))
    # what no frame saw (Sun's edge to the lowest seen)
    pn.poly([rpt(a, 0.0) for a in pa_s] + ring_in, fill=(30, 30, 34))
    pn.line(ring_out + [ring_out[0]], GOLD, 1.6)
    pn.line([rpt(a, v) for a, v in zip(pa_s, hb_s)] + [rpt(pa_s[0], hb_s[0])], BLUE, 1.3)
    pn.circle(cx, cy, Rd, outline=SUNC, w=1.4)
    # height rings
    # the height scale along the emptiest direction (fewest prominences)
    cand = np.arange(0.0, 360.0, 5.0)
    def _crowd(a):
        return sum(math.exp(-(((a - p["pa_sky"] + 180) % 360 - 180) / 25.0) ** 2) for p in proms) + \
            0.3 * math.exp(-(((a - 0) % 90 if (a % 90) < 45 else 90 - a % 90) / 10.0) ** 2)
    a_sc = float(min(cand, key=_crowd))
    for hk in (20000, 40000, 60000, 80000):
        if hk <= hmax_km:
            pts = [rpt(a, hk) for a in np.arange(0, 361, 2.0)]
            pn.line(pts, FAINT, 0.6)
            px_, py_ = rpt(a_sc, hk)
            pn.circle(px_, py_, px * 0.08, fill=MUTED)
            pn.text((px_ + px * 0.25, py_), f"{hk // 1000} 000 km", px * 0.46, col=MUTED, anchor="lm")
    # direction ticks
    for a, t in ((0, "N"), (90, "E"), (180, "S"), (270, "W")) if o["origin"] in ("solar", "celestial") else \
            ((0, "0°"), (90, "90°"), (180, "180°"), (270, "270°")):
        ux, uy = _dirv(a)
        pn.line([(cx + ux * (room + px * 0.2), cy + uy * (room + px * 0.2)),
                 (cx + ux * (room + px * 0.7), cy + uy * (room + px * 0.7))], MUTED, 1.0)
        pn.text((cx + ux * (room + px * 1.4), cy + uy * (room + px * 1.4)), t, px * 0.7, col=TEXT, anchor="mm")
    # prominences: a tick at the top of each, the largest named
    big = []
    for p in sorted(proms, key=lambda p: -p["share"]):
        if all(abs((p["pa_sky"] - q["pa_sky"] + 180) % 360 - 180) > 16 for q in big) and \
                abs((p["pa_sky"] - a_sc + 180) % 360 - 180) > 12:
            big.append(p)
        if len(big) >= 6:
            break
    for p in proms:
        a = p["pa_sky"]
        x0_, y0_ = rpt(a, 0.0)
        x1_, y1_ = rpt(a, p["top_km"])
        wdt = max(1.2, min(4.0, p["width_deg"] * 0.6))
        pn.line([(x0_, y0_), (x1_, y1_)], (235, 92, 78), wdt)
    for p in big:
        a = p["pa_sky"]
        ux, uy = _dirv(a)
        x1_, y1_ = rpt(a, p["top_km"])
        rl = room + px * 2.9
        tx, ty = cx + ux * rl, cy + uy * rl
        pn.line([(x1_ + ux * px * 0.3, y1_ + uy * px * 0.3), (tx - ux * px * 0.6, ty - uy * px * 0.6)],
                (150, 80, 72), 0.7)
        pn.text((tx, ty), _fmt_km(p["top_km"]), px * 0.56, col=(240, 150, 135), anchor="mm")
    # key
    ky = h - px * 3.6
    kx = px * 1.2
    for col, t in ((GOLD, "edge of the Moon in the picture"), (BLUE, "lowest edge any short frame saw"),
                   ((235, 92, 78), "prominence, to its top")):
        pn.line([(kx, ky), (kx + px * 1.3, ky)], col, 2.0)
        pn.text((kx + px * 1.7, ky), t, px * 0.6, col=TEXT, anchor="lm")
        ky += px * 0.95
    gain = float(np.max(hd - hb)) if len(hd) else 0.0
    note = (f"Heights {ex:.0f}× exaggerated. In blue: seen in a frame, under the Moon in the picture "
            f"(up to {_fmt_km(gain)}).")
    _caption(pn, w, h - px * 0.9, px, note)
    return pn.image()


def panel_sizes(D, w, h, px=None):
    """The Sun and the Moon to scale at mid-totality, the Moon's measured
    path over the frames, and the C2/C3 positions on the same line."""
    px = px or w / 34.0
    pn = Pane(w, h)
    S = D["sizes"]
    y = _head(pn, px * 1.2, px * 1.0, "To scale", "The Sun and the Moon", px)
    Rm, Rs = S["Rm_px"], S["Rs_px"]
    vel = np.array(S["vel"])
    sp = float(np.hypot(*vel)) or 1.0
    u = vel / sp                                      # image (y, x) direction of motion
    # turn the picture into the diagram's frame (north up, east left) when known
    o = D["orient"]
    rot = 0.0
    if o["origin"] in ("solar", "celestial"):
        rot = float(o["zero_cw"])
    sx = 1.0 if o.get("sgn", 1) == 1 or o["origin"] == "up" else -1.0

    def tr(dy, dx):                                     # image offset -> diagram offset
        a = math.radians(-rot)
        X_ = dx * math.cos(a) - dy * math.sin(a)
        Y_ = dx * math.sin(a) + dy * math.cos(a)
        return X_ * sx, Y_
    cx, cy = w / 2.0, y + (h - y - px * 5.0) / 2.0 + px * 0.2
    k = min(w * 0.36, (h - y - px * 5.0) * 0.44) / Rm
    # the Sun
    for kk in range(30, 0, -1):
        pn.circle(cx, cy, Rs * k * (1 + 0.012 * kk), fill=_mix(BG, (120, 70, 20), (30 - kk) / 30 * 0.35))
    pn.circle(cx, cy, Rs * k, fill=SUNC)
    # the Moon at mid-totality, the Sun's edge under it dashed
    pn.circle(cx, cy, Rm * k, fill=MOONC)
    for a0 in np.arange(0, 360, 6.0):
        aa = np.radians(np.linspace(a0, a0 + 3.0, 6))
        pn.line([(cx + Rs * k * math.cos(t_), cy + Rs * k * math.sin(t_)) for t_ in aa], SUNC, 1.0)
    # the Moon at C2 and C3 (on the measured line, the eclipse's own duration)
    dur = (D.get("eclipse") or {}).get("duration_s")
    if dur:
        for sgn_ in (-1, 1):
            dy, dx = u[0] * sp * sgn_ * dur / 2.0, u[1] * sp * sgn_ * dur / 2.0
            X_, Y_ = tr(dy, dx)
            pn.circle(cx + X_ * k, cy + Y_ * k, Rm * k, outline=(150, 150, 160), w=0.7)
    # the measured path: one dot per frame's Moon
    for t in S["frames_t"]:
        dt = t - S["t_mid"]
        X_, Y_ = tr(u[0] * sp * dt, u[1] * sp * dt)
        pn.circle(cx + X_ * k, cy + Y_ * k, px * 0.12, fill=BLUE)
    # arrow of motion through the centre
    X_, Y_ = tr(u[0], u[1])
    nrm = math.hypot(X_, Y_) or 1.0
    X_, Y_ = X_ / nrm, Y_ / nrm
    L_ = Rm * k * 0.45
    pn.line([(cx - X_ * L_, cy - Y_ * L_), (cx + X_ * L_, cy + Y_ * L_)], (200, 200, 210), 1.0)
    hx, hy = cx + X_ * L_, cy + Y_ * L_
    nx, ny = -Y_, X_
    pn.poly([(hx + X_ * px * 0.5, hy + Y_ * px * 0.5), (hx + nx * px * 0.25, hy + ny * px * 0.25),
             (hx - nx * px * 0.25, hy - ny * px * 0.25)], fill=(200, 200, 210))
    # figures
    yy = h - px * 4.4
    pct = (Rm / Rs - 1.0) * 100.0
    cols = [("Moon larger by", f"{pct:.1f} %"),
            ("Moon moved", f"{S['rate_meas_px_s']:.2f} px/s"),
            ("predicted", f"{S['rate_pred_px_s']:.2f} px/s")]
    _figs(pn, cols, px * 1.2, yy, w - px * 2.4, px)
    _caption(pn, w, h - px * 0.9, px, "The Moon at mid-totality over the Sun's edge (dashed), its outline at "
             "second and third contact; dots: the Moon's centre in each frame used.")
    return pn.image()


def panel_sky(D, w, h, px=None):
    """The Sun's height and direction: a horizon with the Sun on its arc."""
    px = px or w / 34.0
    pn = Pane(w, h)
    st = D.get("stars") or {}
    # ONE HEIGHT OF THE SUN EVERYWHERE (audit 2026-11-24): computed for the site
    # at mid-eclipse, as the cards; the star match only without a site and date
    alt, az, src = st.get("sun_alt"), st.get("sun_az"), "star match"
    if D.get("eclipse"):
        alt, src = D["eclipse"]["sun_alt"], "site and time"
        mid = next((q for q in D.get("skypath") or [] if q["tag"] == "mid"), None)
        az = mid["az"] if mid else az
    y = _head(pn, px * 1.2, px * 1.0, "In the sky", f"The Sun {alt:.1f}° high", px)
    cy = h - px * 4.6
    R = min(w * 0.62, cy - y - px * 1.2)
    cx = w / 2.0 + R / 2.0
    # the sky as a quarter circle: horizon to zenith
    for i in range(36, 0, -1):
        t = i / 36.0
        pn.poly([(cx, cy)] + [(cx - R * t * math.cos(math.radians(a)), cy - R * t * math.sin(math.radians(a)))
                              for a in np.arange(0, 90.5, 2)], fill=_mix((16, 26, 46), BG, t ** 0.7))
    pn.line([(cx - R * math.cos(math.radians(a)), cy - R * math.sin(math.radians(a)))
             for a in np.arange(0, 90.5, 1)], FAINT, 0.7)
    pn.line([(cx - R - px * 0.8, cy), (cx + px * 0.8, cy)], (130, 130, 130), 1.0)
    pn.line([(cx, cy), (cx, cy - R - px * 0.3)], FAINT, 0.6)
    pn.text((cx + px * 0.3, cy - R - px * 0.2), "zenith", px * 0.5, col=MUTED, anchor="lm")
    pn.text((cx - R - px * 0.8, cy + px * 0.6), "horizon", px * 0.5, col=MUTED, anchor="la")
    for a in (30, 60):
        ux, uy = -math.cos(math.radians(a)), -math.sin(math.radians(a))
        pn.line([(cx + ux * R, cy + uy * R), (cx + ux * (R + px * 0.4), cy + uy * (R + px * 0.4))], MUTED, 0.8)
        pn.text((cx + ux * (R + px * 1.1), cy + uy * (R + px * 1.1)), f"{a}°", px * 0.5, col=MUTED,
                anchor="mm")
    # the altitude arc from the horizon (the Sun drawn on the left side: its height, not its bearing)
    ang = np.arange(0, alt + 0.01, 0.5)
    pn.line([(cx - R * math.cos(math.radians(a_)), cy - R * math.sin(math.radians(a_))) for a_ in ang], GOLD, 1.6)
    sx_, sy_ = cx - R * math.cos(math.radians(alt)), cy - R * math.sin(math.radians(alt))
    pn.line([(cx, cy), (sx_, sy_)], (120, 100, 70), 0.6)
    pn.circle(sx_, sy_, px * 0.55, fill=MOONC, outline=SUNC, w=1.2)
    pn.text((sx_ + px * 1.0, sy_ - px * 0.2), f"{alt:.1f}°", px * 0.9, col=INK, anchor="ls")
    yy = cy + px * 1.4
    cols = [("Height", f"{alt:.1f}°")]
    if az is not None:
        dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
        cols.append(("Direction", f"{float(az):.0f}° {dirs[int((float(az) + 11.25) // 22.5) % 16]}"))
    if D.get("mid_local"):
        cols.append(("Mid-totality", D["mid_local"]))
    _figs(pn, cols, px * 1.2, yy, w - px * 2.4, px)
    _caption(pn, w, h - px * 0.9, px, f"From the {src}.")
    return pn.image()


def panel_timeline(D, w, h, px=None):
    px = px or w / 34.0
    pn = Pane(w, h)
    T = D["timeline"]
    fr = T["frames"]
    y = _head(pn, px * 1.2, px * 1.0, "Your frames", "Totality, second by second", px) + px * 0.6
    ts = [f["t"] for f in fr] + [v for v in (T.get("c2"), T.get("c3")) if v is not None]
    t0, t1 = min(ts) - 5, max(ts) + 5
    x0, x1 = px * 4.2, w - px * 1.2
    yb, yt = h - px * 2.6, y + px * 0.6
    secs = [f["sec"] for f in fr]
    l0, l1 = math.log10(min(secs)), math.log10(max(secs))
    if l1 - l0 < 1e-3:
        l0, l1 = l0 - 0.5, l1 + 0.5

    def X_(t):
        return x0 + (t - t0) / (t1 - t0) * (x1 - x0)

    def Y_(s):
        return yb - (math.log10(s) - l0) / (l1 - l0) * (yb - yt)
    if T.get("c2") is not None and T.get("c3") is not None:
        pn.rect(X_(T["c2"]), yt - px * 0.3, X_(T["c3"]), yb, fill=(22, 26, 36))
        for k_, lab in (("c2", "C2"), ("c3", "C3")):
            pn.line([(X_(T[k_]), yt - px * 0.3), (X_(T[k_]), yb)], (110, 110, 120), 0.8)
            pn.text((X_(T[k_]), yt - px * 0.5), lab, px * 0.6, col=TEXT, anchor="ms")
        if T.get("mid") is not None:
            pn.line([(X_(T["mid"]), yt), (X_(T["mid"]), yb)], (80, 80, 90), 0.6)
            pn.text((X_(T["mid"]), yt - px * 0.5), "mid", px * 0.55, col=MUTED, anchor="ms")
    lab_e, last = [], None
    for e in sorted(set(secs)):
        if last is None or Y_(last) - Y_(e) > px * 0.75:
            lab_e.append(e); last = e
    for e in lab_e:
        pn.text((x0 - px * 0.5, Y_(e)), X._fmt_s(e), px * 0.48, col=MUTED, anchor="rm")
        pn.line([(x0 - px * 0.25, Y_(e)), (x0, Y_(e))], (90, 90, 90), 0.6)
    pn.line([(x0, yb), (x1, yb)], (110, 110, 110), 0.8)
    for tt in range(int(math.ceil(t0 / 10.0)) * 10, int(t1) + 1, 10):
        pn.line([(X_(tt), yb), (X_(tt), yb + px * 0.25)], (110, 110, 110), 0.8)
        if tt % 20 == 0:
            pn.text((X_(tt), yb + px * 0.9), f"{tt:+d} s" if tt else "0 s", px * 0.5, col=MUTED, anchor="mm")
    col = {"bracket": GOLD, "short": BLUE, "other": (110, 110, 110), "contact": (236, 236, 236)}
    # frames in the same second and exposure side by side, so each one shows
    grp = {}
    for f in fr:
        grp.setdefault((round(f["t"]), f["sec"]), []).append(f)
    for (_t, _s), fs_ in grp.items():
        n_ = len(fs_)
        for i, f in enumerate(sorted(fs_, key=lambda q: q["role"])):
            dx = (i - (n_ - 1) / 2.0) * px * 0.42
            pn.circle(X_(f["t"]) + dx, Y_(f["sec"]), px * 0.18, fill=col[f["role"]])
    ky = h - px * 0.8
    kx = x0
    for r_, t in (("bracket", "in the HDR merge"), ("short", "short frame, prominences"), ("other", "not in the stack")):
        if any(f["role"] == r_ for f in fr):
            pn.circle(kx, ky - px * 0.2, px * 0.18, fill=col[r_])
            pn.text((kx + px * 0.5, ky - px * 0.2), t, px * 0.55, col=TEXT, anchor="lm")
            kx += px * 0.9 + pn.tw(t, px * 0.55) + px * 0.8
    return pn.image()


def _camera_name(c):
    """The camera as people call it: Panasonic writes its EXIF model as a code
    ("DC-S1RM2"); that becomes "Panasonic Lumix S1R II". Others unchanged."""
    import re as _re
    m_ = _re.match(r"^(Panasonic)\s+DC-([A-Z]+\d*[A-Z]?)(M(\d))?([A-Z]?)$", c.strip())
    if not m_:
        # the maker as a company ("NIKON CORPORATION NIKON Z 50") and written
        # twice: the maker once, in ordinary letters, then the model
        w_ = _re.sub(r"(?i)\b(corporation|corp\.?|company|co\.?,?\s*ltd\.?|imaging)\b", " ", c).split()
        if len(w_) >= 2 and w_[0].lower() == w_[1].lower():
            w_ = w_[1:]
        if w_ and w_[0].isupper() and w_[0].isalpha() and len(w_[0]) > 3:
            w_[0] = w_[0].capitalize()
        return " ".join(w_) if w_ else c
    roman = {"2": "II", "3": "III", "4": "IV"}.get(m_.group(4) or "", "")
    return f"{m_.group(1)} Lumix {m_.group(2)}" + (f" {roman}{m_.group(5)}" if roman else (m_.group(5) or ""))


def numbers(D):
    """The figures of the numbers grid: (label, value) pairs, what exists."""
    r = D.get("run") or {}
    out = []
    if r.get("camera"):
        out.append(("Camera", _camera_name(str(r["camera"]))))
    if r.get("focal_mm"):
        out.append(("Lens", f"{float(r['focal_mm']):.0f} mm" + (f"  f/{float(r['f_number']):g}" if r.get("f_number") else "")))
    if r.get("n_files"):
        out.append(("Frames", f"{r['n_files']}" + (f"  + {r['n_short']} short" if r.get("n_short") else "")))
    if r.get("exp_min"):
        out.append(("Exposures", f"{r['n_exposures']}, {X._fmt_s(r['exp_min'])} – {X._fmt_s(r['exp_max'])}"))
    if r.get("range_ev"):
        out.append(("Corona to sky", f"{float(r['range_ev']):.1f} stops"))
    S = D.get("sizes")
    # "CORONA TRACED TO" REMOVED (audit 2026-11-24): the same kind of reach
    # figure as the corona-reach card taken out as not sound
    if S:
        out.append(("Moon larger by", f"{(1.0 / S['ratio'] - 1.0) * 100:.1f} %"))
        out.append(("Moon radius", f"{S['Rm_px']:.0f} px"))
        # as the Scales card writes it: three digits, a thin space for thousands
        _k = float(f"{S['km_per_px']:.3g}")
        out.append(("1 pixel", (f"{_k:,.0f}".replace(",", "\u2009")) + " km on the Sun"))
    st = D.get("stars")
    if st:
        # ONE STAR COUNT (2026-11-28): the sheet said 90 (the stars that fixed
        # the scale) where the card said 110 (all found on catalogue stars)
        out.append(("Stars matched", f"{max(int(st.get('found') or 0), int(st['matches']))}"))
    if D.get("eclipse"):
        e = D["eclipse"]
        m, s = divmod(int(round(e["duration_s"])), 60)
        out.append(("Totality here", f"{m} min {s:02d} s"))
        out.append(("Magnitude", f"{e['magnitude']:.4f}"))
    pr = D.get("proms") or []
    if pr:
        out.append(("Prominences", f"{len(pr)}, highest {_fmt_km(max(p['top_km'] for p in pr))}"))
    return out


NUM_ROW_MIN = 2.1     # a row of the numbers grid, in units of its lettering size


def panel_numbers(D, w, h, px=None, cols=3, title=True):
    px = px or w / 34.0
    pn = Pane(w, h)
    if title:
        y = _head(pn, px * 1.2, px * 1.0, "In numbers", "Your data", px)
    else:
        pn.label((px * 1.2, px * 0.6), "In numbers", px * 0.62, col=GOLD, track=0.22)
        y = px * 1.9
    N = numbers(D)
    rows = int(math.ceil(len(N) / float(cols)))
    # A ROW NEEDS ITS HEIGHT (2026-11-28): squeezed into what was left of a
    # full page, two rows were drawn into each other. Rows that do not fit
    # are left out; the sheet keeps the room for them (sheet, "a4").
    fit = int((h - y - px * 0.4) // (px * NUM_ROW_MIN))
    if rows > fit:
        rows = max(fit, 0)
        N = N[:rows * cols]
    cw = (w - px * 2.4) / cols
    rh = min(px * 2.6, (h - y - px * 0.4) / max(rows, 1))
    for i, (a, b) in enumerate(N):
        c, r_ = i % cols, i // cols
        x, yy = px * 1.2 + c * cw, y + r_ * rh
        pn.line([(x, yy), (x + cw - px * 0.8, yy)], (48, 48, 52), 0.6)
        pn.label((x, yy + px * 0.35), a, px * 0.5)
        val = b
        f = px * 0.9
        while pn.tw(val, f) > cw - px * 1.0 and f > px * 0.5:
            f *= 0.92
        pn.text((x, yy + px * 1.0), val, f, col=INK)
    return pn.image()


def panel_title(D, w, h, px=None, hide_site=False):
    px = px or w / 20.0
    pn = Pane(w, h)
    pn.label((w / 2.0, px * 0.2), D["kind"], px * 0.42, col=GOLD, anchor="ma", track=0.24)
    pn.text((w / 2.0, px * 0.85), D["title_date"] or "Your eclipse", px * 1.15, col=INK, anchor="ma")
    parts = []
    if D.get("mid_local"):
        parts.append(f"mid-totality {D['mid_local']} local time")
    if D.get("eclipse"):
        m, s = divmod(int(round(D["eclipse"]["duration_s"])), 60)
        parts.append(f"{m} min {s:02d} s of totality")
    st = D.get("site")
    if st and not hide_site:
        la, lo = float(st["lat"]), float(st["lon"])
        parts.append(f"{abs(la):.2f}° {'N' if la >= 0 else 'S'}, {abs(lo):.2f}° {'E' if lo >= 0 else 'W'}")
    if parts:
        t = ", ".join(parts)
        t = t[0].upper() + t[1:]
        f = pn.serif(px * 0.48)
        for i, ln in enumerate(X._wrap(t, f, (w - px * 1.0) * SS, lambda a, fo: pn.d.textlength(a, font=fo))):
            pn.text((w / 2.0, px * 2.35 + i * px * 0.62), ln, px * 0.48, col=TEXT, anchor="ma", serif=True)
    return pn.image()


# ================================================================ pictures
# The second pass (2026-11-23): the panels are built on the user's own
# pixels wherever there are any -- the finished picture, the short frames'
# stack round the limb, the Moon layer, the frames themselves -- and the
# drawing only says what they show.
def _tone(a, k=6.0, sat=0.85, ref=None):
    """Linear RGB (already white on the corona) -> display: asinh on the
    brightness, the colour kept, a little less of it in the highlights."""
    a = np.clip(np.asarray(a, np.float32), 0, None)
    L = a.mean(2)
    ref = float(ref if ref else np.percentile(L, 99.9)) or 1.0
    v = np.arcsinh(L / ref * k) / math.asinh(k)
    c = a / np.maximum(L, 1e-9)[..., None]
    c = 1.0 + (c - 1.0) * (sat * (1.0 - 0.45 * np.clip(v, 0, 1)))[..., None]
    rgb = c * v[..., None]
    # a colour brighter than the range is pulled towards its own grey, not cut
    # channel by channel (a cut turns a pink core into a flat magenta patch)
    mx = rgb.max(2)
    g = np.clip(v, 0, 1)
    t = np.where(mx > 1.0, (1.0 - g) / np.maximum(mx - g, 1e-6), 1.0)[..., None]
    return np.clip(g[..., None] + (rgb - g[..., None]) * t, 0, 1)


def _more_colour(rgb, gain, cap):
    """Colour (the departure from grey) times `gain` where it is faint,
    approaching `cap` where it is strong: faint red shows, strong red stays
    the colour it was."""
    g = rgb.mean(2, keepdims=True)
    d = rgb - g
    m = np.abs(d).max(2, keepdims=True)
    f = cap * np.tanh(m * gain / cap) / np.maximum(m, 1e-6)
    f = np.maximum(f, 1.0)                       # never less colour than the picture
    return np.clip(g + d * f, 0, 1)


# THE CLOSE-UPS' COLOUR, WITHOUT THE COLOUR NOISE (2026-11-26). The x3 colour
# of _more_colour was set on a stack that was smooth in colour; the close-ups
# were then drawn from the short frames alone (prom_shortonly, 2026-11-23 to
# 2026-11-26), whose colour noise is about six times as large, and x3 of it turned
# the corona into rainbow speckle (600 mm set: colour 20 levels rms in the
# corona of a close-up, against 7 without the extra colour). Now: the colour is smoothed over LOUPE_CHROMA_SIGMA source px
# (the brightness stays as sharp as it was), and only its red part -- the
# prominences' H-alpha -- is lifted, softly capped as before, and only where
# it stands LOUPE_RED_Z times above the close-up's own colour noise (robust
# spread of the smoothed red over the lit part). Same set, three close-ups:
# 1.6 levels in the corona; the prominences' red 57-66 levels (99.9th
# percentile), against 73-85 with the old x3 and 38-55 without extra colour.
LOUPE_CHROMA_SIGMA = 2.0
LOUPE_MOON_R = (0.988, 0.996)  # the close-ups' Moon edge, in the picture's Moon radii (black inside)
LOUPE_RED_Z = (2.5, 4.5)       # the lift eases in between these multiples of the noise


def _prom_colour(rgb, z, gain, cap):
    """rgb: the close-up after _tone; z: output px per source px."""
    g = rgb.mean(2, keepdims=True)
    d = rgb - g
    ds = np.stack([ndimage.gaussian_filter(d[..., c], LOUPE_CHROMA_SIGMA * z) for c in range(3)], -1)
    u = np.array([2.0, -1.0, -1.0], np.float32) / math.sqrt(6.0)
    es = (ds * u).sum(2, keepdims=True)
    lit = rgb.mean(2, keepdims=True) > 0.08
    if int(lit.sum()) < 100:
        return np.clip(g + ds, 0, 1)
    sig = max(1.4826 * float(np.median(np.abs(es[lit] - np.median(es[lit])))), 1e-4)
    t = np.clip((es - LOUPE_RED_Z[0] * sig) / ((LOUPE_RED_Z[1] - LOUPE_RED_Z[0]) * sig), 0, 1)
    gate = t * t * (3 - 2 * t)
    e = np.maximum(es, 0.0)
    f = np.maximum(cap * np.tanh(e * gain / cap) / np.maximum(e, 1e-6), 1.0)
    return np.clip(g + ds + gate * (f - 1.0) * e * u, 0, 1)


class Limb:
    """The short frames' stack round the limb (prom_short.npy), white on the
    corona, with the geometry to cut loupes and the unrolled strip from it."""

    def __init__(self, wd, D):
        meta = _load(os.path.join(wd, "prom_short.json"), {}) or {}
        self.ok = False
        fp = os.path.join(wd, "prom_short.npy")
        if not os.path.exists(fp) or not meta.get("box") or "geom" not in D:
            return
        self.y0, _y1, self.x0, _x1 = meta["box"]
        A = np.asarray(np.load(fp, mmap_mode="r"), np.float32)
        g = D["geom"]
        cy, cx, R = g["draw"]
        yy = np.arange(A.shape[0], dtype=np.float32)[:, None] + self.y0 - cy
        xx = np.arange(A.shape[1], dtype=np.float32)[None, :] + self.x0 - cx
        rr = np.sqrt(yy * yy + xx * xx) / R
        ring = (rr > 1.08) & (rr < 1.25)
        if ring.sum() < 500:
            return
        wb = np.array([np.median(A[..., c][ring]) for c in range(3)], np.float32)
        self.A = A / np.maximum(wb, 1e-9)[None, None, :]
        # the Moon of the picture stays black (nothing was seen under it by
        # the frames that drew it; the stack's fill there is not a picture)
        self.rr_draw = rr
        self.S, self.Rs, self.Rm = np.array(g["S"]), g["Rs"], g["Rm"]
        self.draw = (cy, cx, R)
        # BACK TO THE MIXED STACK (2026-11-26). From 2026-11-23 the close-ups
        # were drawn from the short frames alone (prom_shortonly), black
        # where none of them saw the corona. On the 600 mm set that left
        # 12-28 % of the close-ups on the west side (#2, #5-#9) black, cut
        # the prominences at the short frames' own Moon, and the short frames
        # alone are about four times as grainy as this stack where both see
        # the corona. prom_short.npy is the short frames where they saw the
        # pixel and the stack where they did not. Its thin residue inside
        # the Moon (a broken line at 0.977 of the picture's Moon radius on
        # the west side) is masked: the Moon stays black.
        t = np.clip((rr - LOUPE_MOON_R[0]) / (LOUPE_MOON_R[1] - LOUPE_MOON_R[0]), 0, 1)
        self.moon = (t * t * (3 - 2 * t)).astype(np.float32)
        self.ok = True

    def loupe(self, pa_img, top_px, size, zoom=None):
        """A square cut centred on a prominence, as in the picture (not
        turned), enlarged; returns the image, the zoom and the centre (y, x)
        in stack pixels."""
        a = math.radians(pa_img)
        rc = self.Rs + 0.5 * top_px + 0.1 * self.Rs * 0.0
        py, px = self.S[0] - rc * math.cos(a), self.S[1] + rc * math.sin(a)
        hw = max(48.0, 0.95 * top_px)
        z = zoom or size / (2.0 * hw)
        hw = size / (2.0 * z)
        ys = (np.arange(size, dtype=np.float32) + 0.5) / z + (py - hw) - self.y0
        xs = (np.arange(size, dtype=np.float32) + 0.5) / z + (px - hw) - self.x0
        Y, Xg = np.meshgrid(ys, xs, indexing="ij")
        src = self.A * self.moon[..., None]
        crop = np.stack([ndimage.map_coordinates(src[..., c], [Y, Xg], order=3, mode="nearest")
                         for c in range(3)], -1)
        L = crop.mean(2)
        # THE FAINT THREAD SHOWS BY ITS COLOUR (2026-11-25): above its bright
        # part a prominence is hardly brighter than the corona, only redder,
        # so more stretch whitens the corona and shows nothing; three times
        # the colour (softly capped, see _more_colour) brings the thread up
        # to the measured top (600 mm set)
        out = _tone(crop, k=LOUPE_K, sat=0.8, ref=float(np.percentile(L, 99.8)) * 1.25)
        return _prom_colour(out, z, LOUPE_SAT, LOUPE_CHROMA), z, (py, px), hw

    def strip(self, pa_img, h0, h1, nrow):
        """Unrolled round the Sun's centre: columns at the image angles
        `pa_img` (deg), rows from height h1 (top) down to h0 (px above the
        Sun's edge)."""
        th = np.deg2rad(np.asarray(pa_img, np.float32))
        hs = np.linspace(h1, h0, nrow, dtype=np.float32)
        rr = self.Rs + hs[:, None]
        Y = self.S[0] - rr * np.cos(th)[None, :] - self.y0
        Xg = self.S[1] + rr * np.sin(th)[None, :] - self.x0
        st = np.stack([ndimage.map_coordinates(self.A[..., c], [Y, Xg], order=1, mode="nearest")
                       for c in range(3)], -1)
        return st, hs


def _paste_round(base, img, cx, cy, r, ring=(232, 232, 232), w=3):
    """img (square PIL) pasted as a disc of radius r at (cx, cy) with a rim."""
    d = int(round(2 * r))
    im = img.resize((d, d), Image.LANCZOS)
    m = Image.new("L", (d * 3, d * 3), 0)
    X.Draw(m).ellipse([0, 0, d * 3 - 1, d * 3 - 1], fill=255)
    m = m.resize((d, d), Image.LANCZOS)
    base.paste(im, (int(round(cx - r)), int(round(cy - r))), m)


def _inv_orient(orient, pa_sky):
    """The diagram's angle back to the image angle (0 = up, clockwise)."""
    if orient.get("origin") in ("solar", "celestial"):
        return float((orient["zero_cw"] - orient["sgn"] * pa_sky) % 360.0)
    return float(pa_sky % 360.0)


def _place_loupes(pas, scx, scy, Rk, lr, w, h, px, safe_top, blocked):
    """Where the round close-ups go: beside the Sun, each as near to its own
    prominence as there is room. A close-up with its two lines of lettering
    never covers the Moon (with a margin), the blocked boxes, the pane's edge
    or another close-up; where no such place exists it is made smaller, and
    left out when even that does not fit. pas: image angles (deg, 0 = up,
    clockwise) in the order of importance. Returns [(x, y, r) or None]."""
    out, boxes = [], []
    keep = Rk * 1.14 + px * 0.5                      # the Moon and the brightest ring round it

    def box(x, y, r):
        hw_ = max(r, px * 5.0)                       # the lettering under it is wider than a small circle
        return (x - hw_, y - r, x + hw_, y + r + px * 2.2)

    def hits(a, b, gap=0.0):
        return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap

    def free(x, y, r):
        b = box(x, y, r)
        if b[0] < px * 0.8 or b[2] > w - px * 0.8 or b[1] < px * 0.8 + safe_top or b[3] > h - px * 0.6:
            return False
        if math.hypot(x - scx, y - scy) < keep + r:            # the circle itself
            return False
        nx, ny = min(max(scx, b[0]), b[2]), min(max(scy, b[1]), b[3])
        if math.hypot(nx - scx, ny - scy) < keep:              # its lettering
            return False
        return not any(hits(b, q) for q in blocked) and not any(hits(b, q, px * 0.5) for q in boxes)

    for pa in pas:
        best = None
        for r in (lr, lr * 0.85, lr * 0.72, lr * 0.6):
            r0 = keep + r + px * 0.4
            for dev in np.arange(0.0, 121.0, 3.0):
                for sg in ((1.0,) if dev == 0 else (1.0, -1.0)):
                    a = math.radians(pa + sg * dev)
                    ux, uy = math.sin(a), -math.cos(a)
                    for dist in np.arange(r0, r0 + 6.0 * Rk, max(4.0, r / 5.0)):
                        x, y = scx + ux * dist, scy + uy * dist
                        if not free(x, y, r):
                            continue
                        cost = (dev / 35.0) ** 2 + ((dist - r0) / max(Rk, 1.0)) ** 2 * 0.6 + 5.0 * (1.0 - r / lr)
                        # the line from the prominence to its close-up must not run over the Moon
                        a0 = math.radians(pa)
                        fx, fy = scx + math.sin(a0) * Rk, scy - math.cos(a0) * Rk
                        vx, vy = x - fx, y - fy
                        t_ = min(1.0, max(0.0, ((scx - fx) * vx + (scy - fy) * vy) / max(vx * vx + vy * vy, 1e-9)))
                        if math.hypot(fx + t_ * vx - scx, fy + t_ * vy - scy) < Rk * 0.97:
                            cost += 25.0
                        if best is None or cost < best[0]:
                            best = (cost, x, y, r)
                        break                                  # further out along this ray only costs more
        if best is None:
            out.append(None)
            continue
        out.append((best[1], best[2], best[3]))
        boxes.append(box(best[1], best[2], best[3]))
    return out


def panel_hero(D, pic, q, w, h, limb=None, px=None, hide_site=False, nloupe=3, safe_top=0):
    """The user's picture with the title on it and a loupe on each of the
    largest prominences. pic: float (H, W, 3) 0..1 at 1/q of the stack."""
    px = px or w / 46.0
    pic8 = Image.fromarray((np.clip(pic, 0, 1) * 255 + 0.5).astype(np.uint8))
    g = D.get("geom")
    geo_cy, geo_cx, geo_R = (g["draw"] if g else (pic.shape[0] * q / 2, pic.shape[1] * q / 2, pic.shape[0] * q / 8))
    # cover the pane, the Sun a little below the middle
    sc = max(w / pic8.width, h / pic8.height)
    big = pic8.resize((int(round(pic8.width * sc)), int(round(pic8.height * sc))), Image.LANCZOS)
    sx, sy = geo_cx / q * sc, geo_cy / q * sc
    ox = int(round(min(max(sx - w * 0.5, 0), big.width - w)))
    oy = int(round(min(max(sy - h * 0.54, 0), big.height - h)))
    base = big.crop((ox, oy, ox + w, oy + h)).convert("RGB")
    k = sc / q                                      # stack px -> pane px

    def P(y, x):
        return x * k - ox, y * k - oy
    scx, scy = P(geo_cy, geo_cx)
    # loupes
    spots = []
    proms = D.get("proms") or []
    if limb is not None and limb.ok and proms:
        chosen = []
        for p in sorted(proms, key=lambda p: -p["share"]):
            if all(abs((p["pa_img"] - c["pa_img"] + 180) % 360 - 180) > 55 for c in chosen):
                chosen.append(p)
            if len(chosen) >= nloupe:
                break
        lr = min(w, h) * 0.118
        Rk = (g["Rm"] if g else geo_R) * k
        # nothing may be laid over these: the title's corner and the scale bar
        # (the title's own width: the widest of its lines, measured)
        _pn = Pane(8, 8)
        _t1 = D["title_date"] or "Your eclipse"
        _t2 = "Mid-totality 00:00:00 local time, 0 min 00 s of totality"
        _tw = max(_pn.tw(_t1, px * 2.3), _pn.tw(_t2, px * 0.72) * 0.95, _pn.tw(D["kind"], px * 0.62) * 1.35)
        blocked = [(0.0, 0.0, min(w * 0.62, px * 1.6 + _tw + px * 1.2), px * 7.6 + safe_top),
                   (w - px * 1.6 - 2 * (g["Rs"] if g else geo_R) * k - px, h - px * 3.6, w, h)]
        placed = _place_loupes([p["pa_img"] for p in chosen], scx, scy, Rk, lr, w, h, px, safe_top, blocked)
        for p, pos in zip(chosen, placed):
            if pos is None:
                continue
            lx, ly, lr_ = pos
            img, z, (py_, px_), hw = limb.loupe(p["pa_img"], p["top_px"], int(lr_ * 2 * 2))
            spots.append(dict(p=p, lx=lx, ly=ly, lr=lr_, img=img, z=z, src=P(py_, px_), hw=hw * k))
    over = Pane(w, h, bg=(0, 0, 0))
    over.im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    over.d = X.Draw(over.im)
    for s_ in spots:
        x0_, y0_ = s_["src"]
        dx, dy = s_["lx"] - x0_, s_["ly"] - y0_
        n_ = math.hypot(dx, dy) or 1.0
        over.circle(x0_, y0_, max(s_["hw"], px * 0.35), outline=(235, 235, 235, 230), w=1.0)
        over.line([(x0_ + dx / n_ * max(s_["hw"], px * 0.35), y0_ + dy / n_ * max(s_["hw"], px * 0.35)),
                   (s_["lx"] - dx / n_ * s_["lr"], s_["ly"] - dy / n_ * s_["lr"])], (235, 235, 235, 200), 0.9)
    base = Image.alpha_composite(base.convert("RGBA"), over.im.resize((w, h), Image.LANCZOS)).convert("RGB")
    km = (D.get("sizes") or {}).get("km_per_px")
    for s_ in spots:
        lim = Image.fromarray((s_["img"] * 255 + 0.5).astype(np.uint8))
        _paste_round(base, lim, s_["lx"], s_["ly"], s_["lr"])
    # lettering over the loupes and the title
    top = Pane(w, h)
    top.im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    top.d = X.Draw(top.im)
    for s_ in spots:
        lx, ly, lr, p = s_["lx"], s_["ly"], s_["lr"], s_["p"]
        top.circle(lx, ly, lr, outline=(240, 240, 240, 255), w=1.6)
        zz = s_["z"] / 2.0                               # loupe px per stack px, on the pane
        # the Sun's edge inside the loupe (computed), dashed
        Sy, Sx = D["geom"]["S"]
        a = math.radians(p["pa_img"])
        rc = D["geom"]["Rs"] + 0.5 * p["top_px"]
        cyl, cxl = Sy - rc * math.cos(a), Sx + rc * math.sin(a)
        Rs_ = D["geom"]["Rs"]
        for a0 in np.arange(0.0, 360.0, 0.5):
            pts = []
            for aa in (a0, a0 + 0.28):
                ar = math.radians(aa)
                qy, qx = Sy - Rs_ * math.cos(ar), Sx + Rs_ * math.sin(ar)
                X_, Y_ = lx + (qx - cxl) * zz, ly + (qy - cyl) * zz
                if math.hypot(X_ - lx, Y_ - ly) < lr - px * 0.15:
                    pts.append((X_, Y_))
            if len(pts) == 2:
                top.line(pts, GOLD + (255,), 1.3)
        if km:
            # the Earth to scale, inside the loupe at its lower edge
            er = 6371.0 / km * zz
            if er > px * 0.12:
                # on the side away from the Sun (clear of the Moon), well inside the rim
                ex_, ey_ = lx + math.sin(a) * lr * 0.50 + math.cos(a) * lr * 0.45, \
                    ly - math.cos(a) * lr * 0.50 + math.sin(a) * lr * 0.45
                top.circle(ex_, ey_, er, fill=(70, 130, 200, 255), outline=(190, 220, 255, 255), w=0.8)
                side = "l" if ex_ > lx else "r"
                top.text((ex_ + (-(er + px * 0.25) if side == "l" else (er + px * 0.25)), ey_), "Earth", px * 0.42,
                         col=(235, 240, 250, 255), anchor=("rm" if side == "l" else "lm"))
            lab = _fmt_km(p["top_km"])
            top.text((lx, ly + lr + px * 0.75), lab + " high", px * 0.72, col=(250, 250, 250, 255), anchor="mm")
            top.text((lx, ly + lr + px * 1.55), f"{p['top_km'] / 12742.0:.1f} Earths, above the Sun's edge (dashed)",
                     px * 0.46, col=(215, 215, 215, 255), anchor="mm", serif=True)
    # title block, top left
    tx, ty = px * 1.6, px * 1.3 + safe_top
    top.label((tx, ty), D["kind"], px * 0.62, col=GOLD + (255,), track=0.24)
    top.text((tx, ty + px * 0.95), D["title_date"] or "Your eclipse", px * 2.3, col=(250, 250, 250, 255))
    parts = []
    if D.get("mid_local"):
        parts.append(f"mid-totality {D['mid_local']} local time")
    if D.get("eclipse"):
        m_, s2 = divmod(int(round(D["eclipse"]["duration_s"])), 60)
        parts.append(f"{m_} min {s2:02d} s of totality")
    st = D.get("site")
    line2 = ""
    if st and not hide_site:
        la, lo = float(st["lat"]), float(st["lon"])
        line2 = f"{abs(la):.2f}° {'N' if la >= 0 else 'S'}, {abs(lo):.2f}° {'E' if lo >= 0 else 'W'}"
    yy = ty + px * 4.0
    if parts:
        t = ", ".join(parts)
        top.text((tx, yy), t[0].upper() + t[1:], px * 0.72, col=(235, 235, 235, 255), serif=True)
        yy += px * 1.0
    if line2:
        top.text((tx, yy), line2, px * 0.72, col=(235, 235, 235, 255), serif=True)
    # WHAT ELSE STANDS IN THE SKY (2026-11-28): a confirmed comet, planets,
    # and a few of the brightest stars, each ringed and named. A name goes on
    # the side away from the Sun first, the other side if that is taken, and
    # never over the title, a loupe with its caption, the scale bar, the
    # inner corona or another name. The comet's name on the Sun's side sat
    # squeezed between its ring and a loupe; the stars had no names at all.
    _sbar = "the Sun's diameter, 1.39 million km"
    _bw = 2 * g["Rs"] * k if g else 0.0
    _Rk = (g["Rm"] if g else geo_R) * k
    taken = [(0.0, 0.0, w * 0.62, ty + px * 6.5)]
    for s_ in spots:
        _hw = max(s_["lr"], top.tw("0.0 Earths, above the Sun's edge (dashed)", px * 0.46) / 2.0) + px * 0.3
        taken.append((s_["lx"] - _hw, s_["ly"] - s_["lr"] - px * 0.3, s_["lx"] + _hw, s_["ly"] + s_["lr"] + px * 2.2))
    if g:
        taken.append((w - px * 1.6 - max(_bw, top.tw(_sbar, px * 0.5)) - px * 0.5, h - px * 3.2, float(w), float(h)))

    def _name(mx, my, r_, text, size, col, must=False):
        """Write `text` beside the ring at (mx, my); True if it found room."""
        tw_ = top.tw(text, size) * 1.06
        first_left = mx < scx
        for left in ((first_left, not first_left)):
            x0 = mx - r_ * 1.7 - tw_ if left else mx + r_ * 1.7
            box = (x0 - px * 0.2, my - size * 0.75, x0 + tw_ + px * 0.2, my + size * 0.75)
            ok = (box[0] > px * 0.6 and box[2] < w - px * 0.6 and box[1] > px * 0.6 and box[3] < h - px * 0.6
                  and not any(box[0] < q[2] and box[2] > q[0] and box[1] < q[3] and box[3] > q[1] for q in taken)
                  # clear of the inner corona: no corner of it within 2.5 lunar radii of the Sun
                  and min(math.hypot(cx_ - scx, cy_ - scy) for cx_ in (box[0], box[2]) for cy_ in (box[1], box[3]))
                  > 2.5 * _Rk and not (box[0] < scx < box[2] and abs(my - scy) < 2.5 * _Rk))
            if ok:
                top.text((x0 + tw_ if left else x0, my), text, size, col=col, anchor="rm" if left else "lm", serif=True)
                taken.append(box)
                return True
        if must:
            left = first_left if (mx - r_ * 1.7 - tw_ > px * 0.6) else False
            if not left and mx + r_ * 1.7 + tw_ > w - px * 0.6:
                left = True
            x0 = mx - r_ * 1.7 - tw_ if left else mx + r_ * 1.7
            top.text((x0 + tw_ if left else x0, my), text, size, col=col, anchor="rm" if left else "lm", serif=True)
            taken.append((x0, my - size * 0.75, x0 + tw_, my + size * 0.75))
            return True
        return False

    def _inside(mx, my, r_):
        return (px * 1.0 < mx < w - px * 1.0 and px * 1.0 < my < h - px * 1.0
                and not any(q[0] - r_ < mx < q[2] + r_ and q[1] - r_ < my < q[3] + r_ for q in taken))
    for cm in D.get("comets") or []:
        mx, my = P(cm["y"], cm["x"])
        rc = px * 0.5
        if not _inside(mx, my, rc):
            continue
        top.circle(mx, my, rc, outline=GOLD + (255,), w=1.2)
        taken.append((mx - rc, my - rc, mx + rc, my + rc))
        _name(mx, my, rc, ("Comet " + cm["name"]).strip(), px * 0.62, GOLD + (255,), must=True)
    for pl in D.get("planets") or []:
        mx, my = P(pl["y"], pl["x"])
        rc = px * 0.42
        if not _inside(mx, my, rc):
            continue
        top.circle(mx, my, rc, outline=(235, 235, 235, 230), w=1.1)
        taken.append((mx - rc, my - rc, mx + rc, my + rc))
        _name(mx, my, rc, pl["name"], px * 0.6, (235, 235, 235, 235), must=True)
    # the stars: the brightest first, at a quarter strength, so the picture
    # keeps the eye; a star whose name finds no room is left unmarked
    _n = 0
    for st_ in D.get("bright_stars") or []:
        if _n >= HERO_STAR_NAMES:
            break
        mx, my = P(st_["y"], st_["x"])
        rc = px * 0.26
        if not _inside(mx, my, rc) or math.hypot(mx - scx, my - scy) < 2.5 * _Rk:
            continue
        if _name(mx, my, rc, st_["name"], px * 0.5, (235, 235, 235, HERO_STAR_ALPHA)):
            top.circle(mx, my, rc, outline=(235, 235, 235, HERO_STAR_ALPHA), w=1.0)
            taken.append((mx - rc, my - rc, mx + rc, my + rc))
            _n += 1
    # scale bar, bottom right: the Sun's diameter
    if g:
        bw = _bw
        bx1, by = w - px * 1.6, h - px * 1.6
        top.line([(bx1 - bw, by), (bx1, by)], (240, 240, 240, 255), 1.2)
        for xx_ in (bx1 - bw, bx1):
            top.line([(xx_, by - px * 0.25), (xx_, by + px * 0.25)], (240, 240, 240, 255), 1.2)
        # on a small Sun the lettering is wider than the bar: then it ends
        # with the bar instead of running off the picture
        if top.tw(_sbar, px * 0.5) / 2.0 > bw / 2.0 + px * 1.0:
            top.text((bx1, by - px * 0.5), _sbar, px * 0.5, col=(235, 235, 235, 255), anchor="rs")
        else:
            top.text((bx1 - bw / 2.0, by - px * 0.5), _sbar, px * 0.5, col=(235, 235, 235, 255), anchor="ms")
    # a soft shade behind the title so it reads on any sky
    shade = Image.new("L", (w, h), 0)
    X.Draw(shade).rectangle([0, 0, int(w * 0.62), int(ty + px * 6.5)], fill=110)
    shade = shade.filter(__import__("PIL.ImageFilter", fromlist=["GaussianBlur"]).GaussianBlur(px * 3))
    base = Image.composite(Image.new("RGB", (w, h), (0, 0, 0)), base, shade)
    base = Image.alpha_composite(base.convert("RGBA"), top.im.resize((w, h), Image.LANCZOS)).convert("RGB")
    return base


LIMB_EXAG = 10.0     # heights drawn this many times taller than wide, on every sheet
HERO_STAR_NAMES = 5  # stars named in the sheet's picture, the brightest that find room
LADDER_H = 560       # the exposure ladder on the A4 page (480 until 2026-11-28: its tiles were 100 px, 9 mm in print)
HERO_STAR_ALPHA = 64 # their strength: a quarter (75 % transparent)


def panel_limb(D, limb, w, h, px=None, exag=None):
    """What the Moon hid: the limb unrolled, the real pixels, the Sun's
    edge at the bottom, and the edge of the Moon in the picture as a line.
    exag: heights drawn that many times taller than wide (the panel is then
    cut to the height it needs, at most h); None: the strip fills h.
    ONE FACTOR ON ALL SHEETS (audit 2026-11-24): filling the panel gave 6x on
    the A4 page and 22x on the post slide, which made needles of the
    prominences."""
    px = px or w / 46.0
    pn = Pane(w, h)
    y = _head(pn, px * 1.2, px * 0.8, "Unrolled round the Sun", "The Sun's edge and what the Moon hid", px)
    o = D["orient"]
    cov = D["coverage"]
    known = o["origin"] in ("solar", "celestial")
    x0, x1 = px * 5.2, w - px * 1.2
    yb, yt = h - px * 4.3, y + px * 1.0
    ncol = int(x1 - x0)
    h_eff = h
    pa_sky = np.linspace(0.0, 360.0, ncol, endpoint=False)
    # the map runs like the sky seen from here: east to the left of north.
    # Left to right: 360 -> 0 would mirror the labels, so the angle rises to
    # the right and the caption says which way that is.
    pa_img = np.array([_inv_orient(o, a) for a in pa_sky])
    km = D["sizes"]["km_per_px"]
    proms = D.get("proms") or []
    hmax_km = max(60000.0, max([p["top_km"] for p in proms] or [0]) * 1.15)
    if exag:
        yb = min(yb, yt + exag * (hmax_km / km) * (x1 - x0) / (2 * math.pi * D["geom"]["Rs"]))
        h_eff = yb + px * 4.3
    nrow = int(yb - yt)
    st, hs = limb.strip(pa_img, 0.0, hmax_km / km, nrow)
    # under the lowest Moon edge of any frame nothing was seen: black
    hb = np.interp(pa_img, cov["pa_img"], np.array(cov["h_best_km"]) / km, period=360.0)
    hd = np.interp(pa_img, cov["pa_img"], np.array(cov["h_draw_km"]) / km, period=360.0)
    img = _tone(st, k=7.0, ref=float(np.percentile(st.mean(2), 99.95)))
    seen = np.clip((hs[:, None] - hb[None, :]) / 1.5, 0, 1)
    img = img * seen[..., None]
    # hidden in the picture (between the two edges): shown, a little darker
    hid = (hs[:, None] < hd[None, :])
    img = np.where(hid[..., None], img * 0.55, img)
    im8 = Image.fromarray((img * 255 + 0.5).astype(np.uint8))
    out_img = pn.image()                                # placeholder to keep the API simple
    pn.im.paste(im8.resize((ncol * SS, nrow * SS), Image.LANCZOS), (int(x0 * SS), int(yt * SS)))

    def Y_(hkm):
        return yb - hkm / hmax_km * (yb - yt)

    def X_(a):
        return x0 + (a % 360.0) / 360.0 * (x1 - x0)
    pts = [(x0 + i, Y_(hd[i] * km)) for i in range(ncol)]
    pn.line(pts, GOLD, 1.5)
    pts = [(x0 + i, Y_(max(hb[i], 0) * km)) for i in range(ncol)]
    pn.line(pts, BLUE, 1.1)
    pn.line([(x0, yb), (x1, yb)], SUNC, 2.0)
    pn.text((x0 - px * 0.4, yb), "Sun's edge", px * 0.5, col=SUNC, anchor="rm")
    for hk in range(20000, int(hmax_km), 20000):
        pn.line([(x0 - px * 0.25, Y_(hk)), (x0, Y_(hk))], MUTED, 0.8)
        pn.text((x0 - px * 0.4, Y_(hk)), f"{hk // 1000} 000 km", px * 0.5, col=MUTED, anchor="rm")
    for a in range(0, 361, 30):
        xx_ = x0 + a / 360.0 * (x1 - x0)
        pn.line([(xx_, yb), (xx_, yb + px * 0.3)], MUTED, 0.8)
        lab = ({0: "N", 90: "E", 180: "S", 270: "W", 360: "N"}.get(a) if known else None) or f"{a}°"
        pn.text((xx_, yb + px * 0.9), lab, px * (0.62 if lab in "NESW" else 0.5),
                col=(TEXT if lab in "NESW" else MUTED), anchor="mm")
    # prominence heights at their tops (the largest few)
    lab_done = []
    for p in sorted(proms, key=lambda p: -p["share"]):
        xx_ = X_(p["pa_sky"])
        if any(abs(xx_ - q_) < px * 4.2 for q_ in lab_done) or len(lab_done) >= 7:
            continue
        lab_done.append(xx_)
        yy_ = Y_(p["top_km"])
        pn.line([(xx_, yy_ - px * 0.15), (xx_, yy_ - px * 0.7)], (235, 235, 235), 0.8)
        pn.text((xx_, yy_ - px * 0.85), _fmt_km(p["top_km"]), px * 0.5, col=INK, anchor="ms")
    # the areas named where they are widest
    gapv = (hd - np.maximum(hb, 0)) * km
    i1 = int(np.argmax(gapv))
    if gapv[i1] > 3000:
        xx_ = x0 + i1
        ym = Y_((hd[i1] + max(hb[i1], 0)) * km / 2.0)
        tx_ = min(max(xx_, x0 + px * 9), x1 - px * 9)
        pn.line([(xx_, ym), (tx_, yb + px * 1.75)], (150, 200, 235), 0.7)
        pn.text((tx_, yb + px * 2.2), "seen early in totality, behind the Moon in the picture", px * 0.5,
                col=(170, 215, 245), anchor="mm")
    i2 = int(np.argmax(hb))
    pn.text((x0 + i2, Y_(max(hb[i2], 0) * km * 0.45)), "behind the Moon in every frame", px * 0.46,
            col=(120, 120, 126), anchor="mm")
    i3 = int(np.argmin(np.abs(pa_sky - 200.0)))
    pn.text((x1 - px * 0.4, Y_(hd[-1] * km) - px * 0.45), "the Moon\u2019s edge in your picture", px * 0.5, col=GOLD,
            anchor="rs")
    vex = ((yb - yt) / (hmax_km / km)) / ((x1 - x0) / (2 * math.pi * D["geom"]["Rs"]))
    _caption(pn, w, h_eff - px * 0.3, px, f"Your short frames, unrolled. The Moon moved while you photographed, so the "
             f"early frames saw lower on one side than the picture shows. Heights drawn {vex:.0f}\u00d7 taller "
             f"than wide.")
    im_ = pn.image()
    return im_.crop((0, 0, im_.width, int(round(h_eff)))) if h_eff < h - 1 else im_


def _sun_disc(d, warm=(255, 214, 150)):
    """A drawn Sun: a disc with limb darkening (not a photograph)."""
    n = d
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    r = np.hypot(yy - (n - 1) / 2.0, xx - (n - 1) / 2.0) / (n / 2.0)
    mu = np.sqrt(np.clip(1.0 - r * r, 0, 1))
    I = 0.42 + 0.58 * mu
    a = np.clip((1.0 - r) * n / 2.0, 0, 1)
    col = np.array(warm, np.float32)[None, None, :] / 255.0
    edge = np.array([1.0, 0.62, 0.25], np.float32)[None, None, :]
    c = col * mu[..., None] ** 0.35 + edge * (1 - mu[..., None] ** 0.35)
    rgb = np.clip(c * I[..., None], 0, 1)
    out = np.dstack([rgb, a[..., None]])
    return Image.fromarray((out * 255 + 0.5).astype(np.uint8), "RGBA")


def _compass16(az):
    d = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return d[int((float(az) + 11.25) // 22.5) % 16]


def _local_hms(ut, off):
    # WHOLE SECONDS FIRST (2026-11-28). Minutes and seconds were cut apart
    # before rounding, so 13:49:59.9 printed as "13:49:00": the 60 rounded
    # seconds dropped to 00 and the minute was not carried. On one sheet
    # totality began a minute early against its own middle and length.
    s = int(round(((ut + off) % 24.0) * 3600.0)) % 86400
    return f"{s // 3600:02d}:{(s // 60) % 60:02d}:{s % 60:02d}"


def _covered(sep, rm):
    """Share of the Sun's disc (radius 1) under the Moon (radius rm) at
    centre distance sep."""
    if sep >= 1.0 + rm:
        return 0.0
    if sep <= abs(rm - 1.0):
        return 1.0 if rm >= 1.0 else rm * rm
    a = math.acos((sep * sep + 1.0 - rm * rm) / (2.0 * sep))
    b = math.acos((sep * sep + rm * rm - 1.0) / (2.0 * sep * rm))
    area = a + rm * rm * b - 0.5 * math.sqrt(max(0.0, (-sep + 1 + rm) * (sep + 1 - rm) * (sep - 1 + rm) * (sep + 1 + rm)))
    return float(area / math.pi)


def moment_tile(q, n, total=None, bead=False):
    """A drawn view of the Sun and the Moon at one moment, to scale, the
    zenith up: q from sky_path (mx, my, rm in Sun radii). Synthetic -- the
    sky's colour follows how much of the Sun is covered, the corona at
    totality is a plain glow. Returns a PIL RGB image n x n."""
    m = n * 2
    yy, xx = np.mgrid[0:m, 0:m].astype(np.float32)
    Rs = m * 0.245
    cx = cy = (m - 1) / 2.0
    rs = np.hypot(xx - cx, yy - cy) / Rs                        # in Sun radii
    mx, my = cx + q["mx"] * Rs, cy - q["my"] * Rs
    rmn = np.hypot(xx - mx, yy - my) / Rs
    sep = math.hypot(q["mx"], q["my"])
    cov = _covered(sep, q["rm"])
    tot = (sep <= q["rm"] - 1.0 + 1e-3) if total is None else total
    t = min(1.0, max(0.0, (cov - 0.55) / 0.45)) ** 2.2
    day = np.array([38, 92, 196], np.float32) / 255.0
    night = np.array([7, 9, 18], np.float32) / 255.0
    sky = day * (1 - t) + night * t
    # the sky is a little brighter round the Sun
    img = np.ones((m, m, 3), np.float32) * sky[None, None, :]
    in_moon = np.clip((q["rm"] - rmn) * Rs, 0, 1)                # 1 inside the Moon, soft edge
    in_sun = np.clip((1.0 - rs) * Rs, 0, 1)
    if tot or cov > 0.985:
        # the corona: a plain glow falling off from the Sun's edge
        r_ = np.maximum(rs, 1.0)
        cor = 0.95 * r_ ** -3.2 + 0.22 * r_ ** -1.5
        cor = cor * np.clip((rs - 0.98) / 0.05, 0, 1) if False else cor
        img = img + cor[..., None] * np.array([1.0, 0.98, 0.94], np.float32)[None, None, :]
    else:
        gl = (1.0 - cov) * (0.55 * np.exp(-np.maximum(rs - 1.0, 0) / 0.20) + 0.30 * np.exp(-np.maximum(rs - 1.0, 0) / 0.9))
        img = img + gl[..., None] * np.array([1.0, 0.97, 0.88], np.float32)[None, None, :]
    # the Sun's disc
    mu = np.sqrt(np.clip(1.0 - rs * rs, 0, 1))
    sun = (np.array([1.0, 0.985, 0.93], np.float32)[None, None, :] * (0.80 + 0.20 * mu[..., None]))
    img = img * (1 - in_sun[..., None]) + sun * in_sun[..., None]
    # the Moon in front: the sky's own colour by day, black in totality
    moon_c = (sky * (0.86 - 0.5 * t))[None, None, :] if not tot else np.array([0.012, 0.012, 0.016], np.float32)[None, None, :]
    img = img * (1 - in_moon[..., None]) + moon_c * in_moon[..., None]
    if bead and sep > 1e-6:
        # the last (or first) bead of sunlight, where the two edges touch
        bx, by = cx - q["mx"] / sep * Rs, cy + q["my"] / sep * Rs
        rb = np.hypot(xx - bx, yy - by) / Rs
        b_ = 1.6 * np.exp(-(rb / 0.035) ** 2) + 0.55 * np.exp(-rb / 0.12) + 0.16 * np.exp(-rb / 0.45)
        img = img + b_[..., None] * np.array([1.0, 0.97, 0.9], np.float32)[None, None, :]
    img = np.clip(img, 0, 1)
    # the two outlines, thin
    for rr_, al in ((np.abs(rmn - q["rm"]) * Rs, 0.55), (np.abs(rs - 1.0) * Rs, 0.38 if cov > 0 else 0.0)):
        ln = np.clip(1.6 - rr_, 0, 1)[..., None] * al
        img = img * (1 - ln) + np.array([0.93, 0.93, 0.93], np.float32)[None, None, :] * ln
    out = Image.fromarray((np.clip(img, 0, 1) * 255 + 0.5).astype(np.uint8))
    return out.resize((n, n), Image.LANCZOS)


def _round_corners(im, r):
    m = Image.new("L", (im.width * 2, im.height * 2), 0)
    X.Draw(m).rounded_rectangle([0, 0, m.width - 1, m.height - 1], radius=r * 2, fill=255)
    return m.resize(im.size, Image.LANCZOS)


def panel_moment(D, w, h, px=None):
    """The Sun and the Moon to scale in ONE drawn view, at mid-totality,
    the zenith up, with the eclipse's times beside it."""
    px = px or w / 30.0
    sp = D["skypath"]
    off = float((D.get("site") or {}).get("utc_offset") or 0.0)
    mid = next((q for q in sp if q["tag"] == "mid"), sp[len(sp) // 2])
    pn = Pane(w, h)
    y = _head(pn, px * 1.2, px * 0.8, "To scale", "The Moon over the Sun", px)
    img = pn.image()
    th = int(min(w * 0.50, h - y - px * 2.2))
    x0, y0 = int(px * 1.2), int(y + px * 0.2)
    tile = moment_tile(mid, th, total=True)
    img.paste(tile, (x0, y0), _round_corners(tile, int(px * 0.3)))
    lab = Pane(w, h)
    lab.im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    lab.d = X.Draw(lab.im)
    # the two edges named on the drawing
    Rs = th * 0.245
    cx, cy = x0 + th / 2.0, y0 + th / 2.0
    mx, my = cx + mid["mx"] * Rs, cy - mid["my"] * Rs
    for ang, r_, c_, t_ in ((205.0, mid["rm"] * Rs, (mx, my), "Moon"), (335.0, Rs, (cx, cy), "Sun")):
        ux, uy = math.cos(math.radians(ang)), -math.sin(math.radians(ang))
        p0 = (c_[0] + ux * r_, c_[1] + uy * r_)
        if t_ == "Moon":
            p1 = (c_[0] + ux * (r_ + px * 0.8), c_[1] + uy * (r_ + px * 0.8))
            lab.line([p0, p1], (235, 235, 235, 230), 0.8)
            lab.text((p1[0] - px * 0.2, p1[1]), t_, px * 0.56, col=(245, 245, 245, 255), anchor="rm")
        else:
            p1 = (c_[0] + ux * (r_ - px * 1.3), c_[1] + uy * (r_ - px * 1.3))
            lab.line([p0, p1], (235, 235, 235, 200), 0.8)
            lab.text((p1[0] - px * 0.2, p1[1]), t_, px * 0.56, col=(245, 245, 245, 255), anchor="rm")
    lab.text((cx, y0 + th - px * 0.55), f"{mid['alt']:.1f}° high · {mid['az']:.0f}° {_compass16(mid['az'])}",
             px * 0.5, col=(225, 225, 225, 255), anchor="ms")
    # the times beside it
    tx = x0 + th + px * 1.6
    rows = [("C1", "First contact"), ("C2", "Totality begins"), ("mid", "Mid-totality"), ("C3", "Totality ends"),
            ("C4", "Last contact")]
    rh = min(px * 2.25, (th - px * 0.2) / len(rows))
    ty = y0 + (th - rh * len(rows)) / 2.0
    for tag, nm in rows:
        q = next((r_ for r_ in sp if r_["tag"] == tag), None)
        if q is None:
            continue
        lab.label((tx, ty), nm, px * 0.44, col=(GOLD if tag == "mid" else MUTED) + (255,))
        tm = _local_hms(q["ut"], off)
        lab.text((tx, ty + px * 0.55), tm, px * 0.92, col=INK + (255,))
        note = (f"{q['alt']:.1f}° high, {_compass16(q['az'])}" if q["alt"] > -0.6 else "below the horizon")
        lab.text((tx + lab.tw(tm, px * 0.92) + px * 0.5, ty + px * 0.92), note, px * 0.46, col=(190, 190, 190, 255),
                 serif=True)
        ty += rh
    img = Image.alpha_composite(img.convert("RGBA"), lab.im.resize((w, h), Image.LANCZOS)).convert("RGB")
    S = D.get("sizes")
    pct = f" The Moon looked {(1.0 / S['ratio'] - 1.0) * 100:.1f} % larger than the Sun." if S else ""
    pn3 = Pane(w, int(px * 2.0))
    _caption(pn3, w, px * 1.75, px, "Drawn to scale for your site from the eclipse’s elements, the zenith up. "
             "Local time." + pct)
    img.paste(pn3.image(), (0, h - int(px * 2.0)))
    return img


def panel_dial(D, w, h, px=None):
    """The Sun's height on a quarter circle from the horizon to the zenith,
    with the eclipse's contacts on it, and its direction on a compass."""
    px = px or w / 30.0
    sp = D.get("skypath") or []
    st = D.get("stars") or {}
    mid = next((q for q in sp if q["tag"] == "mid"), None)
    # ONE HEIGHT OF THE SUN EVERYWHERE (audit 2026-11-24): computed for the site,
    # as the cards and the rest of the sheet; the star match only without them
    alt, az, src = st.get("sun_alt"), st.get("sun_az"), "the star match"
    if mid is not None:
        alt, az, src = mid["alt"], mid["az"], "your site and the time"
    elif D.get("eclipse"):
        alt, src = D["eclipse"]["sun_alt"], "your site and the time"
    pn = Pane(w, h)
    y = _head(pn, px * 1.2, px * 0.8, "In the sky", f"The Sun {alt:.1f}° high", px)
    cy = h - px * 2.6
    R = min(w * 0.46, cy - y - px * 1.5)
    cx = px * 2.8 + R
    for i in range(36, 0, -1):
        t = i / 36.0
        pn.poly([(cx, cy)] + [(cx - R * t * math.cos(math.radians(a)), cy - R * t * math.sin(math.radians(a)))
                              for a in np.arange(0, 90.5, 2)], fill=_mix((18, 30, 54), BG, t ** 0.7))
    pn.line([(cx - R * math.cos(math.radians(a)), cy - R * math.sin(math.radians(a)))
             for a in np.arange(0, 90.5, 1)], (95, 95, 104), 0.8)
    pn.line([(cx - R - px * 0.8, cy), (cx + px * 0.6, cy)], (140, 140, 140), 1.0)
    pn.line([(cx, cy), (cx, cy - R - px * 0.3)], FAINT, 0.6)
    pn.text((cx, cy - R - px * 0.55), "zenith", px * 0.46, col=MUTED, anchor="ms")
    pn.text((cx - R - px * 0.8, cy + px * 0.55), "horizon", px * 0.46, col=MUTED, anchor="la")
    for a in (30, 60):
        ux, uy = -math.cos(math.radians(a)), -math.sin(math.radians(a))
        pn.line([(cx + ux * R, cy + uy * R), (cx + ux * (R - px * 0.35), cy + uy * (R - px * 0.35))], MUTED, 0.8)
        pn.text((cx + ux * (R - px * 1.0), cy + uy * (R - px * 1.0)), f"{a}°", px * 0.44, col=MUTED, anchor="mm")
    # the part of the arc the eclipse took, and its contacts
    cs = [q for q in sp if q["tag"] in ("C1", "C4") and q["alt"] > 0]
    c1 = next((q for q in sp if q["tag"] == "C1"), None)
    c4 = next((q for q in sp if q["tag"] == "C4"), None)
    if c1 is not None and c4 is not None:
        a0, a1 = sorted((max(c1["alt"], 0.0), max(c4["alt"], 0.0)))
        pn.line([(cx - R * math.cos(math.radians(a)), cy - R * math.sin(math.radians(a)))
                 for a in np.arange(a0, a1 + 0.01, 0.25)], GOLD, 2.4)
        for q, nm in ((c1, "first contact"), (c4, "last contact")):
            if q["alt"] > 0:
                ux, uy = -math.cos(math.radians(q["alt"])), -math.sin(math.radians(q["alt"]))
                pn.circle(cx + ux * R, cy + uy * R, px * 0.16, fill=GOLD)
                pn.text((cx + ux * (R + px * 0.5), cy + uy * (R + px * 0.5)), nm, px * 0.44, col=TEXT, anchor="rm")
    img = pn.image()
    # the eclipsed Sun at its height: a small mark, the dark Moon with a thin
    # corona round it (2026-11-23: the photo-like tile was too large)
    ux, uy = -math.cos(math.radians(alt)), -math.sin(math.radians(alt))
    gx, gy = cx + ux * R, cy + uy * R
    g_ = px * 0.34
    lab = Pane(w, h)
    lab.im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    lab.d = X.Draw(lab.im)
    lab.line([(cx, cy), (gx - ux * g_ * 1.6, gy - uy * g_ * 1.6)], (150, 130, 95, 255), 0.7)
    for k_ in range(10, 0, -1):
        lab.circle(gx, gy, g_ * (1.0 + 0.09 * k_), fill=(235, 240, 250, int(10 + 9 * (10 - k_))))
    lab.circle(gx, gy, g_, fill=(8, 8, 10, 255), outline=(245, 245, 245, 255), w=0.8)
    # the angle itself, as a small arc at the corner
    ra = R * 0.30
    lab.line([(cx - ra * math.cos(math.radians(a_)), cy - ra * math.sin(math.radians(a_)))
              for a_ in np.arange(0.0, alt + 0.01, 0.5)], GOLD + (255,), 1.2)
    at_ = max(alt / 2.0, 11.0) if alt < 30 else alt / 2.0
    lab.text((cx - (ra + px * 0.35) * math.cos(math.radians(at_)),
              cy - (ra + px * 0.35) * math.sin(math.radians(at_))), f"{alt:.1f}°", px * 0.6,
             col=INK + (255,), anchor="rm")
    # the compass: where to look
    if az is not None:
        kr = min(R * 0.36, (w - (cx + px * 1.2)) / 2.0 - px * 1.0)
        kx, ky = (cx + px * 1.2 + w) / 2.0, y + px * 1.2 + kr
        lab.circle(kx, ky, kr, outline=(95, 95, 104, 255), w=0.9)
        for a_, t_ in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            vx, vy = math.sin(math.radians(a_)), -math.cos(math.radians(a_))
            lab.line([(kx + vx * (kr - px * 0.3), ky + vy * (kr - px * 0.3)), (kx + vx * kr, ky + vy * kr)],
                     (150, 150, 150, 255), 0.9)
            lab.text((kx + vx * (kr + px * 0.5), ky + vy * (kr + px * 0.5)), t_, px * 0.5, col=TEXT + (255,), anchor="mm")
        vx, vy = math.sin(math.radians(float(az))), -math.cos(math.radians(float(az)))
        lab.line([(kx, ky), (kx + vx * (kr - px * 0.45), ky + vy * (kr - px * 0.45))], GOLD + (255,), 1.6)
        lab.circle(kx + vx * (kr - px * 0.45), ky + vy * (kr - px * 0.45), px * 0.22, fill=GOLD + (255,))
        lab.circle(kx, ky, px * 0.1, fill=(200, 200, 200, 255))
        lab.label((kx, ky + kr + px * 1.2), "Direction", px * 0.44, col=MUTED + (255,), anchor="ma")
        lab.text((kx, ky + kr + px * 1.8), f"{float(az):.0f}° {_compass16(az)}", px * 0.8, col=INK + (255,),
                 anchor="ma")
    img = Image.alpha_composite(img.convert("RGBA"), lab.im.resize((w, h), Image.LANCZOS)).convert("RGB")
    pn3 = Pane(w, int(px * 1.3))
    _caption(pn3, w, px * 1.0, px, f"Height and direction at mid-totality, from {src}.")
    img.paste(pn3.image(), (0, h - int(px * 1.3)))
    return img


CONTACT_K = 1000.0     # the contact tile's asinh curve, a medium stretch (chosen by eye on the 600 mm set, 2026-11-24)


def contact_side(wd, D):
    """Which contact the contact frame shows, from the frame itself: at second
    contact the last sliver of the Sun lies ahead of the Moon in its motion
    across the frames, at third contact behind it. "C2", "C3" or None.
    (2026-11-24: the tile stood last in the exposure ladder though it was
    taken before totality.)"""
    fp = os.path.join(wd or "", "contact_rgb.npy")
    g, sz = D.get("geom"), D.get("sizes") or {}
    vel = sz.get("vel")
    if not g or not vel or not os.path.exists(fp) or float(np.hypot(*vel)) <= 0:
        return None
    try:
        a = np.load(fp, mmap_mode="r")
        cy, cx, R = g["draw"]
        hw = int(R * 1.6)
        st = max(1, (2 * hw) // 400)
        y0, x0 = max(int(cy) - hw, 0), max(int(cx) - hw, 0)
        L = np.asarray(a[y0:int(cy) + hw:st, x0:int(cx) + hw:st], np.float32)
        L = L.mean(2) if L.ndim == 3 else L
        yy = (np.arange(L.shape[0]) * st + y0 - cy)[:, None]
        xx = (np.arange(L.shape[1]) * st + x0 - cx)[None, :]
        rr = np.hypot(yy, xx)
        m = (rr > 0.95 * R) & (rr < 1.4 * R)
        if not m.any():
            return None
        thr = np.percentile(L[m], 99.5)
        sel = m & (L >= thr)
        if sel.sum() < 5:
            return None
        w_ = L[sel] - float(np.percentile(L[m], 50))
        dy = float(np.sum((yy * np.ones_like(L))[sel] * w_) / max(np.sum(w_), 1e-12))
        dx = float(np.sum((xx * np.ones_like(L))[sel] * w_) / max(np.sum(w_), 1e-12))
        if math.hypot(dy, dx) < 0.3 * R:          # no one-sided arc: a full ring or nothing clear
            return None
        dot = (dy * float(vel[0]) + dx * float(vel[1])) / (math.hypot(dy, dx) * float(np.hypot(*vel)))
        if abs(dot) < 0.3:
            return None
        return "C2" if dot > 0 else "C3"
    except Exception:
        return None


def contact_tile(wd, D, n=360):
    """The user's contact frame (diamond ring or beads) round the Moon, or None.

    TURNED AS IN "THE MOON CROSSES THE SUN" (2026-11-24): zenith up, from the
    star match, so the ring or the beads sit on the same side of the Moon as
    in that card; without a star match as captured (that card does the same)."""
    fp = os.path.join(wd or "", "contact_rgb.npy")
    g = D.get("geom")
    if not g or not os.path.exists(fp):
        return None
    try:
        a = np.load(fp, mmap_mode="r")
        cy, cx, R = g["draw"]
        hw = int(R * 1.75)
        zc = (D.get("stars") or {}).get("zenith_cw")
        hc = int(math.ceil(hw * 1.4143)) if zc is not None else hw     # room for the corners when turned
        st = max(1, (2 * hw) // n)
        H, W = a.shape[:2]
        y0, x0 = int(cy) - hc, int(cx) - hc
        cr = np.zeros(((2 * hc + st - 1) // st, (2 * hc + st - 1) // st) + tuple(a.shape[2:]), np.float32)
        ys, xs = max(y0, 0), max(x0, 0)
        ye, xe = min(int(cy) + hc, H), min(int(cx) + hc, W)
        part = np.asarray(a[ys:ye:st, xs:xe:st], np.float32)
        oy, ox = (ys - y0 + st - 1) // st, (xs - x0 + st - 1) // st
        cr[oy:oy + part.shape[0], ox:ox + part.shape[1]] = part[:cr.shape[0] - oy, :cr.shape[1] - ox]
        # AS SHOT, LIKE THE OTHER FRAMES (2026-11-24): the layer is the frame
        # over its own peak with a 1/2.2 curve (pipeline, contact.json); back to
        # linear, then against the sensor's clipping level (the brightest
        # channel, which the clipped pixels reach) with the sRGB curve --
        # frameselect's "exposed". It was stretched to its own 99.9th
        # percentile on top, which turned the dark sky grey.
        cj = {}
        try:
            cj = json.load(open(os.path.join(wd, "contact.json")))
        except Exception:
            cj = {}
        if cj.get("peak") and cj.get("max_channel"):
            x = np.power(np.clip(cr, 0, None), 2.2) * float(cj["peak"]) / float(cj["max_channel"])
            x = np.clip(x, 0, 1)
            # A MEDIUM STRETCH (2026-11-24: as shot was too dark, its own
            # range too strong): an asinh curve on the frame as shot, against the
            # sensor's clipping level, not against its own range -- the sky stays
            # dark, the ring's glow and the chromosphere come up
            v = np.arcsinh(CONTACT_K * x) / math.asinh(CONTACT_K)
        else:
            m = float(np.percentile(part, 99.9)) or 1.0
            v = np.arcsinh(np.clip(cr, 0, None) / m * 30.0) / math.asinh(30.0)
        im = Image.fromarray((np.clip(v, 0, 1) * 255 + 0.5).astype(np.uint8))
        if zc is not None:
            # zenith_cw: the zenith's direction, clockwise from up in the frame;
            # PIL turns counter-clockwise, which brings it to the top
            im = im.rotate(float(zc), resample=Image.BICUBIC, expand=False)
            c = im.width // 2
            h2 = int(round(hw / st))
            im = im.crop((c - h2, c - h2, c + h2, c + h2))
        return im
    except Exception:
        return None


def panel_ladder(D, thumbs, w, h, px=None, contact=None, head=True, contact_at=None):
    """The user's own frames from the shortest to the longest exposure, and
    under them when each was taken within totality. thumbs: [(sec, PIL)].
    head=False: no heading (the statistics card carries its own; cutting the
    heading off left the feet of its letters at the top, 2026-11-24)."""
    px = px or w / 46.0
    pn = Pane(w, h)
    y = (_head(pn, px * 1.2, px * 0.8, "Your frames", "From the shortest exposure to the longest", px)
         if head else px * 0.6)
    img = pn.image()
    n = len(thumbs) + (1 if contact is not None else 0)
    x0, x1 = px * 1.2, w - px * 1.2
    gap = px * 0.25
    tw = ((x1 - x0) - gap * (n - 1)) / max(n, 1)
    th = min(tw, h - y - px * 5.6)
    tw_im = th
    lab = Pane(w, h)
    lab.im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    lab.d = X.Draw(lab.im)
    T = D["timeline"]
    # the contact frame where it belongs in time: before the ladder at second
    # contact, after it at third contact (or unknown)
    c_first = contact is not None and contact_at == "C2"
    off = 1 if c_first else 0
    for i0, (sec, im) in enumerate(sorted(thumbs, key=lambda t: t[0])):
        i = i0 + off
        s_ = min(im.width, im.height)
        c = im.crop(((im.width - s_) // 2, (im.height - s_) // 2, (im.width + s_) // 2, (im.height + s_) // 2))
        c = c.resize((int(tw_im), int(th)), Image.LANCZOS)
        xx_ = x0 + i * (tw + gap)
        img.paste(c, (int(xx_ + (tw - tw_im) / 2.0), int(y + px * 0.2)))
        lab.text((xx_ + tw / 2.0, y + px * 0.2 + th + px * 0.3), X._fmt_s(sec), px * 0.56, col=INK + (255,), anchor="ma")
    if contact is not None:
        xx_ = x0 + (0 if c_first else n - 1) * (tw + gap)
        c = contact.resize((int(tw_im), int(th)), Image.LANCZOS)
        img.paste(c, (int(xx_ + (tw - tw_im) / 2.0), int(y + px * 0.2)))
        clab = {"C2": "at second contact", "C3": "at third contact"}.get(contact_at, "at a contact")
        lab.text((xx_ + tw / 2.0, y + px * 0.2 + th + px * 0.3), clab, px * 0.56, col=GOLD + (255,),
                 anchor="ma")
    # the totality bar with every frame as a tick
    fr = T["frames"]
    if fr and T.get("c2") is not None and T.get("c3") is not None:
        by = h - px * 2.1
        t0, t1 = min(T["c2"], min(f["t"] for f in fr)) - 3, max(T["c3"], max(f["t"] for f in fr)) + 3

        def XT(t):
            return x0 + (t - t0) / (t1 - t0) * (x1 - x0)
        lab.line([(x0, by), (x1, by)], (90, 90, 96, 255), 0.8)
        lab.rect(XT(T["c2"]), by - px * 0.22, XT(T["c3"]), by + px * 0.22, fill=(54, 60, 78, 255))
        for key, t_ in (("c2", "second contact"), ("c3", "third contact")):
            # kept inside the strip when the contact lies at its end
            _hw = lab.tw(t_, px * 0.46) / 2.0
            lab.text((min(max(XT(T[key]), x0 + _hw), x1 - _hw), by + px * 0.55), t_, px * 0.46,
                     col=MUTED + (255,), anchor="ma")
        lab.text(((XT(T["c2"]) + XT(T["c3"])) / 2.0, by + px * 0.55), "totality", px * 0.5, col=TEXT + (255,), anchor="ma")
        colr = {"bracket": GOLD + (255,), "short": BLUE + (255,), "other": (120, 120, 120, 255),
                "contact": (236, 236, 236, 170)}
        for f in sorted(fr, key=lambda f: f["role"] != "contact"):
            lab.line([(XT(f["t"]), by - px * 0.55), (XT(f["t"]), by + px * 0.22)], colr[f["role"]], 0.6 if f["role"] == "contact" else 0.9)
        kx = x1
        for r_, t_ in (("contact", "contact frames"), ("short", "short frames for the prominences"),
                       ("bracket", "frames in the picture")):
            if any(f["role"] == r_ for f in fr):
                tw_ = lab.tw(t_, px * 0.48)
                lab.text((kx, by - px * 1.1), t_, px * 0.48, col=TEXT + (255,), anchor="rm")
                lab.line([(kx - tw_ - px * 0.9, by - px * 1.1), (kx - tw_ - px * 0.3, by - px * 1.1)], colr[r_], 2.0)
                kx -= tw_ + px * 1.8
    img = Image.alpha_composite(img.convert("RGBA"), lab.im.resize((w, h), Image.LANCZOS)).convert("RGB")
    return img


# ---------------------------------------------------------------- sheets
def _foot(pn, w, y, px, text):
    pn.text((w / 2.0, y), text, px, col=(110, 110, 110), anchor="ms")


def sheet(D, fmt="a4", wd=None, picture=None, pic_scale=4.0, thumbs=None, hide_site=False):
    """The whole sheet as one picture; for "post" a list of slides.
    picture: the finished picture (float, 0..1) at 1/pic_scale of the stack;
    thumbs: [(exposure s, PIL image)] of the user's frames."""
    limb = Limb(wd, D) if wd else None
    if limb is not None and not limb.ok:
        limb = None
    have_edge = limb is not None and "coverage" in D
    foot = "Made with EclipseForgeHDR from the photographer’s own frames"
    if fmt == "a4":
        W, H = 2480, 3508
        out = Image.new("RGB", (W, H), BG)
        m = 110
        y = 0
        lp = panel_limb(D, limb, W - 2 * m, 900, px=44, exag=LIMB_EXAG) if have_edge else None
        if picture is not None:
            # THE PAGE'S HEIGHT IS SHARED OUT FIRST (2026-11-28). With a tall
            # limb strip the fixed panels added up to more than the page, and
            # the numbers at the bottom got 150 px for two rows. The picture
            # gives way, down to 900 px.
            _rows = int(math.ceil(len(numbers(D)) / 6.0))
            _need = (90 + int(40 * (1.9 + 2.6 * _rows + 0.4)) + ((LADDER_H + 10) if thumbs else 0)
                     + (660 if (D.get("skypath") or D["have"]["sky"]) else 0)
                     + ((lp.height + 10) if lp is not None else 0) + 30)
            hh = int(max(900, min(1180, H - _need)))
            out.paste(panel_hero(D, picture, pic_scale, W, hh, limb=limb, px=48, hide_site=hide_site), (0, 0))
            y = hh + 30
        else:
            out.paste(panel_title(D, W, 400, px=130, hide_site=hide_site), (0, 60)); y = 460
        if lp is not None:
            out.paste(lp, (m, y)); y += lp.height + 10
        cw = (W - 2 * m - 60) // 2
        row = 640
        mw = int((W - 2 * m) * 0.58)
        if D.get("skypath"):
            out.paste(panel_moment(D, mw, row, px=44), (m, y))
        if D["have"]["sky"]:
            out.paste(panel_dial(D, W - 2 * m - mw - 60, row, px=40), (m + mw + 60, y))
        if D.get("skypath") or D["have"]["sky"]:
            y += row + 20
        if thumbs:
            out.paste(panel_ladder(D, thumbs, W - 2 * m, LADDER_H, px=44, contact=contact_tile(wd, D),
                                   contact_at=contact_side(wd, D)), (m, y)); y += LADDER_H + 10
        nh = H - y - 90
        if nh > 120:
            out.paste(panel_numbers(D, W - 2 * m, nh, px=40, cols=6, title=False), (m, y))
        pn = Pane(W, 70)
        _foot(pn, W, 46, 24, foot)
        out.paste(pn.image(), (0, H - 76))
        return out
    if fmt == "story":
        W, H = 1080, 1920
        out = Image.new("RGB", (W, H), BG)
        y = 0
        if picture is not None:
            hh = 1180
            out.paste(panel_hero(D, picture, pic_scale, W, hh, limb=limb, px=30, hide_site=hide_site, nloupe=2,
                                 safe_top=250), (0, 0))
            y = hh + 20
        if D.get("skypath"):
            out.paste(panel_moment(D, W, H - 250 - y, px=30), (0, y))
        return out
    if fmt == "post":
        W, H = 1080, 1350
        slides = []
        if picture is not None:
            slides.append(panel_hero(D, picture, pic_scale, W, H, limb=limb, px=30, hide_site=hide_site, nloupe=2))
        if have_edge:
            t = Image.new("RGB", (W, H), BG)
            lp = panel_limb(D, limb, W, 640, px=28, exag=LIMB_EXAG)
            # the strip and the numbers together, centred on the slide
            nh = int(30 * 1.9 + math.ceil(len(numbers(D)) / 2.0) * 30 * 2.6 + 30 * 0.6)
            y0 = max(40, int((H - lp.height - 30 - nh) / 2))
            t.paste(lp, (0, y0))
            t.paste(panel_numbers(D, W, nh, px=30, cols=2, title=False), (0, y0 + lp.height + 30))
            slides.append(t)
        if D.get("skypath"):
            t = Image.new("RGB", (W, H), BG)
            t.paste(panel_moment(D, W, 640, px=32), (0, 50))
            if D["have"]["sky"]:
                t.paste(panel_dial(D, W, H - 720, px=34), (0, 700))
            slides.append(t)
        return slides
    raise ValueError(fmt)


# ---------------------------------------------------------------- for the app
def frame_tiles(wd, folder, kind="thumb", n=360):
    """One of the user's own frames per exposure (the sharpest of each, as
    the run chose it), cut square round the Sun, as shot (no stretch), turned
    zenith-up when the star match gives the zenith: [(seconds, PIL image)].
    kind: "thumb" (fast, for the page) or "big" (for the file)."""
    from . import frameselect as _fs
    rep = _load(os.path.join(wd, "report.json"), {}) or {}
    geo = _load(os.path.join(wd, "geometry.json"), {}) or {}
    paths = {}
    for _role, _title, _force, _d, ps in _fs.groups(folder, None, None, None):
        for p in ps:
            paths.setdefault(os.path.basename(p), p)
    # TURNED ZENITH-UP WHEN THE STAR MATCH GIVES THE ZENITH (2026-11-24), as the
    # picture in "The Moon crosses the Sun" and the contact tile; as captured
    # without it
    zc = None
    try:
        _cat = (_load(os.path.join(wd, "stars.json"), {}) or {}).get("catalogue") or {}
        if _cat.get("status") == "solved" and _cat.get("zenith_deg_cw_from_up") is not None:
            zc = float(_cat["zenith_deg_cw_from_up"])
    except Exception:
        zc = None
    crop = rep.get("autocrop_px") or {}
    Wf = float(rep.get("W") or 0) + float(crop.get("left") or 0) + float(crop.get("right") or 0)
    Hf = float(rep.get("H") or 0) + float(crop.get("top") or 0) + float(crop.get("bottom") or 0)
    out = []
    for t in rep.get("tiers") or []:
        p = paths.get(str(t.get("best") or ""))
        if not p or not t.get("sec"):
            continue
        try:
            # AS SHOT, NOT STRETCHED (2026-11-24): the frame browser's default
            # preview normalises every frame to its own range, so a 1/2000 s
            # frame looked as bright as a 1 s one; the ladder is about how
            # differently they were exposed
            im = Image.open(_fs.preview(p, kind, os.path.join(wd, "framepreviews"), mode="exposed")).convert("RGB")
        except Exception:
            continue
        # A SMALL SUN NEEDS THE FRAME ITSELF (2026-11-28). The tile is cut
        # from a preview of the whole frame, 240 or 1600 px wide. On a
        # wide-field set (Moon radius 133 px in a 5568 px frame) that left
        # 34 px, or 230 px in the file, for a tile of n px: blown up, it
        # showed its pixels. When the preview holds fewer pixels than the
        # tile, the tile is cut from the frame at full size, as exposed, and
        # kept beside the previews.
        if Wf > 0 and Hf > 0 and geo.get("R") and 6.0 * float(geo["R"]) / Wf * im.width < 0.9 * n:
            try:
                import hashlib
                _st = os.stat(p)
                _key = hashlib.sha1(("|".join(str(v) for v in (
                    os.path.abspath(p), _st.st_size, _st.st_mtime_ns, n, zc, round(float(geo["cx"])),
                    round(float(geo["cy"])), round(float(geo["R"])), "tile1"))).encode()).hexdigest()[:20]
                _tp = os.path.join(wd, "framepreviews", "tile_" + _key + ".jpg")
                if os.path.exists(_tp):
                    out.append((float(t["sec"]), Image.open(_tp).convert("RGB")))
                    continue
                im = _fs._pil(p, full=True, mode="exposed").convert("RGB")
            except Exception:
                _tp = None
        else:
            _tp = None
        if Wf > 0 and Hf > 0 and geo.get("R"):
            fx = (float(geo["cx"]) + float(crop.get("left") or 0)) / Wf * im.width
            fy = (float(geo["cy"]) + float(crop.get("top") or 0)) / Hf * im.height
            hw = min(3.0 * float(geo["R"]) / Wf * im.width, im.width / 2.0, im.height / 2.0)
            if zc is not None:
                # cut wider round the Sun (black beyond the frame), turn, cut back
                hc = int(math.ceil(hw * 1.4143))
                big = Image.new("RGB", (2 * hc, 2 * hc), (0, 0, 0))
                big.paste(im, (int(round(hc - fx)), int(round(hc - fy))))
                big = big.rotate(zc, resample=Image.BICUBIC, expand=False)
                im = big.crop((int(hc - hw), int(hc - hw), int(hc + hw), int(hc + hw)))
            else:
                fx = min(max(fx, hw), im.width - hw)
                fy = min(max(fy, hw), im.height - hw)
                im = im.crop((int(fx - hw), int(fy - hw), int(fx + hw), int(fy + hw)))
        if max(im.size) > n:
            im = im.resize((n, n), Image.LANCZOS)
        if _tp:
            try:
                os.makedirs(os.path.dirname(_tp), exist_ok=True)
                im.save(_tp, quality=93)
            except Exception:
                pass
        out.append((float(t["sec"]), im))
    return out


FORMATS = [["a4", "A4 page (2480 × 3508)"], ["story", "Story 9:16 (1080 × 1920)"],
           ["post", "Post slides 4:5 (1080 × 1350)"]]


_INPUTS = {}


def inputs(wd, folder, kind="thumb"):
    """The run's figures and the frame tiles for the sheet, kept until the
    run's report changes: (D, [(seconds, PIL image)])."""
    try:
        stamp = os.path.getmtime(os.path.join(wd, "report.json"))
    except Exception:
        stamp = 0
    key = (folder, stamp, kind)
    if key not in _INPUTS:
        if len(_INPUTS) > 4:
            _INPUTS.clear()
        D = collect(wd, folder)
        try:
            tiles = frame_tiles(wd, folder, kind=kind)
        except Exception:
            tiles = []
        _INPUTS[key] = (D, tiles)
    return _INPUTS[key]
