"""CLOUD STATISTICS ALONG AN ECLIPSE'S PATH, FOR PLANNING (lab, 2026-11-29).

How cloudy has the sky been along the path of a coming eclipse, on the days
round its calendar date and at the time of day of mid-eclipse, in past years.
The app carries the data for this (one file an eclipse) and needs no
connection.

THE DATA (cloud_<date>.npz, made by tools/cloudstats). For every cell of a
0.25 degree grid (about 25 km) within 250 km of the path of totality, and for
every day fetched of every year: the share of the sky covered at the time of
day of mid-eclipse at that cell, in whole percent, three ways:
  total    all cloud,
  lowmid   low and middle cloud together (the two layers combined as if they
           overlapped at random),
  high     high cloud alone.
Source: ERA5 reanalysis, hourly cloud cover on single levels (Q. J. R.
Meteorol. Soc. 146, 1999-2049, 2020), a weather model's reconstruction of
the past weather. CREDIT has to be shown wherever the numbers are.

THE STATISTICS (STATS), each a percentage per cell:
  clear   the days with at most CLEAR percent of the sky covered: the number
          to choose a place by;
  below   the days with at most CLEAR percent of the sky under low or middle
          cloud. High cloud may have been there on those days: the data give
          its cover, not whether it was a thin veil or a thick sheet. What
          counts for an eclipse lies between "clear" and "below";
  mean    the mean share of the sky covered. A mean of 50 can be half the
          days clear and half overcast, or half the sky covered every day;
  high    the mean cover of high cloud alone.

THE FIXED CHOICES. Days: DAY_CHOICES to each side of the eclipse's calendar
date, as far as the file reaches. Years: the last RECENT years ("recent", the
default: the climate has been moving, so the recent years say more about the
next eclipse) or all of them ("all").

WHAT THE NUMBERS ARE NOT. Not a forecast. On a 25 km grid, cloud tied to a
coast or a mountain range is smoothed, and a narrow clear strip between sea
and mountains does not show. Measured for 2 August 2027 at one such place
(the Red Sea coast of Arabia): the model's total cover was twice what a
satellite record gives, and nearly all of the difference was high cloud; the
model's low and middle cloud agreed with the satellite. The eclipse's own
cooling, which thins heap cloud over land, is not in the data either.

MORE ECLIPSES. Files are looked for beside this module and in
~/.eclipseforgehdr/planning, so data for a further eclipse can be added
without a new version of the app.
"""
import glob
import os

import numpy as np

STATS = ("clear", "below", "mean", "high")
DAY_CHOICES = (5, 10, 15)
DEFAULT_DAYS = 10
RECENT = 10
CLEAR = 20
USER_DIR = os.path.join(os.path.expanduser("~"), ".eclipseforgehdr", "planning")
# what the user saves to keep (plan sheets, day plans, script lines): a visible folder, not the app's own
# settings folder above (2026-12-01); EFHDR_PLAN_OUT moves it
OUT_DIR = os.environ.get("EFHDR_PLAN_OUT") or os.path.join(os.path.expanduser("~"), "Documents", "EclipseForgeHDR planning")
CREDIT = "Contains modified Copernicus Climate Change Service information (ERA5, CC BY 4.0)."
LIMITS = ("Odds from past years, not a forecast. Weather-model reconstruction on a 25 km grid: cloud tied to "
          "coasts and mountains is smoothed.")
TITLES = {
    "clear": ("Clear share", "On how many of the days the sky was clear (at most %d %% of it covered) at the time of day of "
              "mid-eclipse. Not the mean turned round: a mean cover of 50 %% can be half the days clear and half overcast, or "
              "half the sky covered every day. For choosing a place, this is the number to look at." % CLEAR),
    "below": ("Free of low and middle cloud", "On how many of the days at most %d %% of the sky had low or middle cloud. High "
              "cloud may still have been there: the data say how much of the sky it covered, not whether it was a thin veil "
              "or a thick sheet. What counts for an eclipse lies between this and the clear share." % CLEAR),
    "mean": ("Mean cloud cover", "How much of the sky was covered on average, at the time of day of mid-eclipse."),
    "high": ("High cloud", "How much of the sky high cloud covered on average. Thin or thick is not in the data."),
}
# a share of days in words; mean cover in words (the colour bars' labels)
SHARE_WORDS = {0: "never", 20: "rarely", 40: "sometimes", 60: "often", 80: "mostly", 100: "always"}
COVER_WORDS = {0: "clear", 50: "half covered", 100: "overcast"}
# from a clear sky to a covered one: dark blue, light blue, green, pale yellow, orange, red
COLOURS = ["#2b5c8a", "#9cc4de", "#a9cf9a", "#f1e9b0", "#e3a15a", "#b9483a"]
_CACHE = {}


def _dirs():
    return [os.path.dirname(os.path.abspath(__file__)), USER_DIR]


def available():
    """The eclipse dates (YYYY-MM-DD) there is a file for."""
    out = set()
    for d in _dirs():
        for f in glob.glob(os.path.join(d, "cloud_[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].npz")):
            out.add(os.path.basename(f)[6:16])
    return sorted(out)


