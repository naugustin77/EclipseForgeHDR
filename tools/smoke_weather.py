"""Smoke test of the weather statistics for the Plan tab: the tool that makes
them (tools/cloudstats/weather_statistics.py) and the app's reader
(weatherstats.py).

  * humidity from temperature and dew point; a value at a cell's time of
    mid-eclipse lies between the two hourly fields around it; a missing
    field leaves no value;
  * the reader gives a place its cell's statistics in degrees Celsius, per
    cent, metres a second and degrees, for the choice of days and years
    asked for, and nothing outside the corridor.

Run:  python tools/smoke_weather.py
"""
import os
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "cloudstats"))
import weather_statistics as WT  # noqa: E402
from eclipseforgehdr import cloudstats as CS  # noqa: E402
from eclipseforgehdr import weatherstats as WS  # noqa: E402


def main():
    assert abs(float(WT.humidity(30.0, 30.0)) - 100.0) < 1e-6 and abs(float(WT.humidity(30.0, 18.4)) - 50.0) < 1.0
    # two cells, mid-eclipse at 10.25 and 11.5 UT; hourly fields 300, 310, 320 tenths at 10, 11, 12 UT
    times = np.array(["2024-08-02T10:00", "2024-08-02T11:00", "2024-08-02T12:00", "2024-08-03T10:00"])
    val = np.zeros((4, 2, 2), np.int16)
    val[0], val[1], val[2], val[3] = 300, 310, 320, 400
    got = WT.at_mid(val, times, 2024, "2027-08-02", np.array([0, 1]), np.array([0, 1]), np.array([0, 1]), np.array([10.25, 11.5]))
    assert abs(got[0, 0] - 30.25) < 1e-4 and abs(got[0, 1] - 31.5) < 1e-4, got
    assert np.isnan(got[1]).all()                            # the second day has one field only
    val[1, 0, 0] = WT.NONE
    assert np.isnan(WT.at_mid(val, times, 2024, "2027-08-02", np.array([0]), np.array([0]), np.array([0]), np.array([10.25]))[0, 0])
    # the reader, on a made-up file: 2 choices of days, 2 of years, 3 cells of a 2 x 3 grid
    d = tempfile.mkdtemp()
    sh = (2, 2, 3)
    a = lambda v, t: np.full(sh, v, t)                       # noqa: E731
    t_med = a(350, np.int16)
    t_med[1, 0, 2] = 412
    wd = a(123, np.uint8)
    np.savez(os.path.join(d, "weather_2099-01-01.npz"), date="2099-01-01", years=np.arange(2005, 2026), days=np.array([5, 10]),
             year_choices=np.array(["recent", "all"]), recent=10, n=np.array([[110, 231], [210, 441]]),
             lat=np.array([20.0, 19.75], np.float32), lon=np.array([40.0, 40.25, 40.5], np.float32),
             iy=np.array([0, 0, 1]), ix=np.array([0, 1, 2]), credit="credit", source="source",
             t_med=t_med, t_lo=a(330, np.int16), t_hi=a(372, np.int16), rh_med=a(56, np.uint8),
             ws_med=a(56, np.int16), ws_hi=a(72, np.int16), wd=wd, steady=a(87, np.uint8))
    CS.USER_DIR = d
    WS._CACHE.clear()
    w = WS.at_place("2099-01-01", 19.8, 40.45)
    assert w["t_med"] == 41.2 and w["t_lo"] == 33.0 and w["rh_med"] == 56 and w["ws_med"] == 5.6 and w["wd"] == 246.0, w
    assert w["days"] == 10 and w["years_choice"] == "recent" and w["years"] == [2016, 2025] and w["n"] == 210
    w = WS.at_place("2099-01-01", 20.0, 40.0, days=5, years="all")
    assert abs(w["t_med"] - 35.0) < 1e-9 and w["years"] == [2005, 2025] and w["n"] == 231 and w["days"] == 5
    assert WS.at_place("2099-01-01", 19.75, 40.0) is None and WS.at_place("2099-01-01", 60.0, 40.0) is None
    assert WS.at_place("2098-01-01", 20.0, 40.0) is None
    print("humidity, the value at mid-eclipse, a missing field; the reader's cell, choices and units")
    print("smoke_weather: ok")


if __name__ == "__main__":
    main()
