"""CLOUD STATISTICS, STEP 1: FETCH THE HOURLY CLOUD-COVER FIELDS (lab, 2026-11-29).

For the planning tab: how cloudy has the sky been along an eclipse's path, on
the days around its date and at its hour, in past years. This script fetches
the raw material and cuts it to the path's surroundings; the statistics are
made from its output in a second step (cloud_statistics.py).

THE DATA. ERA5 reanalysis, total cloud cover (the share of the sky covered,
0 to 1), every hour, on a 0.25 degree grid (about 25 km), worldwide
(Q. J. R. Meteorol. Soc. 146, 1999-2049, 2020). Read from the public copy of
the Copernicus Climate Change Service data on Google Cloud ("ARCO-ERA5",
bucket gcp-public-data-arco-era5, licence CC BY 4.0), which needs no account.
Contains modified Copernicus Climate Change Service information.

WHAT IS FETCHED. For each year asked for: the days from DAYS before to DAYS
after the eclipse's calendar date, the full hours that enclose mid-eclipse
anywhere on the path, each as one worldwide field (1 to 2 MB over the wire).
Kept from each field: the box round the path of totality with MARGIN_KM to
every side, as whole percent in one byte per cell.

OUTPUT, one file per year in the output folder:
  cloud_<date>_<year>.npz   tcc (times, lat, lon) uint8 percent, 255 = no value;
                            times (ISO, UT); lat (north to south); lon (-180..180)
  cloud_<date>_box.json     the box, the hours, the days, the source
A year whose file has all the fields asked for is skipped, so a broken run is
simply started again. A year's file that lacks some (a run with more --days
than before) is topped up: only the missing fields are fetched, nothing in
the file is dropped.

CLOUD BY HEIGHT (--layers). Total cover counts a thin veil of high cloud like
a thick deck of low cloud, and for an eclipse the two are not the same. The
reanalysis also gives the cover of low, middle and high cloud separately;
with --layers these are fetched too, into cloud_<date>_<year>_low.npz,
_mid.npz and _high.npz (same layout, the array is called cover). Three times
the fields on top of the total.

--workers N reads N fields at a time (default 4). A field that fails that
way is read once more on its own.

--window MM-DD MM-DD takes those calendar days of each year instead of the
days round the eclipse's date (to compare with statistics made for a whole
month). The files are named alike, so give such a run its own --out.

RUN (in a terminal on a computer with open internet; the app does not need
any of this at run time):
  python3 -m venv ~/efhdr_cloud_env
  ~/efhdr_cloud_env/bin/pip install numpy xarray zarr gcsfs
  ~/efhdr_cloud_env/bin/python tools/cloudstats/fetch_cloud_fields.py --date 2027-08-02 --years 2022 2023 2024
"""
import argparse
import datetime as dt
import json
import math
import os
import sys
import time

import numpy as np

STORE = "gs://gcp-public-data-arco-era5/ar/full_37-1h-0p25deg-chunk-1.zarr-v3"
VARIABLE = "total_cloud_cover"
LAYERS = (("low", "low_cloud_cover"), ("mid", "medium_cloud_cover"), ("high", "high_cloud_cover"))
# --weather: air temperature and dew point 2 m above the ground, wind 10 m above it (east and north parts)
WEATHER = (("t2m", "2m_temperature"), ("d2m", "2m_dewpoint_temperature"),
           ("u10", "10m_u_component_of_wind"), ("v10", "10m_v_component_of_wind"))
DAYS = 10                    # days before and after the eclipse's calendar date
MARGIN_KM = 250.0            # box: the path of totality plus this to every side
KM_PER_DEG = 111.2


