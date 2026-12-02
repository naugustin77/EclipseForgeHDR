"""Build src/eclipseforgehdr/eclipse_cities.json: the places inside each
bundled path of totality (eclipses.ECLIPSES), for the site form's city list.

Source: GeoNames (geonames.org, CC BY 4.0), the public dump at
https://download.geonames.org/export/dump/ -- three files, in one folder:

    cities1000.zip         populated places of 1000 inhabitants or more
    admin1CodesASCII.txt   names of the first-order regions (states, provinces)
    countryInfo.txt        country names

Kept: every place where eclipses.local() says total, with population >=
POP_MIN, every national capital and seat of a first-order region, plus the
TOP_PER_COUNTRY largest of each country (so small countries in the path are
not empty), plus places asked for by name (ALWAYS).

    python3 tools/build_eclipse_cities.py ~/Tools/efhdr_downloads/geonames
"""
import io, json, os, sys, zipfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from eclipseforgehdr import eclipses as E

POP_MIN = 20000                 # 50000 until 2026-10-10: Soria (39 000, 1:42 of totality) was missing
TOP_PER_COUNTRY = 3
ALWAYS = {("Thuwal", "Asia/Riyadh"), ("Al Lith", "Asia/Riyadh")}   # added by hand, 2026-10-10
CAPITALS = {"PPLC", "PPLA"}     # national capital, seat of a first-order region


def _lines(path):
    if path.endswith(".zip"):
        z = zipfile.ZipFile(path)
        name = [n for n in z.namelist() if n.endswith(".txt")][0]
        return io.TextIOWrapper(z.open(name), encoding="utf-8")
    return open(path, encoding="utf-8")


def read_places(folder):
    """GeoNames' cities file: one row per place (tab-separated; the columns
    are listed in the dump's readme)."""
    out = []
    for line in _lines(os.path.join(folder, "cities1000.zip")):
        f = line.rstrip("\n").split("\t")
        if len(f) < 19:
            continue
        try:
            pop = int(f[14] or 0)
            lat, lon = float(f[4]), float(f[5])
        except ValueError:
            continue
        elev = f[15].strip()
        dem = f[16].strip()
        h = int(elev) if elev.lstrip("-").isdigit() else (int(dem) if dem.lstrip("-").isdigit() else 0)
        if h < -500:                    # the elevation model's "no data"
            h = 0
        out.append(dict(name=f[1], ascii=f[2], cc=f[8], admin1=f[10], code=f[7], pop=pop,
                        lat=lat, lon=lon, alt=h, tz=f[17]))
    return out


def read_admin1(folder):
    names = {}
    for line in _lines(os.path.join(folder, "admin1CodesASCII.txt")):
        f = line.rstrip("\n").split("\t")
        if len(f) >= 2:
            names[f[0]] = f[1]
    return names


def read_countries(folder):
    names = {}
    for line in _lines(os.path.join(folder, "countryInfo.txt")):
        if line.startswith("#") or not line.strip():
            continue
        f = line.rstrip("\n").split("\t")
        if len(f) >= 5:
            names[f[0]] = f[4]
    return names


def main(folder):
    folder = os.path.expanduser(folder)
    L = [o for o in read_places(folder) if o["pop"] > 0 and o["tz"]]
    admin1 = read_admin1(folder)
    names = read_countries(folder)
    out = {}
    for date in E.ECLIPSES:
        inpath = []
        for o in L:
            r = E.local(date, o["lat"], o["lon"], max(o["alt"], 0))
            if not r["total"]:
                continue
            cc = o["cc"]
            off = E.utc_offset_h(o["tz"], date, r["mid_ut"])
            inpath.append(dict(name=o["name"], state=admin1.get(f"{cc}.{o['admin1']}", ""),
                               country=names.get(cc, cc), cc=cc,
                               lat=round(o["lat"], 5), lon=round(o["lon"], 5), height_m=int(o["alt"]),
                               tz=o["tz"], pop=o["pop"], utc_offset=off,
                               mid_ut=E.hms(r["mid_ut"]), mid_local=E.hms(r["mid_ut"] + (off or 0.0)),
                               duration_s=round(r["duration_s"], 1), sun_alt=round(r["sun_alt"], 1),
                               _t=r["mid_ut"], _cap=o["code"] in CAPITALS,
                               _ascii=o["ascii"]))
        keep = set()
        bycc = {}
        for c in inpath:
            bycc.setdefault(c["cc"], []).append(c)
        for cc, lst in bycc.items():
            for c in sorted(lst, key=lambda c: -c["pop"])[:TOP_PER_COUNTRY]:
                keep.add(id(c))
        sel = [c for c in inpath if c["pop"] >= POP_MIN or id(c) in keep or c.get("_cap")
               or (c["name"], c["tz"]) in ALWAYS or (c["_ascii"], c["tz"]) in ALWAYS]
        # countries in the order the shadow reaches them, places by name
        first = {cc: min(c["_t"] for c in lst) for cc, lst in bycc.items()}
        sel.sort(key=lambda c: (first[c["cc"]], c["country"], c["name"]))
        for c in sel:
            c.pop("_t"); c.pop("_cap"); c.pop("_ascii")
        out[date] = sel
        print(date, len(inpath), "in the path,", len(sel), "kept")
    dst = os.path.join(os.path.dirname(E.__file__), "eclipse_cities.json")
    json.dump(out, open(dst, "w"), ensure_ascii=False, separators=(",", ":"))
    print("written", dst, os.path.getsize(dst), "bytes")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "~/Tools/efhdr_downloads/geonames")
