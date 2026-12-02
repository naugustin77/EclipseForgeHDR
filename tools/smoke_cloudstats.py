"""Smoke test for cloudstats.py: a small made-up file with known days.

  * the fixed choices follow what the file reaches;
  * clear share, free of low and middle cloud, mean and high cover come out
    as counted by hand, for each choice of days and years;
  * a place gives its cell, its statistics and its daily values; a place
    outside the corridor gives None;
  * with a real file beside the module (cloud_2027-08-02.npz): it loads and
    the Sahara is clearer than the Arabian mountains.

Run: python tools/smoke_cloudstats.py
"""
import os
import sys
import tempfile

import numpy as np

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from eclipseforgehdr import cloudstats as CS  # noqa: E402


def main():
    lat = np.arange(30.0, 27.9, -0.25).astype(np.float32)          # 9 rows
    lon = np.arange(10.0, 13.1, 0.25).astype(np.float32)           # 13 columns
    iy, ix = np.nonzero(np.ones((9, 13), bool) & (np.arange(13)[None, :] < 10))    # the 3 easternmost columns lie outside
    years = np.arange(2010, 2022)                                  # 12 years
    offs = np.arange(-10, 11)
    ny, nd, nc = len(years), len(offs), len(iy)
    total = np.zeros((ny, nd, nc), np.uint8)
    total[:, np.abs(offs) <= 5] = 100                              # overcast within 5 days of the date, clear outside
    total[-10:, :, 0] = 10                                         # cell 0: clear throughout the last 10 years
    total[:2, :, 0] = 100                                          # ... and overcast in the 2 years before
    total[3, 4, 5] = 255                                           # one day without a value
    lowmid = (total // 2).astype(np.uint8)
    high = np.full_like(total, 30)
    with tempfile.TemporaryDirectory() as d:
        CS.USER_DIR = d
        CS._CACHE.clear()
        np.savez_compressed(os.path.join(d, "cloud_2099-01-01.npz"), date="2099-01-01", years=years.astype(np.int16),
                            day_offsets=offs.astype(np.int16), lat=lat, lon=lon, iy=iy.astype(np.uint16), ix=ix.astype(np.uint16),
                            mid_ut=np.full(nc, 10.5, np.float32), dist_km=np.zeros(nc, np.float32), total=total, lowmid=lowmid, high=high)
        assert "2099-01-01" in CS.available()
        ch = CS.choices("2099-01-01")
        assert ch["days"] == [5, 10] and ch["years"] == ["recent", "all"] and ch["default_days"] == 10, ch
        m = CS.stat_map("2099-01-01", "clear", 10, "all")
        g = m["grid"]
        assert g.shape == (9, 13) and np.isnan(g[:, 10:]).all() and m["n_days"] == 12 * 21
        # a cell with the general pattern: 10 of 21 days clear
        assert abs(g[iy[1], ix[1]] - 100 * 10 / 21) < 1e-3, g[iy[1], ix[1]]
        assert abs(CS.stat_map("2099-01-01", "clear", 5, "all")["grid"][iy[1], ix[1]]) < 1e-6        # +-5 days: never clear
        # cell 0: clear in the last 10 years, overcast in the 2 before
        assert abs(CS.stat_map("2099-01-01", "clear", 10, "recent")["grid"][iy[0], ix[0]] - 100) < 1e-6
        assert abs(CS.stat_map("2099-01-01", "clear", 10, "all")["grid"][iy[0], ix[0]] - 100 * 10 / 12) < 1e-3
        assert abs(CS.stat_map("2099-01-01", "mean", 10, "all")["grid"][iy[1], ix[1]] - 100 * 11 / 21) < 1e-3
        assert abs(CS.stat_map("2099-01-01", "below", 5, "all")["grid"][iy[1], ix[1]]) < 1e-6        # 50 % low and middle cloud
        assert abs(CS.stat_map("2099-01-01", "high", 10, "recent")["grid"][iy[1], ix[1]] - 30) < 1e-6
        # the cell with one day missing counts one day less
        p = CS.at_place("2099-01-01", float(lat[iy[5]]) + 0.05, float(lon[ix[5]]) - 0.05, 10, "all")
        assert p["n_days"] == 12 * 21 - 1 and abs(p["cell_lat"] - lat[iy[5]]) < 1e-6 and p["daily_total"][3][4] is None, p["n_days"]
        assert len(p["daily_total"]) == 12 and len(p["daily_total"][0]) == 21 and p["mid_ut"] == 10.5
        assert CS.at_place("2099-01-01", 29.0, 12.75) is None and CS.at_place("2099-01-01", 50.0, 10.0) is None
        assert CS.stat_map("2000-01-01") is None if CS.load("2000-01-01") is None else True
    print("made-up file: choices, four statistics, recent against all years, a missing day, places inside and outside: ok")
    CS._CACHE.clear()
    CS.USER_DIR = os.path.join(os.path.expanduser("~"), ".eclipseforgehdr", "planning")
    if "2027-08-02" in CS.available():
        ch = CS.choices("2027-08-02")
        m = CS.stat_map("2027-08-02", "clear")
        siwa, abha = CS.at_place("2027-08-02", 29.20, 25.52), CS.at_place("2027-08-02", 18.22, 42.50)
        assert siwa["clear"] > 80 > 30 > abha["clear"], (siwa["clear"], abha["clear"])
        print(f"2027-08-02: {ch['first_year']} to {ch['last_year']}, days {ch['days']}, statistics {ch['stats']}; "
              f"{int(np.isfinite(m['grid']).sum())} cells; clear share Siwa {siwa['clear']:.0f} %, Abha {abha['clear']:.0f} % "
              f"({siwa['n_days']} days, years {siwa['years'][0]} to {siwa['years'][-1]})")
    else:
        print("no file for 2027-08-02 beside the module: real-data check skipped")
    print("smoke_cloudstats: ok")


if __name__ == "__main__":
    main()