def path_box(date, margin_km=MARGIN_KM):
    """(lat_min, lat_max, lon_min, lon_max, hour_first, hour_last) round the
    path of totality of the bundled eclipse `date`, from the app's own
    eclipse code. Longitudes -180..180; the box may not cross the date line."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))
    os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
    from eclipseforgehdr import eclipses as E
    p = E.path(date)
    pts = np.array([q for k in ("central", "north", "south", "start_cap", "end_cap") for q in p.get(k, [])], float)
    la0, la1 = float(pts[:, 0].min()), float(pts[:, 0].max())
    lo0, lo1 = float(pts[:, 1].min()), float(pts[:, 1].max())
    if lo1 - lo0 > 300:
        raise SystemExit("this path crosses the date line; the box cut is not written for that yet")
    dla = margin_km / KM_PER_DEG
    dlo = margin_km / (KM_PER_DEG * math.cos(math.radians(min(max(abs(la0), abs(la1)) + dla, 80.0))))
    mids = [E.local(date, float(a), float(b))["mid_ut"] for a, b in p["central"][::10]]
    return (max(la0 - dla, -90.0), min(la1 + dla, 90.0), lo0 - dlo, lo1 + dlo,
            int(math.floor(min(mids))), int(math.ceil(max(mids))))


def cut_indices(lat, lon, box):
    """Row and column indices of the store's grid inside the box, rows north
    to south, columns west to east in -180..180 (the store's longitudes may
    run 0..360)."""
    la0, la1, lo0, lo1 = box
    lat = np.asarray(lat, float)
    lon180 = (np.asarray(lon, float) + 180.0) % 360.0 - 180.0
    rows = np.where((lat >= la0) & (lat <= la1))[0]
    rows = rows[np.argsort(-lat[rows])]
    cols = np.where((lon180 >= lo0) & (lon180 <= lo1))[0]
    cols = cols[np.argsort(lon180[cols])]
    return rows, cols, lat[rows], lon180[cols]


def to_percent(field):
    """0..1 cloud cover -> whole percent in a byte, 255 where there is no value."""
    f = np.asarray(field, np.float32)
    out = np.full(f.shape, 255, np.uint8)
    ok = np.isfinite(f)
    out[ok] = np.clip(np.rint(f[ok] * 100.0), 0, 100).astype(np.uint8)
    return out


def times_for(date, year, h0, h1, days=DAYS, window=None):
    """The fields of one year: days before to days after the eclipse's
    calendar date, or, with window = ("MM-DD", "MM-DD"), those calendar days."""
    if window:
        a = dt.datetime(year, *(int(v) for v in window[0].split("-")))
        b = dt.datetime(year, *(int(v) for v in window[1].split("-")))
        return [a + dt.timedelta(days=k, hours=h) for k in range((b - a).days + 1) for h in range(h0, h1 + 1)]
    y, m, d = (int(v) for v in date.split("-"))
    mid = dt.datetime(year, m, d)
    return [mid + dt.timedelta(days=k, hours=h) for k in range(-days, days + 1) for h in range(h0, h1 + 1)]


def to_tenth_celsius(field):
    """Kelvin -> tenths of a degree Celsius in a 16-bit number, -32768 where there is no value."""
    f = np.asarray(field, np.float32)
    out = np.full(f.shape, -32768, np.int16)
    ok = np.isfinite(f)
    out[ok] = np.clip(np.rint((f[ok] - 273.15) * 10.0), -32000, 32000).astype(np.int16)
    return out


def to_tenth(field):
    """m/s -> tenths in a 16-bit number, -32768 where there is no value."""
    f = np.asarray(field, np.float32)
    out = np.full(f.shape, -32768, np.int16)
    ok = np.isfinite(f)
    out[ok] = np.clip(np.rint(f[ok] * 10.0), -32000, 32000).astype(np.int16)
    return out


# tag -> (array's name in the file, packing, number type, value for "none", what the mean in the log is)
PACK = {"": ("tcc", to_percent, np.uint8, 255, "mean cover %.0f %%", 1.0),
        "low": ("cover", to_percent, np.uint8, 255, "mean cover %.0f %%", 1.0),
        "mid": ("cover", to_percent, np.uint8, 255, "mean cover %.0f %%", 1.0),
        "high": ("cover", to_percent, np.uint8, 255, "mean cover %.0f %%", 1.0),
        "t2m": ("val", to_tenth_celsius, np.int16, -32768, "mean %.1f deg C", 0.1),
        "d2m": ("val", to_tenth_celsius, np.int16, -32768, "mean %.1f deg C", 0.1),
        "u10": ("val", to_tenth, np.int16, -32768, "mean %+.1f m/s", 0.1),
        "v10": ("val", to_tenth, np.int16, -32768, "mean %+.1f m/s", 0.1)}


def open_store(variable=VARIABLE):
    """(field(time) -> worldwide 2-D array, lat, lon, note) from the archive;
    None when the archive has no such variable."""
    import xarray as xr
    ds = xr.open_zarr(STORE, chunks=None, storage_options=dict(token="anon"))
    if variable not in ds:
        key = "cloud" if "cloud" in variable else variable.split("_")[-1]
        print(f"the archive has no variable {variable!r}; its variables with {key!r} in the name:",
              sorted(v for v in ds.data_vars if key in v))
        return None
    da = ds[variable]
    print("store opened:", variable, dict(da.sizes))
    print("  time", str(ds.time.values[0])[:13], "to", str(ds.time.values[-1])[:13],
          "| valid", ds.attrs.get("valid_time_start"), "to", ds.attrs.get("valid_time_stop"))
    print("  units", da.attrs.get("units"), "|", da.attrs.get("long_name"))

    def field(t):
        return da.sel(time=np.datetime64(t)).values
    return field, ds.latitude.values, ds.longitude.values, dict(
        valid_stop=str(ds.attrs.get("valid_time_stop")), units=str(da.attrs.get("units")))


def fetch(date, years, out, field, lat, lon, note=None, days=DAYS, margin_km=MARGIN_KM, log=print,
          tag="", workers=1, window=None):
    """tag "": the total cover (files cloud_<date>_<year>.npz, array tcc);
    tag "low" / "mid" / "high": one height layer (..._<tag>.npz, array cover);
    tag "t2m" / "d2m" / "u10" / "v10": temperature, dew point, wind (..._<tag>.npz,
    array val: tenths of a degree Celsius or of a metre a second)."""
    arr, pack, ntype, none, mean_fmt, unit = PACK[tag]
    from concurrent.futures import ThreadPoolExecutor
    la0, la1, lo0, lo1, h0, h1 = path_box(date, margin_km)
    rows, cols, blat, blon = cut_indices(lat, lon, (la0, la1, lo0, lo1))
    os.makedirs(out, exist_ok=True)
    log(f"{tag or 'total'}: box lat {la0:.2f} to {la1:.2f}, lon {lo0:.2f} to {lo1:.2f} = {len(rows)} x {len(cols)} cells; "
        f"hours {h0} to {h1} UT; " + (f"days {window[0]} to {window[1]}" if window else f"{2 * days + 1} days a year"))
    if not tag:
        json.dump(dict(date=date, lat_min=la0, lat_max=la1, lon_min=lo0, lon_max=lo1, hours=[h0, h1], days=days,
                       window=list(window) if window else None, margin_km=margin_km, store=STORE, variable=VARIABLE, note=note or {},
                       credit="ERA5, Copernicus Climate Change Service (CC BY 4.0); contains modified "
                              "Copernicus Climate Change Service information"),
                  open(os.path.join(out, f"cloud_{date}_box.json"), "w"), indent=1)

    def one(t):
        f = np.asarray(field(t))
        if f.ndim != 2:
            raise ValueError(f"field has shape {f.shape}, expected 2-D")
        return pack(f[np.ix_(rows, cols)])

    def one_safe(t):
        try:
            return one(t)
        except Exception as e:
            return e

    for year in years:
        fp = os.path.join(out, f"cloud_{date}_{year}{'_' + tag if tag else ''}.npz")
        ts = times_for(date, year, h0, h1, days, window)
        keys = [t.strftime("%Y-%m-%dT%H:00") for t in ts]
        cube = np.full((len(ts), len(rows), len(cols)), none, ntype)
        todo = list(range(len(ts)))
        if os.path.exists(fp):                           # a year already there: only what it lacks is fetched
            d = np.load(fp)
            have = {str(k): i for i, k in enumerate(d["times"])}
            if all(k in have for k in keys):
                log(f"{year}: already there, skipped")
                continue
            if d[arr].shape[1:] != cube.shape[1:]:
                raise SystemExit(f"{fp} was made for another box; move it away or give another --out")
            ts = sorted(set(ts) | {dt.datetime.strptime(k, "%Y-%m-%dT%H:00") for k in have})   # nothing is dropped
            keys = [t.strftime("%Y-%m-%dT%H:00") for t in ts]
            cube = np.full((len(ts), len(rows), len(cols)), none, ntype)
            todo = []
            for i, k in enumerate(keys):
                if k in have:
                    cube[i] = d[arr][have[k]]
                else:
                    todo.append(i)
            log(f"{year}: {len(have)} fields there, {len(todo)} more to fetch")
        t0, nbad = time.time(), 0
        step = 20
        for s0 in range(0, len(todo), step):
            idx = todo[s0:s0 + step]
            part = [ts[i] for i in idx]
            if workers > 1:
                with ThreadPoolExecutor(workers) as ex:
                    res = list(ex.map(one_safe, part))
            else:
                res = [one_safe(t) for t in part]
            for k, (t, r) in enumerate(zip(part, res)):
                if isinstance(r, Exception) and workers > 1:
                    r = one_safe(t)                      # once more, on its own
                if isinstance(r, Exception):             # one field missing does not stop the year
                    nbad += 1
                    log(f"  {t:%Y-%m-%d %H} UT: not read ({type(r).__name__}: {r})")
                    if nbad > 5:
                        raise SystemExit("too many fields could not be read; stopped. Nothing was written for this year.")
                else:
                    cube[idx[k]] = r
            log(f"  {year}: {min(s0 + step, len(todo))}/{len(todo)} fields, {time.time() - t0:.0f} s")
        ok = cube[cube != none]
        tmp = fp + ".part.npz"
        np.savez_compressed(tmp, **{arr: cube}, times=np.array(keys),
                            lat=blat.astype(np.float32), lon=blon.astype(np.float32))
        os.replace(tmp, fp)
        log(f"{year}: written, {os.path.getsize(fp) / 1e6:.1f} MB; in the box "
            + mean_fmt % ((float(ok.mean()) * unit) if ok.size else float("nan")) + f", {nbad} fields missing")


def main():
    ap = argparse.ArgumentParser(description="Fetch hourly cloud-cover fields round an eclipse's path.")
    ap.add_argument("--date", default="2027-08-02", help="a bundled total eclipse, YYYY-MM-DD")
    ap.add_argument("--years", type=int, nargs="+", default=[2022, 2023, 2024])
    ap.add_argument("--out", default=os.path.expanduser("~/Tools/efhdr_cloud_data"))
    ap.add_argument("--layers", action="store_true", help="also the cover of low, middle and high cloud")
    ap.add_argument("--weather", action="store_true",
                    help="also air temperature and dew point at 2 m and the wind at 10 m (four more variables)")
    ap.add_argument("--workers", type=int, default=4, help="fields read at a time")
    ap.add_argument("--days", type=int, default=DAYS, help="days before and after the eclipse's calendar date")
    ap.add_argument("--window", nargs=2, metavar=("MM-DD", "MM-DD"), default=None,
                    help="these calendar days of each year instead of the days round the eclipse's date; "
                         "give another --out, the files are named alike")
    a = ap.parse_args()
    out = os.path.join(a.out, a.date)
    for tag, var in ((("", VARIABLE),) + (LAYERS if a.layers else ()) + (WEATHER if a.weather else ())):
        st = open_store(var)
        if st is None:
            continue
        field, lat, lon, note = st
        fetch(a.date, a.years, out, field, lat, lon, note, days=a.days, tag=tag, workers=max(1, a.workers),
              window=a.window)
    print("done. Output in", out)


if __name__ == "__main__":
    main()