def load(date):
    """The file of one eclipse as a dict (cached); None if there is none."""
    if date in _CACHE:
        return _CACHE[date]
    B = None
    for d in _dirs():
        fp = os.path.join(d, f"cloud_{date}.npz")
        if os.path.exists(fp):
            z = np.load(fp)
            B = {k: z[k] for k in z.files}
            B["years"] = [int(y) for y in B["years"]]
            B["day_offsets"] = B["day_offsets"].astype(int)
            lut = np.full((len(B["lat"]), len(B["lon"])), -1, np.int32)
            lut[B["iy"], B["ix"]] = np.arange(len(B["iy"]))
            B["lut"] = lut
            B["file"] = fp
            break
    _CACHE[date] = B
    return B


def choices(date):
    """The fixed choices this eclipse's file allows, with the defaults."""
    B = load(date)
    if B is None:
        return None
    of = B["day_offsets"]
    days = [w for w in DAY_CHOICES if of.min() <= -w and of.max() >= w]
    years = (["recent"] if len(B["years"]) > RECENT else []) + ["all"]
    return dict(days=days, years=years, default_days=DEFAULT_DAYS if DEFAULT_DAYS in days else (days[-1] if days else 0),
                default_years=years[0], first_year=B["years"][0], last_year=B["years"][-1], recent=RECENT,
                stats=[s for s in STATS if s in ("clear", "mean") or "lowmid" in B], clear_at=CLEAR)


def _select(B, days, years):
    ys = np.arange(len(B["years"]))
    if years == "recent" and len(ys) > RECENT:
        ys = ys[-RECENT:]
    ds = np.abs(B["day_offsets"]) <= days if days else np.ones(len(B["day_offsets"]), bool)
    return ys, ds


def _stat(v, stat):
    """v[year, day, ...] uint8 percent (255 = no value) -> the statistic over
    the first two axes, float percent (NaN without values)."""
    v = v.reshape((-1,) + v.shape[2:])
    ok = v != 255
    n = ok.sum(0)
    with np.errstate(invalid="ignore", divide="ignore"):
        if stat in ("clear", "below"):
            out = 100.0 * ((v <= CLEAR) & ok).sum(0) / n
        else:
            out = np.where(ok, v, 0).sum(0, dtype=np.float64) / n
    return np.where(n > 0, out, np.nan), n


def _array(B, stat):
    return B[{"clear": "total", "mean": "total", "below": "lowmid", "high": "high"}[stat]]


def stat_map(date, stat="clear", days=None, years=None):
    """One statistic as a map: dict(grid [lat north to south, lon west to
    east] float32 percent, NaN beyond the corridor; lat, lon cell centres;
    years used; n_days per cell; first and last day as offsets from the
    eclipse's date). None without a file or without that statistic."""
    B = load(date)
    ch = choices(date)
    if B is None or stat not in ch["stats"]:
        return None
    days = ch["default_days"] if days is None else int(days)
    years = ch["default_years"] if years is None else years
    ys, ds = _select(B, days, years)
    val, n = _stat(_array(B, stat)[ys][:, ds], stat)
    grid = np.full(B["lut"].shape, np.nan, np.float32)
    grid[B["iy"], B["ix"]] = val
    of = B["day_offsets"][ds]
    return dict(grid=grid, lat=B["lat"], lon=B["lon"], years=[B["years"][k] for k in ys], n_days=int(n.max()),
                day_first=int(of.min()), day_last=int(of.max()), stat=stat, days=days, years_choice=years)


def at_place(date, lat, lon, days=None, years=None):
    """The record at one place: dict with the cell's centre, its distance to
    the path of totality (km, 0 inside), the time of mid-eclipse (h UT), every
    statistic for the choice, and the daily values (total, lowmid, high as
    [year][day] lists, None for no value) with the years and day offsets.
    None when the place lies outside the data."""
    B = load(date)
    if B is None:
        return None
    la, lo = np.asarray(B["lat"], float), np.asarray(B["lon"], float)
    step = abs(float(la[1] - la[0]))
    i, j = int(round((float(la[0]) - lat) / step)), int(round((lon - float(lo[0])) / step))
    if not (0 <= i < len(la) and 0 <= j < len(lo)) or B["lut"][i, j] < 0:
        return None
    c = int(B["lut"][i, j])
    ch = choices(date)
    days = ch["default_days"] if days is None else int(days)
    years = ch["default_years"] if years is None else years
    ys, ds = _select(B, days, years)
    out = dict(cell_lat=float(la[i]), cell_lon=float(lo[j]), dist_km=float(B["dist_km"][c]), mid_ut=float(B["mid_ut"][c]),
               years=[B["years"][k] for k in ys], day_offsets=[int(o) for o in B["day_offsets"][ds]], days=days,
               years_choice=years, clear_at=CLEAR)
    for s in ch["stats"]:
        v, n = _stat(_array(B, s)[ys][:, ds][:, :, c], s)
        out[s] = None if not np.isfinite(v) else round(float(v), 1)
        if s == "clear":
            out["n_days"] = int(n)
    for k in ("total", "lowmid", "high"):
        if k in B:
            a = B[k][ys][:, ds][:, :, c]
            out["daily_" + k] = [[None if x == 255 else int(x) for x in row] for row in a]
    return out
