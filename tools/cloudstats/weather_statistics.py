"""WEATHER ALONG AN ECLIPSE'S PATH IN PAST YEARS: TEMPERATURE, HUMIDITY, WIND
(lab, 2026-11-29).

Beside the cloud statistics: what the air was like at the time of day of
mid-eclipse on the days round the eclipse's calendar date -- how hot, how
humid, how windy and from where. For the laptop in the sun, the long lens in
the wind, the haze on a coast.

IN. The yearly files fetch_cloud_fields.py --weather writes (air temperature
and dew point 2 m above the ground, wind 10 m above it, hourly, ERA5), and
the cloud bundle of the same eclipse (cloud_<date>.npz) for the cells, their
times of mid-eclipse, the years and the days.

WHAT IS COMPUTED, for every cell of the corridor and each of the fixed
choices (days to each side of the date; the last RECENT years or all):
  temperature  median, and the 10th and 90th percentile (a cool and a hot day);
  humidity     relative humidity from temperature and dew point (Magnus
               formula over water), median;
  wind         speed: median and 90th percentile (a windy day); direction it
               comes from: of the mean wind vector; steadiness: the mean
               vector's length over the mean speed (100 %: always from there).
Each value is taken at the cell's own time of mid-eclipse, between the two
hourly fields around it.

OUT. weather_<date>.npz for the app (beside cloud_<date>.npz): the statistics
only, [choice of days, choice of years, cell]; about 1 MB.

LIMITS. A 25 km cell on a coast is part sea: it reads cooler and more humid
than the land behind it. The wind is the model's mean over the cell at 10 m,
not a gust. The eclipse's own cooling is not in the data.

Run (numpy only):
  python3 tools/cloudstats/weather_statistics.py --date 2027-08-02
"""
import argparse
import datetime as dt
import glob
import math
import os

import numpy as np

DAY_CHOICES = (5, 10, 15)
RECENT = 10
NONE = -32768
CREDIT = "Contains modified Copernicus Climate Change Service information (ERA5, CC BY 4.0)."


def humidity(t_c, td_c):
    """Relative humidity in percent from temperature and dew point (deg C)."""
    return 100.0 * np.exp(17.625 * td_c / (243.04 + td_c)) / np.exp(17.625 * t_c / (243.04 + t_c))


