"""CAMERA AND EXPOSURE FOR A COMING ECLIPSE (Plan tab; lab, 2026-11-29).

Two ways to the same table -- for every shutter speed, where the corona runs
into saturation and how full the sensor is further out:

  FROM A STACK.  A finished stack keeps the corona in counts per second of
      exposure, with its saturation level, f-number, ISO and the Sun's
      height. For the same camera, another f-number, ISO or shutter is plain
      arithmetic on these. This is what the camera saw, sky and all.
  FROM THE BOOKS.  Without a stack: a published brightness profile of the
      corona, the standard relation between a subject's luminance and a
      sensor's saturation, and a standard atmosphere. Good to about a stop.

THE PIECES OF THE SECOND WAY
  * The corona, K and F together, against the distance rho from the Sun's
    centre in solar radii, in units of the mean brightness of the Sun's disc:
        B(rho) = 1e-6 (0.0532 rho^-2.5 + 1.425 rho^-7 + 2.565 rho^-17)
    (Astron. Nachr. 263, 121-134, 1937). An average corona: a real one is up to
    twice as bright in a streamer and half as bright over a pole.
    Checked 2026-12-01 against J. Space Weather Space Clim. 11, 11 (2021),
    eq. 3, which quotes it from that paper: the same terms, given there in
    units of the brightness of the disc's centre and without the factor
    1e-6 written out (it must be meant: without it the corona at the limb
    would be four times the disc). With limb darkening the disc's mean is
    about 1 - u/3 of its centre (u about 0.6 in green light: 0.8), so the
    two readings differ by about a third of a stop: inside the "about a
    stop" this way claims. The 1937 paper itself was not read.
  * The Sun's disc: 133 100 lx outside the atmosphere from 6.80e-5 sr, a mean
    luminance of 1.96e9 cd/m2.
  * The atmosphere: K_EXT magnitudes for each air mass (0.2: clear air at sea
    level, green light), air mass from the Sun's height (Appl. Opt. 28, 4735,
    1989). At 75 degrees this is 0.3 stops, at 7 degrees 2 stops and
    uncertain by a stop or more: haze near the horizon is not in any formula.
  * The sensor: exposure in the focal plane H = 0.65 L t / N^2; a sensor
    rated ISO S saturates at H = 78 / S lux seconds (the saturation-based
    speed of the ISO standard for digital cameras). Together:
        t(clip) = 120 N^2 / (L S).
    A camera's raw file may clip up to a stop later than its rating says.

CHECKED on two stacks (2026-11-29), counts per second turned into disc units
with the relations above:
  * a 120 mm stack, f/8, ISO 100, Sun 61 degrees high: the measured corona
    lies 0.2 to 0.4 stops under the profile from 1.1 to 5 radii, the far sky
    taken off; its sky is 0.4e-9 of the disc;
  * a 600 mm stack, f/8, ISO 400, Sun 6.8 degrees: 2.0 stops under the
    profile at 1.15, 2 and 3 radii alike. The shape holds; the level is the
    low Sun (or the camera, or both -- one stack cannot tell them apart).
  A published table of one eclipse near solar minimum (K and F, units of the
  mean disc: 1311e-9 at the equator and 648e-9 at the pole at 1.1 radii, 293
  and 91 at 1.3) brackets the profile's 1281 and 284.

THE BRIGHTEST PART. The ring from 1.00 to 1.10 radii holds prominences and
the chromosphere's edge: its brightest thousandth is INNER_HEAD times its
median (3.1 and 3.2 in the two stacks). The ladder's short end leaves that
room.

THE LONGEST FRAME is set by time and motion, not by the sky
(2026-11-29: a 30 s frame "is stupid and a waste of time; the longest should
be 3 or 4 s, which is already a lot when you sum it up"). It is the shortest
of: T_CAP seconds; with tracking, the time in which the Moon moves MOON_PX
pixels against the Sun; without, the time in which the sky drifts the pixels
allowed; and the time at which the sky reaches SKY_FILL of saturation,
beyond which a longer frame gains nothing. What the outer corona needs
beyond that comes from the f-number and the ISO, and from more sets: when
the longest frame leaves the sky under OUTER_MIN of saturation, a higher ISO
is proposed (suggest), up to ISO_STEPS' last.

THE SKY: beyond 5 radii the corona sinks into it. From a
stack it is the stack's own far level. From the books it is SKY_B of the disc
by default (published for three eclipses: 2e-9, 5e-9, 9.5e-9; measured in the
two stacks: 0.4e-9 with the Sun high, 2 to 5e-9 with the Sun low).

THE F-NUMBER is a rule of thumb, not a computation (2026-11-29): a
lens wide open is usually a little soft, most lenses get worse beyond f/8,
and many are good one or two stops down; focus is easier to hit around f/8.
So: one or two stops down from the lens's widest f-number and not beyond
F_MAX (f_rule). Towards the wide end of that range for more sky and corona
in short frames; a fast wide-angle lens can go further down and then wants a
low ISO. How sharp one lens is at one stop is not in any of this.

THE OTHER PHASES (phases). Beads, chromosphere, prominences and the diamond
ring have no target that could be computed: they are slivers of the Sun's
surface or thin bright layers, and how much of them may clip is taste. For
them the published exposure table is shown as it is (NASA/TP-2004-212762,
Table 23: t = f^2 / (ISO x 2^Q) with Q 12 for Baily's beads, 11 for the
chromosphere, 9 for prominences, 5 for the corona at 0.2 radii, "also
recommended for the diamond ring"). The table's times are exposures for a
middle tone: for the corona at 0.1 radii (Q 7) they lie about three stops
under clipping by this module's profile. The partial phases can be
computed: the Sun's disc through a filter of density D has 10^-D of its
luminance, and its centre is about a quarter brighter than its mean (limb
darkening); the frame proposed leaves the centre PARTIAL_STOPS under
clipping. The table's own values for the partial phases (Q 8 at density
5.0, Q 11 at 4.0) are shown beside it.

WHAT IS CERTAIN: the geometry (optics), and the limits from motion (drift
without tracking, the Moon against the Sun).
"""
import json
import math
import os

import numpy as np

