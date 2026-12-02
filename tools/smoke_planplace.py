"""Smoke test of planplace.py: a place from typed coordinates or a map link
(the Plan tab's field).

  * coordinates in the ways people write them are read, with the letters
    N, S, E, W deciding the order; texts that are not a pair of coordinates
    are not read;
  * the link forms of the common web maps give their place, a marked place
    before the map's centre, with the name in the link;
  * a short link is followed through its forwards (a stand-in here, no
    connection), stays with the service's own hosts, and says so when the
    address it leads to has no coordinates.

Run:  python tools/smoke_planplace.py
"""
import os
import sys

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from eclipseforgehdr import planplace as P  # noqa: E402

LAT, LON = 21.4858, 39.1925

GOOD = [
    ("21.4858, 39.1925", LAT, LON), ("21.4858 39.1925", LAT, LON), ("21.4858,39.1925", LAT, LON),
    ("21,4858 39,1925", LAT, LON), ("21,4858; 39,1925", LAT, LON), ("21.4858; 39.1925", LAT, LON),
    ("21.4858 N 39.1925 E", LAT, LON), ("N 21.4858, E 39.1925", LAT, LON), ("39.1925E 21.4858N", LAT, LON),
    ("21.4858° N, 39.1925° E", LAT, LON), ("lat 21.4858 lon 39.1925", LAT, LON),
    ("Latitude: 21.4858, Longitude: 39.1925", LAT, LON),
    ("21°29'08.9\"N 39°11'33.0\"E", 21.485806, 39.1925), ("21 29 8.9 N 39 11 33 E", 21.485806, 39.1925),
    ("21° 29.148' N, 39° 11.55' E", 21.4858, 39.1925), ("21 29 8.9, 39 11 33", 21.485806, 39.1925),
    ("-33.8568, 151.2153", -33.8568, 151.2153), ("33°51'24.5\"S 151°12'55.1\"E", -33.856806, 151.215306),
    ("33.8568 S, 151.2153 E", -33.8568, 151.2153), ("40.4168, -3.7038", 40.4168, -3.7038),
    ("40°25'00.5\"N 3°42'13.7\"W", 40.416806, -3.703806), ("−33.8568 151.2153", -33.8568, 151.2153),
    ("0, 0", 0.0, 0.0), ("89.9 179.9", 89.9, 179.9),
]
BAD = ["", "21.4858", "Al Lith", "21.4858, 39.1925, 12", "95, 39", "21.4858, 239", "21 N 39 N", "21 N 39", "-21 S 39 E",
       "21 75 0 N 39 0 0 E", "21.5 30 N 39 E", "1 2 3", "12 34 56 78 90", "N 21 E", "meet at 21, 39"]
LINKS = [
    ("https://www.google.com/maps/@21.4858,39.1925,12z", LAT, LON, ""),
    ("https://www.google.com/maps/place/Al+Lith/@20.15,40.27,11z/data=!3m1!4b1!4m6!3m5!1s0x15:0x2!8m2!3d21.4858!4d39.1925!16s",
     LAT, LON, "Al Lith"),
    ("https://www.google.com/maps/place/Al+Lith/@20.15,40.27,11z", 20.15, 40.27, "Al Lith"),
    ("https://www.google.com/maps?q=21.4858,39.1925", LAT, LON, ""),
    ("https://maps.google.com/?q=loc:21.4858,39.1925&z=12", LAT, LON, ""),
    ("https://www.google.com/maps/search/?api=1&query=21.4858%2C39.1925", LAT, LON, ""),
    ("https://www.google.com/maps/search/21.4858,+39.1925?entry=tts", LAT, LON, ""),
    ("https://www.google.com/maps/place/21%C2%B029'08.9%22N+39%C2%B011'33.0%22E/@21.4858,39.1925,17z", LAT, LON, ""),
    ("https://www.google.com/maps/dir/?api=1&destination=21.4858,39.1925", LAT, LON, ""),
    ("google.com/maps/@-33.8568,151.2153,15z", -33.8568, 151.2153, ""),
    ("https://maps.apple.com/?ll=21.4858,39.1925&q=Pin", LAT, LON, ""),
    ("https://www.openstreetmap.org/#map=12/21.4858/39.1925", LAT, LON, ""),
    ("https://www.openstreetmap.org/?mlat=21.4858&mlon=39.1925#map=5/10.0/10.0", LAT, LON, ""),
    ("https://www.bing.com/maps?cp=21.4858~39.1925&lvl=12", LAT, LON, ""),
    ("geo:21.4858,39.1925?z=12", LAT, LON, ""),
]
NO_PLACE = ["https://www.google.com/maps", "https://maps.google.com/?q=Al+Lith&ftid=0x15c3:0x2", "https://example.org/21.4858,39.1925x"]