def at_mid(val, times, year, date, offsets, iy, ix, mid_ut):
    """val[time, lat, lon] (tenths; NONE = no value) -> [day, cell] at each
    cell's time of mid-eclipse (float32, NaN without a value)."""
    idx = {str(t): i for i, t in enumerate(times)}
    y0 = dt.date(year, int(date[5:7]), int(date[8:10]))
    out = np.full((len(offsets), len(iy)), np.nan, np.float32)
    h0 = np.floor(mid_ut).astype(int)
    w = (mid_ut - h0).astype(np.float32)
    for d, off in enumerate(offsets):
        day = y0 + dt.timedelta(days=int(off))
        for h in np.unique(h0):
            a, b = idx.get(f"{day}T{h:02d}:00"), idx.get(f"{day}T{h + 1:02d}:00")
            if a is None or b is None:
                continue
            m = h0 == h
            va, vb = val[a][iy[m], ix[m]].astype(np.float32), val[b][iy[m], ix[m]].astype(np.float32)
            ok = (va != NONE) & (vb != NONE)
            out[d, m] = np.where(ok, (va * (1 - w[m]) + vb * w[m]) * 0.1, np.nan)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2027-08-02")
    ap.add_argument("--dir", default=None, help="folder with the yearly files (default ~/Tools/efhdr_cloud_data/<date>)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    pkg = os.path.join(here, "..", "..", "src", "eclipseforgehdr")
    folder = a.dir or os.path.join(os.path.expanduser("~/Tools/efhdr_cloud_data"), a.date)
    B = np.load(os.path.join(pkg, f"cloud_{a.date}.npz"))
    iy, ix, mid_ut = B["iy"].astype(int), B["ix"].astype(int), B["mid_ut"].astype(np.float64)
    offsets = B["day_offsets"].astype(int)
    years = []
    for y in sorted(int(os.path.basename(f).split("_")[2]) for f in glob.glob(os.path.join(folder, f"cloud_{a.date}_*_t2m.npz"))):
        if all(os.path.exists(os.path.join(folder, f"cloud_{a.date}_{y}_{k}.npz")) for k in ("d2m", "u10", "v10")):
            years.append(y)
    if not years:
        raise SystemExit("no yearly weather files in " + folder + " (fetch_cloud_fields.py --weather writes them)")
    print(f"{len(years)} years ({years[0]} to {years[-1]}), {len(offsets)} days, {len(iy)} cells")
    T, RH, U, V = [], [], [], []
    for y in years:
        f = {k: np.load(os.path.join(folder, f"cloud_{a.date}_{y}_{k}.npz")) for k in ("t2m", "d2m", "u10", "v10")}
        if f["t2m"]["val"].shape[1:] != (len(B["lat"]), len(B["lon"])):
            raise SystemExit(f"the {y} files were made for another box than the cloud statistics")
        g = {k: at_mid(f[k]["val"], f[k]["times"], y, a.date, offsets, iy, ix, mid_ut) for k in f}
        T.append(g["t2m"])
        RH.append(humidity(g["t2m"], g["d2m"]))
        U.append(g["u10"])
        V.append(g["v10"])
        print(f"  {y}: read")
    T, RH, U, V = (np.array(x) for x in (T, RH, U, V))            # [year, day, cell]
    S = np.hypot(U, V)
    day_ch = [w for w in DAY_CHOICES if offsets.min() <= -w and offsets.max() >= w]
    year_ch = (["recent"] if len(years) > RECENT else []) + ["all"]
    shape = (len(day_ch), len(year_ch), len(iy))
    o = {k: np.full(shape, NONE, np.int16) for k in ("t_med", "t_lo", "t_hi", "ws_med", "ws_hi")}
    o.update({k: np.full(shape, 255, np.uint8) for k in ("rh_med", "wd", "steady")})
    n = np.zeros(shape[:2], np.int32)
    with np.errstate(invalid="ignore", divide="ignore"):
        for i, w in enumerate(day_ch):
            dsel = np.abs(offsets) <= w
            for j, yc in enumerate(year_ch):
                ys = slice(-RECENT, None) if yc == "recent" else slice(None)
                cut = lambda x: x[ys][:, dsel].reshape(-1, x.shape[2])           # noqa: E731
                t, rh, u, v, s = cut(T), cut(RH), cut(U), cut(V), cut(S)
                n[i, j] = t.shape[0]
                pack = lambda x: np.where(np.isfinite(x), np.rint(x * 10.0), NONE).astype(np.int16)   # noqa: E731
                tq = np.nanpercentile(t, [10, 50, 90], axis=0)
                o["t_lo"][i, j], o["t_med"][i, j], o["t_hi"][i, j] = pack(tq[0]), pack(tq[1]), pack(tq[2])
                sq = np.nanpercentile(s, [50, 90], axis=0)
                o["ws_med"][i, j], o["ws_hi"][i, j] = pack(sq[0]), pack(sq[1])
                r = np.nanmedian(rh, axis=0)
                o["rh_med"][i, j] = np.where(np.isfinite(r), np.clip(np.rint(r), 0, 100), 255).astype(np.uint8)
                um, vm, sm = np.nanmean(u, axis=0), np.nanmean(v, axis=0), np.nanmean(s, axis=0)
                wd = (np.degrees(np.arctan2(-um, -vm)) % 360.0) / 2.0             # the direction it comes from, in 2 degree steps
                o["wd"][i, j] = np.where(np.isfinite(wd), np.rint(wd) % 180, 255).astype(np.uint8)
                st = 100.0 * np.hypot(um, vm) / sm
                o["steady"][i, j] = np.where(np.isfinite(st), np.clip(np.rint(st), 0, 100), 255).astype(np.uint8)
    out = a.out or os.path.join(pkg, f"weather_{a.date}.npz")
    np.savez_compressed(out, date=a.date, years=np.array(years), days=np.array(day_ch), year_choices=np.array(year_ch),
                        recent=RECENT, n=n, lat=B["lat"], lon=B["lon"], iy=B["iy"], ix=B["ix"], credit=CREDIT,
                        source="ERA5 hourly data on single levels: 2 m temperature, 2 m dew point, 10 m wind "
                               "(Q. J. R. Meteorol. Soc. 146, 1999-2049, 2020)", **o)
    print(f"written: {out} ({os.path.getsize(out) / 1e6:.2f} MB); choices: days {day_ch}, years {year_ch}")
    la, lo = B["lat"][iy], B["lon"][ix]
    for name, pa, po in (("Al Lith", 20.15, 40.27), ("Jeddah", 21.49, 39.19), ("Luxor", 25.69, 32.64), ("Abha", 18.22, 42.50)):
        c = int(np.argmin(np.hypot((la - pa), (lo - po) * math.cos(math.radians(pa)))))
        i, j = len(day_ch) - 1 if 10 not in day_ch else day_ch.index(10), 0
        print(f"  {name}: {o['t_med'][i, j, c] / 10:.1f} C ({o['t_lo'][i, j, c] / 10:.1f} to {o['t_hi'][i, j, c] / 10:.1f}), "
              f"humidity {o['rh_med'][i, j, c]} %, wind {o['ws_med'][i, j, c] / 10:.1f} m/s (windy day {o['ws_hi'][i, j, c] / 10:.1f}) "
              f"from {int(o['wd'][i, j, c]) * 2} deg, steadiness {o['steady'][i, j, c]} %  [{n[i, j]} days]")


if __name__ == "__main__":
    main()