SUN_ILLUMINANCE = 133100.0              # lux outside the atmosphere
SUN_SD_ARCSEC = 959.63                  # the Sun's radius at 1 au
LSUN = SUN_ILLUMINANCE / (math.pi * (SUN_SD_ARCSEC / 206264.8) ** 2)      # cd/m2, mean of the disc
K_EXT = 0.2                             # magnitudes an air mass
SAT_CONST = 78.0 / 0.65                 # t(clip) = SAT_CONST N^2 / (L S)
SKY_B = 1.0e-9                          # sky in totality, units of the mean disc
INNER_HEAD = 3.2                        # brightest thousandth of the innermost ring over its median
INNER_RHO = 1.05
SKY_FILL = 0.25                         # a frame that puts the sky above this share of saturation is longer than needed
OUTER_MIN = 0.10                        # the longest frame should bring the sky to this share at least
T_CAP = 4.0                             # seconds: no frame longer than this
# THE STEP. A part of the corona counts as well exposed in a frame when the frame fills the sensor
# there to between WELL_LO and WELL_HI of saturation (a rule of thumb, about 4.8 stops). Where fewer
# than STEP_MIN_FRAMES frames hold a part, a merge has one frame there and nothing averages its
# noise (measured on real stacks: more noise, no rings). Where more than STEP_MAX_FRAMES hold every part, the frames repeat
# one another, and a wider step leaves time for more sets.
WELL_LO, WELL_HI = 0.03, 0.85
STEP_MIN_FRAMES, STEP_MAX_FRAMES = 2, 6
MOON_PX = 1.0                           # with tracking: the Moon may move this far against the Sun in a frame
BLUR_PX = 3.0                           # without tracking: the sky may drift this far in a frame
STD_SLACK = 1.2                         # a standard shutter speed this much over a limit still counts
ISO_STEPS = [100, 200, 400, 800, 1600, 3200]
TABLE_REF = "NASA/TP-2004-212762, Table 23"
TABLE_Q = [("Baily\u2019s beads", 12, "beads"), ("Chromosphere", 11, "chromo"), ("Prominences", 9, "prom"),
           ("Diamond ring", 5, "diamond")]
TABLE_Q_PARTIAL = {4.0: 11, 5.0: 8}
DISC_CENTRE = 1.25                      # the disc's centre over its mean brightness (limb darkening)
PARTIAL_STOPS = 1.0                     # partial phases: the disc's centre this far under clipping
THIRDS = [1 / 8000, 1 / 6400, 1 / 5000, 1 / 4000, 1 / 3200, 1 / 2500, 1 / 2000, 1 / 1600, 1 / 1250, 1 / 1000, 1 / 800,
          1 / 640, 1 / 500, 1 / 400, 1 / 320, 1 / 250, 1 / 200, 1 / 160, 1 / 125, 1 / 100, 1 / 80, 1 / 60, 1 / 50, 1 / 40,
          1 / 30, 1 / 25, 1 / 20, 1 / 15, 1 / 13, 1 / 10, 1 / 8, 1 / 6, 1 / 5, 1 / 4, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.3,
          1.6, 2.0, 2.5, 3.2, 4.0, 5.0, 6.0, 8.0, 10.0, 13.0, 15.0, 20.0, 25.0, 30.0]      # as cameras name them
STEP_TEXT = {1: "a third of a stop", 2: "two thirds of a stop", 3: "a stop", 6: "two stops"}
F_MAX = 8.0                             # rule of thumb: no f-number beyond this
F_STOPS = [1.0, 1.1, 1.2, 1.4, 1.6, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0, 4.5, 5.0, 5.6, 6.3, 7.1, 8.0, 9.0, 10.0,
           11.0, 13.0, 14.0, 16.0, 18.0, 20.0, 22.0]
SIDEREAL = 15.041                       # arc seconds a second of time
SHUTTERS = [1 / 8000, 1 / 4000, 1 / 2000, 1 / 1000, 1 / 500, 1 / 250, 1 / 125, 1 / 60, 1 / 30, 1 / 15, 1 / 8, 1 / 4,
            1 / 2, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0]
RHO = [1.05, 1.1, 1.15, 1.2, 1.3, 1.5, 1.7, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 16.0, 20.0]
SHOW_RHO = [1.1, 1.5, 2.0, 3.0, 5.0]


def corona(rho):
    """K + F corona at rho solar radii from the Sun's centre, in units of the
    mean brightness of the Sun's disc."""
    rho = np.maximum(np.asarray(rho, float), 1.0)
    return 1e-6 * (0.0532 * rho ** -2.5 + 1.425 * rho ** -7 + 2.565 * rho ** -17)


def airmass(alt_deg):
    h = max(0.5, float(alt_deg))
    return 1.0 / (math.sin(math.radians(h)) + 0.50572 * (h + 6.07995) ** -1.6364)


def transmission(alt_deg, k=K_EXT):
    return 10.0 ** (-0.4 * float(k) * airmass(alt_deg))


def stops_lost(alt_deg, k=K_EXT):
    return -math.log2(transmission(alt_deg, k))


def clip_time(b_disc, f_number, iso, trans=1.0):
    """Seconds after which a subject of brightness b_disc (units of the mean
    disc, outside the atmosphere) saturates a sensor rated iso at f_number."""
    return SAT_CONST * float(f_number) ** 2 / (np.asarray(b_disc, float) * LSUN * trans * float(iso))


def optics(focal_mm, sensor_w_mm, sensor_h_mm, px_w, sun_sd_arcsec=SUN_SD_ARCSEC):
    """Field, image scale and the Sun's size for a lens and a sensor."""
    f, w, h, n = float(focal_mm), float(sensor_w_mm), float(sensor_h_mm), float(px_w)
    scale = 206264.8 * (w / n) / f
    sun_px = sun_sd_arcsec / scale
    return dict(scale_arcsec_px=scale, pixel_um=1000.0 * w / n,
                field_w_deg=2 * math.degrees(math.atan(w / (2 * f))), field_h_deg=2 * math.degrees(math.atan(h / (2 * f))),
                sun_radius_px=sun_px, px_h=n * h / w,
                edge_rho=min(n, n * h / w) / 2.0 / sun_px,           # Sun in the middle: radii to the nearest edge
                corner_rho=math.hypot(n, n * h / w) / 2.0 / sun_px)


