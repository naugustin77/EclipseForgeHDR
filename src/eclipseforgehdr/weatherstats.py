"""WEATHER ALONG AN ECLIPSE'S PATH IN PAST YEARS, FOR PLANNING (lab, 2026-11-29).

Beside the cloud statistics (cloudstats.py): temperature, humidity and wind
at the time of day of mid-eclipse on the days round the eclipse's calendar
date. The file (weather_<date>.npz, made by tools/cloudstats/
weather_statistics.py) holds the statistics only, for each cell of the
corridor and each of the fixed choices of days and years:

  t_med, t_lo, t_hi   air temperature 2 m above the ground: median, and the
                      10th and 90th percentile (tenths of a degree Celsius);
  rh_med              relative humidity, median (percent);
  ws_med, ws_hi       wind 10 m above the ground: median and 90th percentile
                      (tenths of a metre a second);
  wd, steady          the direction the mean wind comes from (2 degree
                      steps) and its steadiness (percent).

Source: ERA5 reanalysis (Q. J. R. Meteorol. Soc. 146, 1999-2049, 2020).
Values are stored in degrees Celsius and metres a second; other units are the
page's business. LIMITS has to be shown with the numbers.
"""
import os

import numpy as np

from . import cloudstats as _cs

LIMITS = ("A 25 km cell on a coast is part sea and reads cooler and more humid than the land behind it. The wind is the "
          "cell's mean at 10 m, not a gust. The eclipse's own cooling is not in the data.")
_CACHE = {}


def load(date):
    if date in _CACHE:
        return _CACHE[date]
    W = None
    for d in _cs._dirs():
        fp = os.path.join(d, f"weather_{date}.npz")
        if os.path.exists(fp):
            z = np.load(fp)
            W = {k: z[k] for k in z.files}
            lut = np.full((len(W["lat"]), len(W["lon"])), -1, np.int32)
            lut[W["iy"], W["ix"]] = np.arange(len(W["iy"]))
            W["lut"] = lut
            break
    _CACHE[date] = W
    return W


def at_place(date, lat, lon, days=None, years=None):
    """The weather statistics of the cell a place lies in, for the choice of
    days and years nearest to the one asked for: dict in degrees Celsius,
    percent, metres a second and degrees; None outside the data."""
    W = load(date)
    if W is None:
        return None
    la, lo = np.asarray(W["lat"], float), np.asarray(W["lon"], float)
    step = abs(float(la[1] - la[0]))
    i, j = int(round((float(la[0]) - lat) / step)), int(round((lon - float(lo[0])) / step))
    if not (0 <= i < len(la) and 0 <= j < len(lo)) or W["lut"][i, j] < 0:
        return None
    c = int(W["lut"][i, j])
    dch = [int(x) for x in W["days"]]
    ych = [str(x) for x in W["year_choices"]]
    di = min(range(len(dch)), key=lambda k: abs(dch[k] - int(days or 10)))
    yi = ych.index(years) if years in ych else 0
    v = lambda k, f=1.0, none=None: (None if int(W[k][di, yi, c]) == none else round(float(W[k][di, yi, c]) * f, 1))     # noqa: E731
    yrs = [int(y) for y in W["years"]]
    used = yrs[-int(W["recent"]):] if ych[yi] == "recent" else yrs
    return dict(t_med=v("t_med", 0.1, -32768), t_lo=v("t_lo", 0.1, -32768), t_hi=v("t_hi", 0.1, -32768),
                rh_med=v("rh_med", 1.0, 255), ws_med=v("ws_med", 0.1, -32768), ws_hi=v("ws_hi", 0.1, -32768),
                wd=v("wd", 2.0, 255), steady=v("steady", 1.0, 255), days=dch[di], years_choice=ych[yi],
                years=[used[0], used[-1]], n_years=len(used), n=int(W["n"][di, yi]), credit=str(W["credit"]), limits=LIMITS)


# THE WEATHER ON THE MAP (2026-12-01; asked: "only the data we have in the statistics"): one of
# the medians as a grid like cloudstats.stat_map, with the scale the map colours it on.
MAP_STATS = {"temp": ("t_med", 0.1, -32768, 10.0, 45.0, "°C"),
             "humid": ("rh_med", 1.0, 255, 0.0, 100.0, "%"),
             "wind": ("ws_med", 0.1, -32768, 0.0, 12.0, "m/s")}
MAP_TITLES = {"temp": ("Temperature", "The air 2 m above the ground at the time of day of mid-eclipse: the middle value of the "
                                      "days chosen in past years. " + LIMITS.split(". ")[0] + "."),
              "humid": ("Humidity", "Relative humidity 2 m above the ground at the time of day of mid-eclipse: the middle value "
                                    "of the days chosen in past years. Haze and dust are not in it."),
              "wind": ("Wind", "The wind 10 m above the ground at the time of day of mid-eclipse: the middle value of the days "
                               "chosen in past years, the cell's mean, not a gust.")}


def stat_map(date, stat, days=None, years=None):
    """A weather median as a map: dict(grid float32 in the stat's unit, NaN
    beyond the corridor; lat, lon; lo, hi, unit of the map's scale; the
    choice used). None without a file."""
    W = load(date)
    if W is None or stat not in MAP_STATS:
        return None
    key, f, none, lo, hi, unit = MAP_STATS[stat]
    dch = [int(x) for x in W["days"]]
    ych = [str(x) for x in W["year_choices"]]
    di = min(range(len(dch)), key=lambda k: abs(dch[k] - int(days or 10)))
    yi = ych.index(years) if years in ych else 0
    v = W[key][di, yi].astype(np.float32)
    v = np.where(W[key][di, yi] == none, np.nan, v * f)
    grid = np.full(W["lut"].shape, np.nan, np.float32)
    grid[W["iy"], W["ix"]] = v
    yrs = [int(y) for y in W["years"]]
    used = yrs[-int(W["recent"]):] if ych[yi] == "recent" else yrs
    return dict(grid=grid, lat=W["lat"], lon=W["lon"], lo=lo, hi=hi, unit=unit, stat=stat, days=dch[di],
                years_choice=ych[yi], years=used, n_days=int(W["n"][di, yi]))