def near(p, lat, lon):
    return p is not None and abs(p["lat"] - lat) < 2e-6 and abs(p["lon"] - lon) < 2e-6


def main():
    for t, lat, lon in GOOD:
        assert near(P.parse_coordinates(t), lat, lon), (t, P.parse_coordinates(t))
        r = P.parse(t, online=False)
        assert r["ok"] and r["how"] == "coordinates", (t, r)
    for t in BAD:
        assert P.parse_coordinates(t) is None, (t, P.parse_coordinates(t))
        assert not P.parse(t, online=False)["ok"], t
    for t, lat, lon, name in LINKS:
        p = P.parse_link(t)
        assert near(p, lat, lon) and p["name"] == name, (t, p)
        r = P.parse(t, online=False)
        assert r["ok"] and r["how"] == "link", (t, r)
    for t in NO_PLACE:
        assert P.parse_link(t) is None, (t, P.parse_link(t))
        assert not P.parse(t, online=False)["ok"]
    # short links: the forwards are a stand-in
    short = "https://maps.app.goo.gl/AbCdEf123"
    assert P.is_short_link(short) and P.is_short_link("goo.gl/maps/xyz") and not P.is_short_link("https://www.google.com/maps")
    assert not P.parse(short, online=False)["ok"]
    hops = {short: "https://consent.google.com/m?continue=https%3A%2F%2Fwww.google.com%2Fmaps%2Fplace%2FAl%2BLith%2F%4021.4858%2C39.1925%2C12z&gl=DE",
            "https://maps.app.goo.gl/named": "https://maps.google.com/?q=Al+Lith&ftid=0x15c3:0x2",
            "https://maps.app.goo.gl/away": "https://example.org/@21.4858,39.1925,12z",
            "https://maps.app.goo.gl/plain": "http://www.google.com/maps/@21.4858,39.1925,12z",
            "https://maps.app.goo.gl/two": "https://goo.gl/maps/second", "https://goo.gl/maps/second": "https://www.google.de/maps/@21.4858,39.1925,12z"}
    asked = []

    def fwd(u):
        asked.append(u)
        return hops.get(u)
    r = P.parse(short, forward_of=fwd)
    assert r["ok"] and near(r, LAT, LON) and r["name"] == "Al Lith", r
    r = P.parse("https://maps.app.goo.gl/two", forward_of=fwd)
    assert r["ok"] and near(r, LAT, LON), r
    r = P.parse("https://maps.app.goo.gl/named", forward_of=fwd)
    assert not r["ok"] and "no coordinates" in r["error"], r
    n = len(asked)
    for bad in ("https://maps.app.goo.gl/away", "https://maps.app.goo.gl/plain"):
        r = P.parse(bad, forward_of=fwd)
        assert not r["ok"] and "somewhere else" in r["error"], r
    assert asked[n:] == ["https://maps.app.goo.gl/away", "https://maps.app.goo.gl/plain"]     # the other host is never asked

    def down(u):
        raise OSError("no connection")
    r = P.parse(short, forward_of=down)
    assert not r["ok"] and "could not be looked up" in r["error"], r
    assert asked.count("https://example.org/@21.4858,39.1925,12z") == 0
    print(f"{len(GOOD)} ways of writing coordinates read, {len(BAD)} texts refused, {len(LINKS)} link forms read, "
          f"{len(NO_PLACE)} links without a place refused; short links: forwarded, consent page, name only, other host, no connection")
    print("smoke_planplace: ok")


if __name__ == "__main__":
    main()