def motion(scale_arcsec_px, dec_deg=None, moon_arcsec_s=None):
    """Seconds until the picture moves by one pixel: the sky without tracking,
    and the Moon against the Sun (with tracking on the Sun)."""
    out = {}
    if dec_deg is not None:
        out["drift_s_px"] = scale_arcsec_px / (SIDEREAL * max(0.05, math.cos(math.radians(dec_deg))))
    if moon_arcsec_s:
        out["moon_s_px"] = scale_arcsec_px / float(moon_arcsec_s)
    return out


def _fmt(t):
    if t >= 0.29:
        return ("%d" % round(t) if abs(t - round(t)) < 0.05 else "%.1f" % t) + " s"
    return "1/%d s" % round(1.0 / t)


# ------------------------------------------------------------ from a stack
def stack_profile(wd, folder=None):
    """What a finished stack says about the corona's brightness: for rings at
    RHO solar radii the median and the brightest thousandth in counts per
    second, with the saturation level, f-number, ISO, the Sun's height, the
    far level (sky), and all of it in disc units against the published
    profile. None when the stack or its star match is missing."""
    try:
        rep = json.load(open(os.path.join(wd, "report.json")))
        geo = json.load(open(os.path.join(wd, "geometry.json")))
        lum = np.load(os.path.join(wd, "hdr_lum.npy"), mmap_mode="r")
        from . import polarmap as _pm
        o = _pm.orientation(wd, folder or os.path.dirname(os.path.abspath(wd)))
        sun_px = o.get("px_per_unit")
        cat = json.load(open(os.path.join(wd, "stars.json"))).get("catalogue") or {}
        sat, iso = float(rep["sat_level"]), float(rep["iso"])
        cam = rep.get("camera_info") or {}
        N = float(cam["f_number"])
    except Exception:
        return None
    if not sun_px or sat <= 0 or iso <= 0 or N <= 0:
        return None
    H, W = lum.shape[:2]
    q = max(1, int(max(H, W) // 1600))
    v = np.asarray(lum[::q, ::q], np.float64)
    yy, xx = np.mgrid[0:H:q, 0:W:q]
    rr = np.hypot(yy - float(geo["cy"]), xx - float(geo["cx"])) / float(sun_px)
    rows = []
    for p in RHO:
        m = (rr >= p * 0.98) & (rr < p * 1.02) & np.isfinite(v)
        # a ring counts when most of it lies in the frame
        if m.sum() < 0.6 * (2 * math.pi * p * sun_px / q) * (0.04 * p * sun_px / q) or m.sum() < 50:
            continue
        x = v[m]
        rows.append((p, float(np.median(x)), float(np.percentile(x, 99.9))))
    if len(rows) < 4:
        return None
    rho = np.array([r[0] for r in rows])
    med = np.array([r[1] for r in rows])
    far = float(med[-1])                                     # the outermost full ring: sky, with what corona is left there
    alt = cat.get("sun_alt")
    out = dict(rho=rho.tolist(), counts_s=med.tolist(), top_s=[r[2] for r in rows], sat=sat, iso=iso, f_number=N,
               sun_alt=(float(alt) if alt is not None else None), far_counts_s=far, far_rho=float(rho[-1]),
               camera=str(cam.get("camera") or ""), lens=str(cam.get("lens") or ""), focal_mm=cam.get("focal_mm"),
               scale_arcsec_px=cat.get("arcsec_per_px"))
    inner = [r for r in rows if r[0] <= 1.1]
    if inner:
        out["inner_head"] = round(float(np.median([r[2] / r[1] for r in inner])), 2)
    if alt is not None:
        T = transmission(float(alt))
        b = SAT_CONST * N * N / ((sat / med) * iso) / (LSUN * T)             # the rings in disc units
        b_far = SAT_CONST * N * N / ((sat / far) * iso) / (LSUN * T)
        use = (rho >= 1.12) & (rho <= 3.05) & (med > 2.0 * far)
        if use.sum() >= 2:
            d = np.log2((b[use] - b_far) / corona(rho[use]))
            out.update(offset_stops=round(float(np.median(d)), 2), offset_spread=round(float(d.max() - d.min()), 2))
        out.update(disc_units=b.tolist(), sky_disc_units=float(b_far), stops_lost=round(stops_lost(float(alt)), 2))
    return out


def stack_setup(wd, folder=None):
    """How a finished set was shot, for the Plan tab to start from: camera,
    lens, f-number, ISO, the sensor's pixels (the stack's frame with what the
    crop took off), the pixel size that gives the measured scale at the lens's
    focal length (so the field comes out as measured), the bracket's shutter
    speeds and step, frames for each, sets, the time a set took and the gap
    between frames that follows from it. None without a finished stack."""
    try:
        rep = json.load(open(os.path.join(wd, "report.json")))
    except Exception:
        return None
    cam = rep.get("camera_info") or {}
    tiers = sorted((t for t in (rep.get("tiers") or []) if t.get("sec")), key=lambda t: float(t["sec"]))
    if not tiers:
        return None
    lad = [float(t["sec"]) for t in tiers]
    model = str(cam.get("camera") or "").strip()
    try:                                     # the body's name as the file records it, without the maker written twice
        sv = json.load(open(os.path.join(wd, "survey.json")))
        mm = [m.get("model") for m in (sv.get("meta") or {}).values() if m.get("model")]
        if mm:
            model = max(set(mm), key=mm.count)
    except Exception:
        pass
    W, H = rep.get("W"), rep.get("H")
    ac = rep.get("autocrop_px") or {}
    pw = int(W + ac.get("left", 0) + ac.get("right", 0)) if W else None
    ph = int(H + ac.get("top", 0) + ac.get("bottom", 0)) if H else None
    if pw and ph and pw < ph:
        pw, ph = ph, pw
    scale = None
    try:
        scale = float((rep.get("stars_catalogue") or {}).get("arcsec_per_px") or 0) or None
    except Exception:
        pass
    focal = cam.get("focal_mm")
    px_um = round(scale * float(focal) / 206.264806, 3) if scale and focal else None
    gaps = [math.log2(b / a) for a, b in zip(lad, lad[1:])]
    step3 = max(1, int(round(3 * float(np.median(gaps))))) if gaps else 3
    bk = rep.get("brackets") or {}
    lst = bk.get("list") or []
    t0 = [float(b["t0"]) for b in lst if b.get("t0") is not None]
    period = float(np.median(np.diff(t0))) if len(t0) >= 3 else None
    gap = None
    if period and len(lad) > 0:
        gap = max(0.0, (period - sum(lad)) / len(lad))
    return dict(camera=model, lens=str(cam.get("lens") or ""), focal_mm=focal, f_number=cam.get("f_number"),
                iso=rep.get("iso"), pixels=[pw, ph] if pw and ph else None, pixel_um=px_um, scale_arcsec_px=scale,
                ladder=lad, frames=[int(t.get("n_avail") or t.get("n") or 0) for t in tiers], step_thirds=step3,
                sets=bk.get("n"), span_s=bk.get("span_s"), set_s=(round(period, 1) if period else None),
                gap_s=(round(gap, 2) if gap is not None else None), date=str(rep.get("shot_first") or "")[:10].replace(":", "-"))


# --------------------------------------------------------------- the table
def fill_rate(rho, f_number, iso, sun_alt, k=K_EXT, profile=None, sky_b=SKY_B):
    """Share of saturation reached per second at rho, for the planned f-number,
    ISO and Sun's height. With a stack's profile: its counts carried over (same
    camera: exact in f-number and ISO; the Sun's height by the atmosphere's
    formula). Without: the published profile and SKY_B."""
    rho = np.asarray(rho, float)
    if profile:
        r0, c0 = np.array(profile["rho"]), np.array(profile["counts_s"])
        c = np.exp(np.interp(np.log(np.clip(rho, r0[0], r0[-1])), np.log(r0), np.log(c0)))
        # inside the first ring and beyond the last: the published profile's slope from there
        c = np.where(rho < r0[0], c0[0] * corona(rho) / corona(r0[0]), c)
        gain = (profile["f_number"] / float(f_number)) ** 2 * (float(iso) / profile["iso"])
        if profile.get("sun_alt") is not None and sun_alt is not None:
            gain *= transmission(sun_alt, k) / transmission(profile["sun_alt"], k)
        return c * gain / profile["sat"]
    return 1.0 / clip_time(corona(rho) + sky_b, f_number, iso, transmission(sun_alt if sun_alt is not None else 90.0, k))


def table(f_number, iso, sun_alt, k=K_EXT, profile=None, sky_b=SKY_B, edge_rho=None, shutters=None,
          t_min=1 / 8000, t_max=30.0):
    """For each shutter speed: the radius inside which the corona's median is
    saturated, and the sensor's filling at SHOW_RHO and in the sky. With the
    two rates the bracket is made from (suggest): the brightest part of the
    innermost corona and the sky, as shares of saturation for each second."""
    grid = np.exp(np.linspace(math.log(1.0), math.log(40.0), 400))
    fr = fill_rate(grid, f_number, iso, sun_alt, k, profile, sky_b)
    if profile:
        sky_rate = float(fill_rate([profile["far_rho"]], f_number, iso, sun_alt, k, profile)[0])
        head = float(profile.get("inner_head") or INNER_HEAD)
    else:
        sky_rate = float(1.0 / clip_time(sky_b, f_number, iso, transmission(sun_alt if sun_alt is not None else 90.0, k)))
        head = INNER_HEAD
    inner_rate = float(fill_rate([INNER_RHO], f_number, iso, sun_alt, k, profile, sky_b)[0]) * head
    show = [p for p in SHOW_RHO if edge_rho is None or p <= edge_rho] or SHOW_RHO[:2]
    show_rate = fill_rate(show, f_number, iso, sun_alt, k, profile, sky_b)
    rows = []
    for t in (shutters or SHUTTERS):
        if t < t_min * 0.99 or t > t_max * 1.01:
            continue
        over = fr * t >= 1.0
        clip = float(grid[over][-1]) if over.any() else None
        rows.append(dict(t=t, label=_fmt(t), clip_rho=(None if clip is None else round(clip, 2)),
                         all_clipped=bool(over.all()), inner_ok=bool(inner_rate * t < 1.0),
                         fill=[round(float(min(9.99, a * t)), 4) for a in show_rate], sky_fill=round(min(9.99, sky_rate * t), 4)))
    return dict(rows=rows, show_rho=show, source=("stack" if profile else "books"), inner_head=head,
                inner_rate=inner_rate, sky_rate=sky_rate)


def frame_cap(tracked, motion_s, t_cap=T_CAP, blur_px=BLUR_PX):
    """The longest frame allowed and what sets it: (seconds, "time" | "moon" |
    "drift"). motion_s: optics' motion() for the lens."""
    cap, why = float(t_cap), "time"
    if tracked and motion_s.get("moon_s_px"):
        m = MOON_PX * motion_s["moon_s_px"] * STD_SLACK
        if m < cap:
            cap, why = m, "moon"
    if not tracked and motion_s.get("drift_s_px"):
        m = float(blur_px) * motion_s["drift_s_px"]
        if m < cap:
            cap, why = m, "drift"
    return cap, why


def step_thirds(step):
    """The bracket's step in thirds of a stop (1, 2, 3 or 6) from what was
    typed or chosen: "1/3", "2/3", 1, 2, also as decimals."""
    try:
        txt = str(step).strip().replace(",", ".")
        v = (float(txt.split("/")[0]) / float(txt.split("/")[1])) if "/" in txt else float(txt)
    except (ValueError, ZeroDivisionError, IndexError):
        return 3
    return min((1, 2, 3, 6), key=lambda n: abs(n / 3.0 - v))


def suggest(f_number, iso, sun_alt, cap, k=K_EXT, profile=None, sky_b=SKY_B, step=1, t_min=1 / 8000):
    """The bracket for one f-number: from the shortest frame that leaves the
    brightest part of the innermost corona unclipped to the longest worth
    taking (see THE LONGEST FRAME), `step` stops apart. iso None: the lowest
    of ISO_STEPS at which the longest frame brings the sky to OUTER_MIN of
    saturation. Returns the ladder with what it reaches."""
    n3 = step_thirds(step)
    stride = n3 if n3 < 3 else n3 // 3
    std = [t for t in (THIRDS if n3 < 3 else SHUTTERS) if t >= t_min * 0.99]
    allowed = [t for t in std if t <= cap * 1.0001] or std[:1]

    def rates(S):
        tb = table(f_number, S, sun_alt, k, profile, sky_b, shutters=allowed[-1:])
        return tb["inner_rate"], tb["sky_rate"]
    auto = iso is None
    if auto:
        iso = ISO_STEPS[-1]
        for S in ISO_STEPS:
            if rates(S)[1] * allowed[-1] >= OUTER_MIN:
                iso = S
                break
    inner_rate, sky_rate = rates(iso)
    longs = [t for t in allowed if sky_rate * t >= SKY_FILL]
    t_long = longs[0] if longs else allowed[-1]
    shorts = [t for t in std if t <= 1.0 / inner_rate]
    t_short = shorts[-1] if shorts else std[0]
    t_short = min(t_short, t_long)
    i0, i1 = std.index(t_short), std.index(t_long)
    idx = list(range(i1, i0 - 1, -stride))
    if idx[-1] != i0:
        idx.append(i0)                                       # the short end is kept whatever the step
    lad = [std[i] for i in sorted(idx)]
    grid = np.exp(np.linspace(0.0, math.log(40.0), 400))
    fr = fill_rate(grid, f_number, iso, sun_alt, k, profile, sky_b) * t_long
    ok = fr >= OUTER_MIN
    return dict(f_number=float(f_number), iso=float(iso), iso_auto=auto, ladder=lad, labels=[_fmt(t) for t in lad],
                t_short=t_short, t_long=t_long, step=(n3 // 3 if n3 >= 3 else round(n3 / 3.0, 3)), step_thirds=n3,
                step_text=STEP_TEXT[n3], short_limited=bool(not shorts),
                sky_fill_long=round(float(sky_rate * t_long), 3), long_by=("sky" if longs and t_long < allowed[-1] else "cap"),
                reach_rho=(round(float(grid[ok][-1]), 1) if ok.any() and not ok.all() else (None if not ok.any() else 99.0)),
                sky_low=bool(sky_rate * t_long < OUTER_MIN))


def step_text(n3):
    """A step of n3 thirds of a stop in words."""
    if n3 in STEP_TEXT:
        return STEP_TEXT[n3]
    whole, rest = divmod(int(n3), 3)
    return ("%d%s stops" % (whole, {1: "\u2153", 2: "\u2154"}[rest])) if rest else ("%d stops" % whole)


def _fraction(v, d):
    """'1/250', '0.5', '2/3', '1,3' -> a number; d when it is none."""
    try:
        t = str(v).strip().replace(",", ".").rstrip("s").strip()
        if "/" in t:
            a, b = t.split("/", 1)
            return float(a) / float(b)
        return float(t) if t else d
    except (ValueError, ZeroDivisionError):
        return d


def camera_bracket(start, frames, step3, anchor, f_number, iso, sun_alt, cap, k=K_EXT, profile=None, sky_b=SKY_B):
    """A bracket the camera's own auto bracketing takes: `frames` frames,
    `step3` thirds of a stop apart, from `start` (the shortest frame; with
    anchor "middle", the middle one), on the third-stop shutter speeds as
    cameras name them. Returns the same as suggest(), with what the bracket
    misses against this module's numbers: the shortest frame clipping the
    brightest part of the innermost corona, the longest frame beyond the
    frame's limit (motion, drift or the longest frame typed), frames the
    shutter cannot take (beyond 1/8000 s or 30 s), and too little light for
    the outer corona."""
    n = max(1, min(int(frames), 99))
    k3 = max(1, int(step3))
    i0 = min(range(len(THIRDS)), key=lambda i: abs(math.log(THIRDS[i] / float(start))))
    if str(anchor) == "middle":
        i0 -= k3 * ((n - 1) // 2)
    idx = [i0 + j * k3 for j in range(n)]
    lost = sum(1 for i in idx if i < 0 or i >= len(THIRDS))
    lad = [THIRDS[i] for i in idx if 0 <= i < len(THIRDS)] or [THIRDS[0]]
    out = _bracket_judge(lad, k3, f_number, iso, sun_alt, cap, k, profile, sky_b)
    out.update(lost=lost, camera=True, anchor=("middle" if str(anchor) == "middle" else "shortest"),
               start=_fmt(THIRDS[min(max(i0 + (k3 * ((n - 1) // 2) if str(anchor) == "middle" else 0), 0), len(THIRDS) - 1)]))
    return out


def own_bracket(short, long_, step3, f_number, iso, sun_alt, cap, k=K_EXT, profile=None, sky_b=SKY_B):
    """A bracket typed by its shortest and longest frame and its step, on the
    third-stop shutter speeds as cameras name them: from the shortest frame
    up by `step3` thirds; when the longest does not fall on that step, it is
    added as the last frame (a shorter last step). Judged like the camera's
    own bracket (camera=True for the page's chips; own=True names it)."""
    k3 = max(1, int(step3))
    near = lambda t: min(range(len(THIRDS)), key=lambda i: abs(math.log(THIRDS[i] / _fraction(t, 1.0))))
    i0, i1 = sorted((near(short), near(long_)))
    idx = list(range(i0, i1 + 1, k3))
    if idx[-1] != i1:
        idx.append(i1)
    out = _bracket_judge([THIRDS[i] for i in idx], k3, f_number, iso, sun_alt, cap, k, profile, sky_b)
    out.update(lost=0, camera=True, own=True, anchor="shortest", start=_fmt(THIRDS[i0]), last_step_thirds=(idx[-1] - idx[-2]) if len(idx) > 1 else 0)
    return out


def _bracket_judge(lad, k3, f_number, iso, sun_alt, cap, k=K_EXT, profile=None, sky_b=SKY_B):
    """What a given bracket misses against this module's numbers (see
    camera_bracket)."""
    tb = table(f_number, iso, sun_alt, k, profile, sky_b, shutters=lad[-1:], t_max=60.0)
    inner_rate, sky_rate = tb["inner_rate"], tb["sky_rate"]
    t_short, t_long = lad[0], lad[-1]
    grid = np.exp(np.linspace(0.0, math.log(40.0), 400))
    fr = fill_rate(grid, f_number, iso, sun_alt, k, profile, sky_b) * t_long
    ok = fr >= OUTER_MIN
    clip_free = [t for t in THIRDS if t <= 1.0 / inner_rate]
    return dict(f_number=float(f_number), iso=float(iso), iso_auto=False, ladder=lad, labels=[_fmt(t) for t in lad],
                t_short=t_short, t_long=t_long, step=(k3 // 3 if k3 % 3 == 0 else round(k3 / 3.0, 3)), step_thirds=k3,
                step_text=step_text(k3), short_limited=bool(inner_rate * t_short >= 1.0),
                short_needed=(_fmt(clip_free[-1]) if clip_free else None),
                sky_fill_long=round(float(sky_rate * t_long), 3), long_by="camera", over_cap=bool(t_long > cap * 1.0001),
                reach_rho=(round(float(grid[ok][-1]), 1) if ok.any() and not ok.all() else (None if not ok.any() else 99.0)),
                sky_low=bool(sky_rate * t_long < OUTER_MIN))


def step_check(ladder):
    """How many frames of a bracket hold each brightness well (see THE STEP),
    counted over the brightnesses whose whole well-exposed window lies inside
    the bracket (at its two ends one frame is all there can be). Returns
    verdict "wide", "narrow" or "ok", the fewest and most frames, and the
    window in stops. A bracket shorter than the window is judged by its
    widest gap alone."""
    L = sorted(math.log2(t) for t in ladder)
    w = math.log2(WELL_HI / WELL_LO)
    gaps = [b - a for a, b in zip(L, L[1:])]
    if len(L) < 2:
        return dict(verdict="ok", fewest=1, most=1, window=round(w, 1), widest_gap=0.0, single=True)
    if L[-1] - L[0] < w:                     # a bracket shorter than the window: its steps alone
        g = max(gaps)
        fewest = 2 if g <= w / STEP_MIN_FRAMES + 1e-9 else 1
        most = len(L)
        if fewest >= STEP_MIN_FRAMES and len(L) >= 3 and g < w / STEP_MAX_FRAMES:
            fewest = STEP_MAX_FRAMES + 1                # steps this fine would put more than STEP_MAX_FRAMES frames on every part
    else:
        counts = []
        x = L[0]
        while x <= L[-1] - w + 1e-9:
            counts.append(sum(1 for v in L if x - 1e-9 <= v <= x + w + 1e-9))
            x += 0.05
        fewest, most = min(counts), max(counts)
    verdict = "wide" if fewest < STEP_MIN_FRAMES else ("narrow" if fewest > STEP_MAX_FRAMES else "ok")
    return dict(verdict=verdict, fewest=int(fewest), most=int(most), window=round(w, 1), widest_gap=round(max(gaps), 2))


def _step_alternative(main, verdict, tot, gap, keep, lf):
    """The same span of shutter speeds at a step that passes: one stop where
    the step is narrow, the widest that holds every part twice where it is
    wide. Frames and sets at that step."""
    lad = main["ladder"]
    for n3 in ((3,) if verdict == "narrow" else (6, 5, 4, 3, 2, 1)):
        i0 = min(range(len(THIRDS)), key=lambda i: abs(math.log(THIRDS[i] / lad[0])))
        i1 = min(range(len(THIRDS)), key=lambda i: abs(math.log(THIRDS[i] / lad[-1])))
        idx = list(range(i1, i0 - 1, -n3))
        if idx[-1] != i0:
            idx.append(i0)
        alt = [THIRDS[i] for i in sorted(idx)]
        if step_check(alt)["verdict"] == "ok" or n3 == 1:
            st_ = sets_that_fit(alt, tot, gap, keep, lf) if tot else None
            return dict(step_thirds=n3, step_text=step_text(n3), frames=len(alt), sets=(st_["sets"] if st_ else None),
                        set_s=(st_["set_s"] if st_ else None))
    return None


def f_rule(widest):
    """The rule of thumb for a lens whose widest f-number is `widest`: the
    range from one stop down to two stops down, not beyond F_MAX, on the
    usual third-stop scale. dict(lo, hi, room): room "two" (both fit), "one"
    (two stops down would pass F_MAX), "none" (less than a stop to F_MAX: the
    range is wide open to F_MAX), "slow" (the lens starts beyond F_MAX)."""
    w = float(widest)
    snap = lambda x: min(F_STOPS, key=lambda q: abs(math.log(q / x)))        # noqa: E731
    if w > F_MAX * 1.06:
        return dict(lo=w, hi=w, room="slow")
    one, two = snap(w * math.sqrt(2.0)), snap(w * 2.0)
    if one > F_MAX * 1.06:
        return dict(lo=w, hi=F_MAX, room="none")
    if two > F_MAX * 1.06:
        return dict(lo=one, hi=F_MAX, room="one")
    return dict(lo=one, hi=two, room="two")


def _third(t):
    """The nearest of the usual third-stop shutter speeds."""
    return min(THIRDS, key=lambda q: abs(math.log(q / t)))


def phases(f_number, iso, sun_alt, k=K_EXT, nd=5.0, t_min=1 / 8000):
    """Shutter speeds for the phases outside the corona bracket (see THE
    OTHER PHASES): the published table's rows, and the partial phases through
    a filter of density nd as computed."""
    N, S = float(f_number), float(iso)
    rows = []
    for name, q, key in TABLE_Q:
        t = N * N / (S * 2.0 ** q)
        fast = t < t_min * 0.89                              # more than a sixth of a stop beyond the shutter
        rows.append(dict(name=name, key=key, q=q, t=t, label=_fmt(_third(max(t, THIRDS[0]))) if not fast else _fmt(t_min),
                         wants=("1/%d s" % round(1.0 / t)) if fast else None, too_fast=fast,
                         iso_for_shutter=(int(round(N * N / (t_min * 2.0 ** q))) if fast else None),
                         over_stops=(round(math.log2(t_min / t), 1) if fast else None)))
    T = transmission(sun_alt if sun_alt is not None else 90.0, k)
    clip = float(clip_time(DISC_CENTRE * 10.0 ** (-float(nd)), N, S, T))
    t = clip / 2.0 ** PARTIAL_STOPS
    qn = TABLE_Q_PARTIAL.get(round(float(nd), 1))
    partial = dict(nd=float(nd), clip_t=clip, clip_label=_fmt(_third(min(max(clip, THIRDS[0]), THIRDS[-1]))), t=t,
                   label=_fmt(_third(min(max(t, THIRDS[0]), THIRDS[-1]))), too_fast=bool(t < t_min * 0.89),
                   table_q=qn, table_label=(_fmt(_third(max(N * N / (S * 2.0 ** qn), THIRDS[0]))) if qn is not None else None))
    # how far under clipping the table's time for the corona at 0.1 radii lies by this module's profile
    under = math.log2(float(clip_time(corona(1.1), N, S, T)) / (N * N / (S * 2.0 ** 7)))
    return dict(rows=rows, partial=partial, ref=TABLE_REF, table_under_clip_stops=round(under, 1),
                partial_stops=PARTIAL_STOPS)


def sets_that_fit(ladder, totality_s, gap_s=1.0, keep_free_s=15.0, long_factor=1.0):
    """How many times the ladder fits into totality: each frame takes its
    exposure (times long_factor from 1 s on, for a camera that follows a long
    exposure with a dark frame) plus gap_s; keep_free_s is left at each
    contact for the frames shot there."""
    one = sum((t * (long_factor if t >= 1.0 else 1.0)) + gap_s for t in ladder)
    room = max(0.0, float(totality_s) - 2.0 * keep_free_s)
    return dict(set_s=round(one, 1), sets=int(room // one) if one > 0 else 0, room_s=round(room, 1),
                open_s=round(sum(ladder), 2))


# ------------------------------------------------- one set-up at one place
def site(date, lat, lon, height_m=0.0):
    """What a place gives the plan: the Sun's height at mid-eclipse, the
    length of totality, the Sun's declination and radius, the Moon's speed
    against the Sun (arc seconds a second), the Julian date of mid-eclipse.
    height_m: the place's height above sea level. None when the eclipse is
    not in the list."""
    from . import eclipses as _ec
    try:
        loc = _ec.local(date, float(lat), float(lon), float(height_m or 0.0))
    except Exception:
        return None
    out = dict(sun_alt=float(loc["sun_alt"]), totality_s=(float(loc["duration_s"]) if loc.get("total") else None),
               mid_ut=float(loc["mid_ut"]), dec=None, sun_sd=SUN_SD_ARCSEC, moon_arcsec_s=None, JD=None)
    try:
        from . import starcat as _sc, polarmap as _pm
        Y, M, D = (int(v) for v in str(date).split("-"))
        JD = _sc._jd(Y, M, D, out["mid_ut"])
        out.update(JD=JD, dec=_sc.sun_j2000(JD)[1], sun_sd=float(_pm.solar_sd_arcsec(JD)))
        mr = _ec.moon_rate(date, float(lat), float(lon), float(height_m or 0.0))
        if mr and loc.get("total"):
            # the Moon's radius from the eclipse's magnitude at mid-totality, (1 + Moon/Sun) / 2
            out["moon_arcsec_s"] = mr * out["sun_sd"] * (2.0 * float(loc["magnitude"]) - 1.0)
    except Exception:
        pass
    return out


def _f(p, k, d=None):
    v = p.get(k)
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else d
    except ValueError:
        return d


def plan(p, st, profile=None, full=True):
    """One camera set-up at one place. p: the typed values (focal, sw, sh, pw,
    f, iso, widest, gap, tracked, lenr, cap, blur, step, keep, k); st: site().
    full: with the table of every shutter speed and the other f-numbers."""
    focal, sw, sh, pw, N, iso = (_f(p, k) for k in ("focal", "sw", "sh", "pw", "f", "iso"))
    if None in (focal, sw, sh, pw, N, iso) or min(focal, sw, sh, pw, N, iso) <= 0:
        raise ValueError("bad values")
    k, alt, tot = _f(p, "k", K_EXT), st["sun_alt"], st["totality_s"]
    op = optics(focal, sw, sh, pw, st["sun_sd"])
    mo = motion(op["scale_arcsec_px"], st["dec"], st["moon_arcsec_s"])
    tracked = str(p.get("tracked", "1")) not in ("0", "False", "false")
    cap, why = frame_cap(tracked, mo, _f(p, "cap", T_CAP), _f(p, "blur", BLUR_PX))
    step = p.get("step") if p.get("step") not in (None, "") else 1
    grid = THIRDS if step_thirds(step) < 3 else SHUTTERS            # the shutter speeds the bracket is picked from
    gap, keep = _f(p, "gap", 1.0), _f(p, "keep", 15.0)
    lf = 2.0 if str(p.get("lenr")) in ("1", "True", "true") else 1.0

    def one(fn, S):
        sg = suggest(fn, S, alt, cap, k, profile, step=step)
        sg["sets"] = sets_that_fit(sg["ladder"], tot, gap, keep, lf) if tot else None
        return sg
    if str(p.get("bkt")) in ("camera", "own"):
        if str(p.get("bkt")) == "camera":                   # the camera's own auto bracketing, as typed
            main = camera_bracket(_fraction(p.get("bstart"), 1 / 250), _f(p, "bn", 5), max(1, int(round(3 * _fraction(p.get("bstep"), 1.0)))),
                                  p.get("banchor"), N, iso, alt, cap, k, profile)
        else:                                               # shortest, longest and step typed (2026-12-01)
            main = own_bracket(_fraction(p.get("oshort"), 1 / 1000), _fraction(p.get("olong"), 1.0), max(1, int(round(3 * _fraction(p.get("ostep"), 1.0)))),
                               N, iso, alt, cap, k, profile)
        main["sets"] = sets_that_fit(main["ladder"], tot, gap, keep, lf) if tot else None
        pr = suggest(N, iso, alt, cap, k, profile, step=step)
        main["proposed"], main["proposed_ladder"] = pr["labels"], pr["ladder"]
        if any(t not in SHUTTERS for t in main["ladder"]):
            grid = THIRDS
    else:
        main = one(N, iso)
    main["step_check"] = step_check(main["ladder"])
    if main["step_check"]["verdict"] != "ok":
        main["step_check"]["instead"] = _step_alternative(main, main["step_check"]["verdict"], tot, gap, keep, lf)
    widest = _f(p, "widest")
    rule = f_rule(widest) if widest else None
    out = dict(ok=True, optics=op, motion=mo, bracket=main, cap=cap, cap_by=why, totality_s=tot, sun_alt=alt,
               stops_lost=round(stops_lost(alt, k), 2), tracked=tracked, used_stack=bool(profile), sky_fill=SKY_FILL,
               outer_min=OUTER_MIN, keep_s=keep, f_rule=rule, f_max=F_MAX, widest=widest)
    if not full:
        return out
    out["best_iso"] = suggest(N, None, alt, cap, k, profile, step=step)["iso"]
    # the same lens at other f-numbers, each at the ISO the rule proposes
    stops = [1.0, 1.4, 2.0, 2.8, 4.0, 5.6, 8.0, 11.0, 16.0, 22.0]
    if rule:                                # wide open, the rule of thumb's range, and f/8
        fl = sorted({round(x, 1) for x in (widest, rule["lo"], rule["hi"], min(max(widest, F_MAX), 22.0))})
    else:                                   # the lens is not known: two stops wider and one narrower than typed
        fl = [x for x in stops if x < N / 1.12][-2:] + [x for x in stops if x > N * 1.12][:1]
    if not any(abs(x - N) < 0.06 * N for x in fl):
        fl.append(N)
    others = [one(x, None) for x in sorted(fl)]
    for r in others:
        r["wide_open"] = bool(widest and abs(r["f_number"] - widest) < 0.03 * widest)
        r["in_rule"] = bool(rule and rule["lo"] * 0.97 <= r["f_number"] <= rule["hi"] * 1.03 and rule["room"] != "slow")
    tb = table(N, iso, alt, k, profile, edge_rho=op["corner_rho"], shutters=grid)
    for r in tb["rows"]:
        r["moon_px"] = round(r["t"] / mo["moon_s_px"], 2) if "moon_s_px" in mo else None
        r["drift_px"] = round(r["t"] / mo["drift_s_px"], 1) if "drift_s_px" in mo else None
    long_row = next((r for r in tb["rows"] if abs(r["t"] - main["t_long"]) < 1e-9), None)
    # the filling for each second along the distance from the Sun, for the page's picture of the bracket
    top = min(12.0, max(3.0, float(op["corner_rho"])))          # beyond a dozen radii the page shows the sky instead
    cg = np.exp(np.linspace(0.0, math.log(top), 56))
    curve = dict(rho=[round(float(x), 4) for x in cg], rate=[float(x) for x in fill_rate(cg, N, iso, alt, k, profile)],
                 inner_rate=tb["inner_rate"], sky_rate=tb["sky_rate"], edge_rho=op["edge_rho"], corner_rho=op["corner_rho"])
    curve["well"] = [WELL_LO, WELL_HI]
    out.update(table=tb, others=others, long_clip_rho=(long_row or {}).get("clip_rho"), curve=curve, shutters=list(grid),
               phases=phases(N, iso, alt, k, _f(p, "nd", 5.0)))
    return out


def in_frame(st, op, lat, lon):
    """What stands in the frame round the Sun at mid-eclipse: the planets and
    the stars. "inside": nearer than the frame's short half-side, in the
    picture however the camera is turned; "corner": nearer than the half-
    diagonal, in the picture when a corner points that way."""
    if not st or not st.get("JD"):
        return None
    from . import skyview as _sv, starcat as _sc
    JD = st["JD"]
    sra, sde = _sc.sun_j2000(JD)
    short = min(op["field_w_deg"], op["field_h_deg"]) / 2.0
    diag = math.hypot(op["field_w_deg"], op["field_h_deg"]) / 2.0           # small-field measure; fine to about 60 degrees
    diag = min(diag, 90.0)
    pl = []
    for q in _sv.planets(JD):
        sep = _sv._sep(q["ra"], q["dec"], sra, sde)
        alt, _az = _sc.altaz_of_date_j2000(q["ra"], q["dec"], JD, lat, lon)
        if sep <= diag and alt > 0.5:
            pl.append(dict(name=q["name"], mag=round(float(q["mag"]), 1), sep=round(sep, 1), inside=bool(sep <= short)))
    stars, counts = [], {}
    try:
        cat = _sc.load_catalogue()
        ra, de, mag = np.asarray(cat["ra"], float), np.asarray(cat["dec"], float), np.asarray(cat["mag"], float)
        a1, d1, a2, d2 = np.radians(ra), np.radians(de), math.radians(sra), math.radians(sde)
        c = np.sin(d1) * math.sin(d2) + np.cos(d1) * math.cos(d2) * np.cos(a1 - a2)
        sep = np.degrees(np.arccos(np.clip(c, -1.0, 1.0)))
        sun_r = st["sun_sd"] / 3600.0
        near = (sep <= diag) & (sep > 1.3 * sun_r)            # not behind the Moon or in the innermost corona
        for lim in (2.0, 4.0, 6.0, 8.0):
            counts[str(int(lim))] = [int((near & (mag <= lim) & (sep <= short)).sum()), int((near & (mag <= lim)).sum())]
        names = cat["name"] if "name" in cat else None
        labels = cat["label"] if "label" in cat else None
        for i in np.argsort(np.where(near, mag, 99.0))[:6]:
            if near[i]:
                nm = str(labels[i]) if labels is not None and str(labels[i]) else (str(names[i]) if names is not None else "")
                stars.append(dict(name=nm, mag=round(float(mag[i]), 1), sep=round(float(sep[i]), 2), inside=bool(sep[i] <= short)))
        counts["limit"] = round(float(np.nanmax(mag)), 1)
    except Exception:
        pass
    # the brightest stars are kept in a list of their own (skyview)
    for nm, ra_, de_, mg in _sv.BRIGHT_STARS:
        sp = _sv._sep(ra_, de_, sra, sde)
        if 1.3 * st["sun_sd"] / 3600.0 < sp <= diag and not any(abs(q["sep"] - sp) < 0.05 and abs(q["mag"] - mg) < 0.6 for q in stars):
            if _sc.altaz_of_date_j2000(ra_, de_, JD, lat, lon)[0] > 0.5:
                stars.append(dict(name=nm, mag=round(float(mg), 1), sep=round(float(sp), 2), inside=bool(sp <= short)))
    stars = sorted(stars, key=lambda q: q["mag"])[:6]
    return dict(short_deg=round(short, 2), corner_deg=round(diag, 2), planets=sorted(pl, key=lambda q: q["sep"]),
                stars=stars, counts=counts)
