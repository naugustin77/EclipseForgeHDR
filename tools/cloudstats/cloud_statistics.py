"""CLOUD STATISTICS, STEP 2: FROM THE FETCHED FIELDS TO NUMBERS PER PLACE (lab, 2026-11-29).

Input: the yearly files of fetch_cloud_fields.py (hourly total cloud cover of
the ERA5 reanalysis, in percent, round an eclipse's path).

FOR EACH CELL (0.25 degrees, about 25 km):
  * the time of mid-eclipse at that place, from the app's own eclipse code
    (computed on every fourth cell and filled in between: it changes by
    minutes over hundreds of kilometres);
  * for each day of each year, the cloud cover AT THAT TIME OF DAY, taken
    between the two hourly fields that enclose it;
  * from those values (days x years of them):
      mean cloud cover (percent),
      clear share: the percentage of those days with at most CLEAR percent
        of the sky covered,
      overcast share: the percentage with at least OVERCAST percent covered.
WITH THE HEIGHT LAYERS (files ..._low, _mid, _high of fetch --layers): the
cover of low and of middle cloud is combined as if the two overlapped at
random, and a third map is made: the percentage of days with at most CLEAR
percent of the sky under low or middle cloud. High cloud is left out of that
one because the data give its cover but not its thickness: a thin veil and a
thick sheet count alike. The total and this number bracket what matters for
an eclipse.

The mean alone misleads: a place that is clear on half the days and covered
on the other half has the same mean as one under half cover every day.

WHAT THE NUMBERS ARE. Odds from past years, not a forecast. The source is a
weather model's reconstruction on a 25 km grid: cloud tied to coasts and
mountains is smoothed, and thin high cloud counts as cover. The eclipse's own
cooling, which thins heap cloud over land, is not in it. Days next to each
other are not independent, so three years are a test and twenty are a basis.

THE FIXED CHOICES. Days: DAY_CHOICES to each side of the eclipse's calendar
date (as far as the fetched days reach). Years: the last RECENT, or all. The
maps, rasters and pictures are made for DEFAULT_DAYS and the last RECENT
years: the climate has been moving, so the recent years say more about the
next eclipse than the older ones. cloud_<date>_stats.json lists every choice
at the named places.

OUTPUT, beside the input:
  cloud_<date>_stats.npz          the three maps, mid-eclipse time, distance to the path
  cloud_<date>_box.tif            GeoTIFF (WGS84), 5 bands, the whole box
  cloud_<date>_corridor.tif       the same, no value beyond MARGIN_KM from the path
  cloud_<date>_map.png            the two maps of the corridor (needs matplotlib)
  cloud_<date>_centre_line.png    both numbers along the centre line
  cloud_<date>_days_<place>.png   with --place: the day-by-day record at one place
  cloud_<date>_bundle.npz         what the app carries: the daily values of every cell near the path

COLOURS. The same on both maps, in quiet tones: dark to light blue for a
clear sky, green and pale yellow for a low to moderate chance of cloud,
orange and red for a high one. The mean cover runs from blue (none) to red
(all), the clear share from red (never clear) to blue (always clear).

RUN:  python tools/cloudstats/cloud_statistics.py --date 2027-08-02 --dir ~/Tools/efhdr_cloud_data/2027-08-02
"""
import argparse
import glob
import json
import math
import os
import sys

import numpy as np

DAY_CHOICES = (5, 10, 15)   # the fixed choices: days to each side of the eclipse's calendar date ...
DEFAULT_DAYS = 10
RECENT = 10                 # ... and the last RECENT years (the default: the climate of now) or all years fetched
SOURCE = ("ERA5 reanalysis, hourly cloud cover on single levels (total, low, medium, high), 0.25 degrees; "
          "Q. J. R. Meteorol. Soc. 146, 1999-2049 (2020); read from the public ARCO-ERA5 copy")
CREDIT = "Contains modified Copernicus Climate Change Service information (ERA5, CC BY 4.0)."
CLEAR = 20                  # percent of the sky covered: at most this counts as clear
OVERCAST = 80               # at least this counts as overcast
MARGIN_KM = 250.0
R_EARTH_KM = 6371.0
STEP = 4                    # mid-eclipse time computed on every STEP-th cell
BANDS = ("mean cloud cover (%)", f"clear share: days with cover <= {CLEAR} % (%)",
         f"overcast share: days with cover >= {OVERCAST} % (%)", "mid-eclipse (h UT)",
         "distance to the path of totality (km, 0 inside)")
BANDS_LAYERS = ("mean cover of low and middle cloud (%)",
                f"free of low and middle cloud: days with at most {CLEAR} % of it (%)",
                "mean cover of high cloud (%)")


def _eclipses():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))
    os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
    from eclipseforgehdr import eclipses as E
    return E


def load(folder, date, tag=""):
    """(cube[year, day, hour, y, x] uint8, years, hours, lat, lon). tag "":
    the total cover; "low", "mid", "high": one height layer (None if a year
    of it is missing)."""
    files = sorted(glob.glob(os.path.join(folder, f"cloud_{date}_[0-9][0-9][0-9][0-9]{'_' + tag if tag else ''}.npz")))
    if not files:
        if tag:
            return None
        raise SystemExit("no yearly files in " + folder)
    if tag and len(files) != len(glob.glob(os.path.join(folder, f"cloud_{date}_[0-9][0-9][0-9][0-9].npz"))):
        return None
    cubes, years = [], []
    for f in files:
        d = np.load(f)
        key = "cover" if "cover" in d else "tcc"
        arr = d[key]                               # once: every access to an .npz member unpacks all of it
        ts = [str(t) for t in d["times"]]
        hours = sorted({int(t[11:13]) for t in ts})
        days = sorted({t[:10] for t in ts})
        c = np.full((len(days), len(hours)) + arr.shape[1:], 255, np.uint8)
        for i, t in enumerate(ts):
            c[days.index(t[:10]), hours.index(int(t[11:13]))] = arr[i]
        cubes.append(c)
        years.append(int(ts[0][:4]))
        first, last = days[0][5:], days[-1][5:]
        lat, lon = d["lat"].astype(float), d["lon"].astype(float)
    load.span = (first, last)
    return np.stack(cubes), years, hours, lat, lon


def mid_eclipse(date, lat, lon, step=STEP):
    """Mid-eclipse (hours UT) at every cell: computed on a coarse grid and
    filled in linearly."""
    E = _eclipses()
    iy = sorted(set(list(range(0, len(lat), step)) + [len(lat) - 1]))
    ix = sorted(set(list(range(0, len(lon), step)) + [len(lon) - 1]))
    g = np.full((len(iy), len(ix)), np.nan)
    for a, i in enumerate(iy):
        for b, j in enumerate(ix):
            try:
                g[a, b] = float(E.local(date, float(lat[i]), float(lon[j]))["mid_ut"])
            except Exception:
                pass
    if np.isnan(g).any():                      # a place without any eclipse: nearest value along the row
        for a in range(g.shape[0]):
            ok = np.where(np.isfinite(g[a]))[0]
            if ok.size:
                g[a] = np.interp(np.arange(g.shape[1]), ok, g[a, ok])
    rows = np.empty((len(iy), len(lon)))
    for a in range(len(iy)):
        rows[a] = np.interp(np.arange(len(lon)), ix, g[a])
    out = np.empty((len(lat), len(lon)))
    for j in range(len(lon)):
        out[:, j] = np.interp(np.arange(len(lat)), iy, rows[:, j])
    return out


def at_time(cube, hours, mid):
    """cube[year, day, hour, y, x] -> values[year, day, y, x] (float percent,
    NaN where missing) at each cell's own time of day."""
    h = np.clip(mid, hours[0], hours[-1]) - hours[0]
    k = np.clip(np.floor(h).astype(int), 0, len(hours) - 2)
    f = (h - k).astype(np.float32)
    out = np.empty(cube.shape[:2] + mid.shape, np.float32)
    for q in range(len(hours) - 1):                # the cells whose time lies between field q and q + 1
        sel = k == q
        if not sel.any():
            continue
        lo = cube[:, :, q][:, :, sel]
        hi = cube[:, :, q + 1][:, :, sel]
        v = lo.astype(np.float32) * (1 - f[sel]) + hi.astype(np.float32) * f[sel]
        v[(lo == 255) | (hi == 255)] = np.nan
        out[:, :, sel] = v
    return out


def path_distance(date, lat, lon):
    """Distance (km) of every cell centre to the path of totality, 0 inside."""
    from matplotlib.path import Path
    E = _eclipses()
    p = E.path(date)
    ring = (p["north"] + p.get("end_cap", [])[::1] + p["south"][::-1] + p.get("start_cap", [])[::-1])
    ring = np.array(ring + ring[:1], float)                       # [lat, lon]
    # which way the caps run is not promised: take the order that gives the larger area
    def area(r):
        return abs(np.sum(r[:-1, 1] * r[1:, 0] - r[1:, 1] * r[:-1, 0])) / 2
    alt = (p["north"] + p.get("end_cap", [])[::-1] + p["south"][::-1] + p.get("start_cap", []))
    alt = np.array(alt + alt[:1], float)
    if area(alt) > area(ring):
        ring = alt
    dense = []
    for a, b in zip(ring[:-1], ring[1:]):
        n = max(1, int(math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0]))) * 111.2 / 5.0))
        t = np.linspace(0, 1, n, endpoint=False)[:, None]
        dense.append(a + (b - a) * t)
    dense = np.vstack(dense)
    LA, LO = np.meshgrid(lat, lon, indexing="ij")
    inside = Path(ring[:, ::-1]).contains_points(np.c_[LO.ravel(), LA.ravel()]).reshape(LA.shape)
    def unit(la, lo):
        la, lo = np.radians(la), np.radians(lo)
        return np.c_[np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)].astype(np.float32)
    P, Q = unit(LA.ravel(), LO.ravel()), unit(dense[:, 0], dense[:, 1])
    best = np.full(len(P), -1.0, np.float32)
    for s in range(0, len(P), 4000):
        best[s:s + 4000] = (P[s:s + 4000] @ Q.T).max(axis=1)
    d = (np.arccos(np.clip(best, -1, 1)) * R_EARTH_KM).reshape(LA.shape)
    d[inside] = 0.0
    return d, ring


def statistics(vals):
    """vals[year, day, y, x] -> mean, clear share, overcast share (percent), n."""
    v = vals.reshape((-1,) + vals.shape[2:])
    n = np.isfinite(v).sum(0)
    with np.errstate(invalid="ignore"):
        mean = np.nanmean(v, 0)
        clear = 100.0 * np.nansum(v <= CLEAR, 0) / np.maximum(n, 1)
        over = 100.0 * np.nansum(v >= OVERCAST, 0) / np.maximum(n, 1)
    for a in (mean, clear, over):
        a[n == 0] = np.nan
    return mean, clear, over, n


def _xml(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def write_geotiff(fp, bands, lat, lon, names):
    """float32 GeoTIFF in WGS84; lat north to south and lon west to east are
    cell centres on a regular grid."""
    import tifffile
    dy, dx = abs(float(lat[1] - lat[0])), abs(float(lon[1] - lon[0]))
    data = np.stack([np.asarray(b, np.float32) for b in bands])
    meta = "<GDALMetadata>" + "".join(
        f'<Item name="DESCRIPTION" sample="{i}" role="description">{_xml(n)}</Item>' for i, n in enumerate(names)) \
        + "</GDALMetadata>"
    tifffile.imwrite(fp, data, photometric="minisblack", planarconfig="separate", compression="deflate",
                     metadata=None, extratags=[
                         (33550, "d", 3, (dx, dy, 0.0), False),
                         (33922, "d", 6, (0.0, 0.0, 0.0, float(lon[0]) - dx / 2, float(lat[0]) + dy / 2, 0.0), False),
                         (34735, "H", 16, (1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326), False),
                         (42112, "s", 0, meta, False),
                         (42113, "s", 0, "nan", False)])


GOOD, BAD = "#2b5c8a", "#b9483a"          # the two ends of both colour scales
# from a clear sky to a covered one, in quiet tones: dark blue, light blue,
# green, pale yellow, orange, red (2026-11-29)
STEPS = ["#2b5c8a", "#9cc4de", "#a9cf9a", "#f1e9b0", "#e3a15a", "#b9483a"]
# the words beside the numbers of the colour bars (2026-11-29): a share
# of days reads never .. always, with green (60 %) as "often"; mean cover
# ends in "overcast"
SHARE_WORDS = {0: "never", 20: "rarely", 40: "sometimes", 60: "often", 80: "mostly", 100: "always"}
COVER_WORDS = {0: "clear", 20: "", 40: "", 50: "half covered", 60: "", 80: "", 100: "overcast"}
WANTED = ("Cadiz", "Tangier", "Oran", "Sfax", "Benghazi", "Assiut", "Luxor", "Jeddah", "Al Lith",
          "Abha", "Sanaa", "Bosaso")        # places named if the bundled list has them


def _scale(reverse=False):
    """One colour scale for both maps, so that the same colour means the same
    thing: blue = clear sky, green and pale yellow = low to moderate chance
    of cloud, orange and red = high. Mean cover runs blue (0 %) to red
    (100 %); the clear share runs the other way, red (never clear) to blue
    (always clear)."""
    from matplotlib.colors import LinearSegmentedColormap
    return LinearSegmentedColormap.from_list("efhdr_cloud", STEPS[::-1] if reverse else STEPS)


def picture(fp, date, mean, clear, dist, mid, lat, lon, ring, n_years, years, places, span="", below=None):
    """The maps of the corridor: mean cover, clear share and, with the height
    layers (below), the share of days free of low and middle cloud. Same
    colours, same meaning on all."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import patheffects
    E = _eclipses()
    p = E.path(date)
    ext = (lon[0] - 0.125, lon[-1] + 0.125, lat[-1] - 0.125, lat[0] + 0.125)
    npan = 3 if below is not None else 2
    fig, axs = plt.subplots(npan, 1, figsize=(15, 6.1 * npan), dpi=110)
    panels = [
        (axs[0], mean, "Mean cloud cover (%)", _scale(), "mean cloud cover (%)", COVER_WORDS,
         "How much of the sky was covered on average, at the time of day of mid-eclipse."),
        (axs[1], clear, f"Clear share (%)", _scale(True), "clear share (% of days)", SHARE_WORDS,
         f"On how many of the days the sky was clear (at most {CLEAR} % of it covered) at that time of day. "
         "This is not the mean turned round: a mean cover of 50 % can be\nhalf the days clear and half overcast "
         "(clear share 50 %), or half the sky covered every day (clear share 0 %). For choosing a place, this is the number to look at.")]
    if below is not None:
        panels.append(
            (axs[2], below, "Free of low and middle cloud (%)", _scale(True),
             "free of low and middle cloud (% of days)", SHARE_WORDS,
             f"On how many of the days at most {CLEAR} % of the sky had low or middle cloud at that time of day. High cloud may still have "
             "been there on those days: the data say how much\nof the sky it covered, not whether it was a thin veil or a thick sheet. "
             "The truth for an eclipse lies between this map and the clear share above."))
    for ax, a, ttl, cm, cbl, words, expl in panels:
        a = np.where(dist <= MARGIN_KM, a, np.nan)
        im = ax.imshow(a, extent=ext, origin="upper", cmap=cm, vmin=0, vmax=100, aspect="auto", interpolation="nearest")
        for k, st in (("north", "-"), ("south", "-"), ("central", "--")):
            q = np.array(p[k], float)
            ax.plot(q[:, 1], q[:, 0], st, color="#111111", lw=1.0 if k != "central" else 0.7)
        for name, la, lo in places:
            ax.plot(lo, la, "o", ms=3.5, mfc="w", mec="k", mew=0.6)
            ax.annotate(name, (lo, la), xytext=(4, 3), textcoords="offset points", fontsize=8, color="w",
                        path_effects=[patheffects.withStroke(linewidth=2.2, foreground="k")])
        ax.set_facecolor("#20242c")
        ax.set_title(ttl, fontsize=12, loc="left", pad=30 if "\n" in expl else 18, fontweight="bold")
        ax.text(0, 1.012, expl, transform=ax.transAxes, fontsize=8.5, va="bottom", linespacing=1.3)
        ax.set_xlabel("longitude (deg east)"); ax.set_ylabel("latitude (deg north)")
        ax.grid(color="w", alpha=0.15, lw=0.5)
        cb = fig.colorbar(im, ax=ax, pad=0.01, fraction=0.025)
        cb.set_ticks(sorted(words))
        cb.set_ticklabels([f"{v}  {words[v]}".rstrip() for v in sorted(words)], fontsize=8.5)
        cb.set_label(cbl, fontsize=8)
    fig.suptitle(f"Cloud statistics for the total eclipse of {date}: path of totality (black) with {MARGIN_KM:.0f} km to each side.  "
                 f"{span}",
                 fontsize=10, x=0.01, ha="left")
    fig.text(0.01, 0.005, "Odds from past years, not a forecast. ERA5 weather-model reconstruction on a 25 km grid: cloud tied to coasts "
             "and mountains is smoothed. Contains modified Copernicus Climate Change Service information.", fontsize=8)
    fig.tight_layout(rect=(0, 0.015, 1, 0.97 if npan == 2 else 0.975))
    fig.savefig(fp)
    plt.close(fig)


def profile(fp, date, mean, clear, lat, lon, n_years, years, places, lon_from=None, lon_to=None, span="",
            below=None, high=None):
    """Mean cover and clear share along the centre line, against longitude."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    c = np.array(_eclipses().path(date)["central"], float)
    c = c[np.argsort(c[:, 1])]
    if lon_from is not None:
        c = c[(c[:, 1] >= lon_from) & (c[:, 1] <= lon_to)]
    xs = np.arange(c[0, 1], c[-1, 1], 0.125)
    la = np.interp(xs, c[:, 1], c[:, 0])
    iy = np.clip(np.rint((lat[0] - la) / abs(lat[1] - lat[0])).astype(int), 0, len(lat) - 1)
    ix = np.clip(np.rint((xs - lon[0]) / abs(lon[1] - lon[0])).astype(int), 0, len(lon) - 1)
    m, cl = mean[iy, ix], clear[iy, ix]
    fig, ax = plt.subplots(figsize=(15, 6.2), dpi=110)
    ax.fill_between(xs, 0, cl, color=GOOD, alpha=0.25, lw=0)
    ax.plot(xs, cl, color=GOOD, lw=2.0, label=f"clear share: days with at most {CLEAR} % of the sky covered")
    ax.plot(xs, m, color=BAD, lw=1.6, label="mean cloud cover")
    if below is not None:
        ax.plot(xs, below[iy, ix], color=GOOD, lw=1.3, ls=(0, (5, 2)),
                label=f"free of low and middle cloud: days with at most {CLEAR} % of it (high cloud may be there)")
    if high is not None:
        ax.plot(xs, high[iy, ix], color="#8a8a8a", lw=1.1, label="mean cover of high cloud alone")
    shown = sorted((q for q in places if xs[0] <= q[2] <= xs[-1] and abs(q[1] - np.interp(q[2], xs, la)) < 1.2),
                   key=lambda q: q[2])
    for k, (name, pla, plo) in enumerate(shown):
        v = float(np.interp(plo, xs, cl))
        ax.plot([plo], [v], "o", ms=5, mfc="w", mec="k", zorder=5)
        ax.annotate(name, (plo, v), xytext=(0, 10 if k % 2 == 0 else 24), textcoords="offset points", ha="center",
                    fontsize=9, arrowprops=dict(arrowstyle="-", lw=0.5, color="#555") if k % 2 else None)
    ax.set_ylim(0, 118); ax.set_yticks(range(0, 101, 20)); ax.set_xlim(xs[0], xs[-1])
    ax.set_xlabel("longitude along the centre line (deg east)"); ax.set_ylabel("percent")
    ax.grid(alpha=0.25); ax.legend(loc="upper right", fontsize=8.5, framealpha=0.92)
    ax.set_title(f"Along the centre line of {date}, at the time of day of mid-eclipse.  {span}", fontsize=10, loc="left")
    fig.text(0.01, 0.005, "Odds from past years, not a forecast. ERA5 weather-model reconstruction on a 25 km grid: cloud tied to coasts "
             "and mountains is smoothed. Contains modified Copernicus Climate Change Service information.", fontsize=8)
    fig.tight_layout(rect=(0, 0.02, 1, 1))
    fig.savefig(fp)
    plt.close(fig)


def _cell_days(folder, date, la, lo):
    """For the cell holding (la, lo): dict of arrays [year, day] in percent
    at the place's time of mid-eclipse (total; low, mid, high when the layer
    files are there), with years, the days as MM-DD, the cell's centre and the time."""
    cube, years, hours, lat, lon = load(folder, date)
    span = load.span
    i, j = int(np.argmin(np.abs(lat - la))), int(np.argmin(np.abs(lon - lo)))
    mid = np.array([[float(_eclipses().local(date, float(lat[i]), float(lon[j]))["mid_ut"])]])
    out = {"total": at_time(cube[:, :, :, i:i + 1, j:j + 1], hours, mid)[:, :, 0, 0]}
    for t in ("low", "mid", "high"):
        L = load(folder, date, t)
        if L is not None:
            out[t] = at_time(L[0][:, :, :, i:i + 1, j:j + 1], hours, mid)[:, :, 0, 0]
    d0 = np.datetime64(f"2001-{span[0]}")
    days = [str(d0 + np.timedelta64(k, "D"))[5:] for k in range(out["total"].shape[1])]
    return out, years, days, (float(lat[i]), float(lon[j])), float(mid[0, 0])


def day_by_day(fp, folder, date, name, la, lo):
    """The record at one place: a row for each year, a cell for each day,
    coloured by the cloud at the time of day of mid-eclipse. Upper half of a
    cell: all cloud. Lower half (with the height layers): low and middle
    cloud only."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    v, years, days, (cla, clo), mid = _cell_days(folder, date, la, lo)
    tot = v["total"]
    lm = 100.0 * (1.0 - (1.0 - v["low"] / 100.0) * (1.0 - v["mid"] / 100.0)) if "low" in v and "mid" in v else None
    ny, nd = tot.shape
    cm = _scale()
    fig, ax = plt.subplots(figsize=(max(11.0, 0.42 * nd + 5.2), 0.42 * ny + 2.9), dpi=110)
    for r in range(ny):
        y = ny - 1 - r if False else r                      # oldest year at the top
        for c in range(nd):
            if np.isfinite(tot[r, c]):
                ax.add_patch(Rectangle((c, y), 1, 0.5 if lm is not None else 1, color=cm(tot[r, c] / 100.0), lw=0))
            if lm is not None and np.isfinite(lm[r, c]):
                ax.add_patch(Rectangle((c, y + 0.5), 1, 0.5, color=cm(lm[r, c] / 100.0), lw=0))
        n = int(np.isfinite(tot[r]).sum())
        txt = f"{int((tot[r] <= CLEAR).sum())} of {n} clear"
        if lm is not None:
            txt += f", {int((lm[r] <= CLEAR).sum())} free of low and middle cloud"
        ax.text(nd + 0.3, y + 0.5, txt, va="center", fontsize=8.5)
    for c in range(nd + 1):
        ax.plot([c, c], [0, ny], color="w", lw=0.6)
    for r in range(ny + 1):
        ax.plot([0, nd], [r, r], color="w", lw=1.6)
    md = date[5:]
    if md in days:
        c = days.index(md)
        ax.add_patch(Rectangle((c, 0), 1, ny, fill=False, ec="k", lw=1.8, zorder=5))
        ax.text(c + 0.5, -0.25, "eclipse date", ha="center", va="bottom", fontsize=8)
    ax.set_xlim(0, nd); ax.set_ylim(ny, -0.9 if md in days else 0)
    ax.set_yticks(np.arange(ny) + 0.5); ax.set_yticklabels([str(y) for y in years], fontsize=9)
    mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    ax.set_xticks(np.arange(nd) + 0.5); ax.set_xticklabels([f"{int(d[3:])}\n{mon[int(d[:2]) - 1]}" if (k == 0 or d[3:] == "01") else str(int(d[3:])) for k, d in enumerate(days)], fontsize=8)
    ax.tick_params(length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    h, m_ = int(mid), int(round((mid - int(mid)) * 60))
    ok = np.isfinite(tot)
    head = (f"{name}: the sky on each day at {h:02d}:{m_:02d} UT, the time of day of mid-eclipse on {date}.   "
            f"All {int(ok.sum())} days: {100 * float((tot[ok] <= CLEAR).mean()):.0f} % clear")
    if lm is not None:
        head += f", {100 * float((lm[ok] <= CLEAR).mean()):.0f} % free of low and middle cloud"
    ax.set_title(head + ".", fontsize=10, loc="left", pad=12)
    sm = plt.cm.ScalarMappable(cmap=cm, norm=plt.Normalize(0, 100))
    cb = fig.colorbar(sm, ax=ax, orientation="horizontal", fraction=min(0.06, 0.5 / ny), pad=min(0.16, 1.1 / ny), aspect=50)
    cb.set_ticks(sorted(COVER_WORDS)); cb.set_ticklabels([f"{k}  {COVER_WORDS[k]}".rstrip() for k in sorted(COVER_WORDS)], fontsize=8)
    cb.set_label("share of the sky covered (%)" + ("     upper half of each cell: all cloud      lower half: low and middle cloud only"
                                                   if lm is not None else ""), fontsize=8.5)
    fig.text(0.01, 0.005, f"Grid cell centred {abs(cla):.2f}° {'N' if cla >= 0 else 'S'}, {abs(clo):.2f}° {'E' if clo >= 0 else 'W'} (about 25 km). "
             f"Clear: at most {CLEAR} % covered. Past years, not a forecast. ERA5 reanalysis; contains modified Copernicus Climate Change Service information.",
             fontsize=7.5)
    fig.tight_layout(rect=(0, 0.02, 1, 1))
    fig.savefig(fp)
    plt.close(fig)
    return tot, lm, years, days


def places_for(date, lat, lon, dist, n=14):
    """Bundled cities inside the box: the WANTED ones first, then the largest,
    kept apart along the path."""
    try:
        cs = _eclipses().cities(date)
    except Exception:
        return []
    cs = [c for c in cs if lat[-1] < c["lat"] < lat[0] and lon[0] < c["lon"] < lon[-1]]
    cs.sort(key=lambda c: (c["name"] not in WANTED, -float(c.get("pop", 0) or 0)))
    out = []
    for c in cs:
        if c["name"] in WANTED and all(abs(c["lon"] - o[2]) > 0.8 for o in out) \
                or all(abs(c["lon"] - o[2]) > 5.0 for o in out):
            out.append((c["name"], float(c["lat"]), float(c["lon"])))
        if len(out) >= n:
            break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2027-08-02")
    ap.add_argument("--dir", default=None)
    ap.add_argument("--place", nargs="+", default=None, metavar="NAME [LAT LON]",
                    help="only the day-by-day picture for one place: a bundled city's name, or a name with latitude and longitude")
    a = ap.parse_args()
    folder = a.dir or os.path.expanduser(f"~/Tools/efhdr_cloud_data/{a.date}")
    if a.place:
        if len(a.place) >= 3:
            name, la, lo = " ".join(a.place[:-2]), float(a.place[-2]), float(a.place[-1])
        else:
            name = " ".join(a.place)
            c = [c for c in _eclipses().cities(a.date) if c["name"].lower() == name.lower()]
            if not c:
                raise SystemExit(f"no bundled city called {name!r}; give NAME LAT LON")
            name, la, lo = c[0]["name"], float(c[0]["lat"]), float(c[0]["lon"])
        fp = os.path.join(folder, f"cloud_{a.date}_days_{name.replace(' ', '_')}.png")
        day_by_day(fp, folder, a.date, name, la, lo)
        print("written", fp)
        return
    cube, years, hours, lat, lon = load(folder, a.date)
    span0 = load.span
    print(f"{len(years)} years ({years[0]} to {years[-1]}), {cube.shape[1]} days, hours {hours[0]} to {hours[-1]} UT, "
          f"{len(lat)} x {len(lon)} cells, {100 * float((cube == 255).mean()):.2f} % missing")
    mid = mid_eclipse(a.date, lat, lon)
    V = {"total": at_time(cube, hours, mid)}
    del cube
    dist, ring = path_distance(a.date, lat, lon)
    lay = {t: load(folder, a.date, t) for t in ("low", "mid", "high")}
    if all(v is not None for v in lay.values()):
        vl, vm = at_time(lay["low"][0], hours, mid), at_time(lay["mid"][0], hours, mid)
        V["lowmid"] = 100.0 * (1.0 - (1.0 - vl / 100.0) * (1.0 - vm / 100.0))   # the two layers as if they overlap at random
        del vl, vm
        V["high"] = at_time(lay["high"][0], hours, mid)
        print("height layers: used")
    del lay
    # THE FIXED CHOICES: days to each side of the eclipse's calendar date, and
    # the last RECENT years or all of them
    d0 = np.datetime64(f"2001-{span0[0]}")
    offs = np.array([int((d0 + np.timedelta64(k, "D") - np.datetime64(f"2001-{a.date[5:]}")) / np.timedelta64(1, "D"))
                     for k in range(V["total"].shape[1])])
    yrs = np.array(years)
    day_choices = [w for w in DAY_CHOICES if offs.min() <= -w and offs.max() >= w]
    year_choices = (["recent"] if len(years) > RECENT else []) + ["all"]

    def pick(v, w, which):
        ysel = np.arange(len(years))[-RECENT:] if which == "recent" else np.arange(len(years))
        dsel = np.abs(offs) <= w if w else np.ones(len(offs), bool)
        return v[ysel][:, dsel], [years[k] for k in ysel], offs[dsel]

    def stats_for(w, which):
        t, ys, of = pick(V["total"], w, which)
        mean, clear, over, n = statistics(t)
        out = dict(mean=mean, clear=clear, over=over, n=n, years=ys, offs=of)
        if "lowmid" in V:
            out["mlm"], out["below"], _, _ = statistics(pick(V["lowmid"], w, which)[0])
            h = pick(V["high"], w, which)[0]
            out["mhigh"] = np.nanmean(h.reshape((-1,) + h.shape[2:]), 0)
        return out

    w0 = DEFAULT_DAYS if DEFAULT_DAYS in day_choices else (day_choices[-1] if day_choices else 0)
    y0 = year_choices[0]
    S = stats_for(w0, y0)
    mean, clear, over, n = S["mean"], S["clear"], S["over"], S["n"]
    below, mhigh = S.get("below"), S.get("mhigh")
    np.savez_compressed(os.path.join(folder, f"cloud_{a.date}_stats.npz"), mean=mean.astype(np.float32),
                        clear=clear.astype(np.float32), overcast=over.astype(np.float32), mid_ut=mid.astype(np.float32),
                        dist_km=dist.astype(np.float32), n=n.astype(np.int16), lat=lat, lon=lon, years=np.array(S["years"]),
                        clear_at=CLEAR, overcast_at=OVERCAST)
    bands, names = [mean, clear, over, mid, dist], list(BANDS)
    if below is not None:
        bands += [S["mlm"], below, mhigh]
        names += list(BANDS_LAYERS)
        np.savez_compressed(os.path.join(folder, f"cloud_{a.date}_stats_layers.npz"), mean_lowmid=S["mlm"].astype(np.float32),
                            free_lowmid=below.astype(np.float32), mean_high=mhigh.astype(np.float32), lat=lat, lon=lon)
    try:
        write_geotiff(os.path.join(folder, f"cloud_{a.date}_box.tif"), bands, lat, lon, names)
        cor = [np.where(dist <= MARGIN_KM, b, np.nan) for b in bands]
        write_geotiff(os.path.join(folder, f"cloud_{a.date}_corridor.tif"), cor, lat, lon, names)
    except ImportError:
        print("no GeoTIFF written: the tifffile package is not installed")
    month = lambda md: f"{int(md[3:])} {['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'][int(md[:2]) - 1]}"  # noqa: E731
    md = lambda o: str(np.datetime64(f"2001-{a.date[5:]}") + np.timedelta64(int(o), "D"))[5:]   # noqa: E731
    span = (f"Days {month(md(S['offs'].min()))} to {month(md(S['offs'].max()))}, years {S['years'][0]} to {S['years'][-1]} "
            f"({len(S['years'])} years, {int(n.max())} days a place).")
    pl = places_for(a.date, lat, lon, dist)
    # every choice at the named places, to see how much the choice matters
    table = {}
    for w in (day_choices or [0]):
        for which in year_choices:
            T = S if (w, which) == (w0, y0) else stats_for(w, which)
            key = f"{'+-%d days' % w if w else 'all days'}, {'last %d years' % RECENT if which == 'recent' else 'all %d years' % len(years)}"
            table[key] = {nm: dict(mean=round(float(T["mean"][np.argmin(np.abs(lat - la)), np.argmin(np.abs(lon - lo))])),
                                   clear=round(float(T["clear"][np.argmin(np.abs(lat - la)), np.argmin(np.abs(lon - lo))])),
                                   **({"free_of_low_and_middle": round(float(T["below"][np.argmin(np.abs(lat - la)), np.argmin(np.abs(lon - lo))]))}
                                      if "below" in T else {}))
                          for nm, la, lo in pl}
    json.dump(dict(date=a.date, years=S["years"], days_each_side=w0, samples_per_cell=int(n.max()), clear_at=CLEAR,
                   overcast_at=OVERCAST, bands=names, margin_km=MARGIN_KM, shown=span, choices=table),
              open(os.path.join(folder, f"cloud_{a.date}_stats.json"), "w"), indent=1)
    try:
        picture(os.path.join(folder, f"cloud_{a.date}_map.png"), a.date, mean, clear, dist, mid, lat, lon, ring,
                len(S["years"]), S["years"], pl, span=span, below=below)
        profile(os.path.join(folder, f"cloud_{a.date}_centre_line.png"), a.date, mean, clear, lat, lon,
                len(S["years"]), S["years"], pl, span=span, below=below, high=mhigh)
    except Exception as e:
        print("pictures not made:", e)
    bp = bundle(os.path.join(folder, f"cloud_{a.date}_bundle.npz"), a.date, V, years, offs, lat, lon, mid, dist)
    inside = dist == 0
    print("shown:", span)
    print(f"inside the path: mean cover {np.nanmean(mean[inside]):.0f} %, clear share {np.nanmean(clear[inside]):.0f} %")
    for key, row in table.items():
        print(f"  {key}: " + "; ".join(f"{nm} {v['clear']}" + (f"/{v['free_of_low_and_middle']}" if 'free_of_low_and_middle' in v else "")
                                         for nm, v in row.items() if nm in ("Luxor", "Jeddah", "Al Lith", "Abha", "Cadiz", "Sfax")))
    print(f"bundle for the app: {bp}, {os.path.getsize(bp) / 1e6:.1f} MB")
    print("written to", folder)


def bundle(fp, date, V, years, offs, lat, lon, mid, dist):
    """THE DATA THE APP CARRIES for one eclipse: for every cell within
    MARGIN_KM of the path, the cloud on each day of each year at the time of
    day of mid-eclipse, in whole percent (255 = no value): all cloud, low and
    middle cloud together, high cloud. With these the app makes every map and
    every place's record itself, for any of the fixed choices, without a
    connection."""
    sel = dist <= MARGIN_KM
    iy, ix = np.nonzero(sel)

    def pack(v):
        c = v[:, :, iy, ix]
        out = np.full(c.shape, 255, np.uint8)
        ok = np.isfinite(c)
        out[ok] = np.clip(np.rint(c[ok]), 0, 100).astype(np.uint8)
        return out
    arrays = {k: pack(V[k]) for k in ("total", "lowmid", "high") if k in V}
    np.savez_compressed(fp, date=date, years=np.array(years, np.int16), day_offsets=offs.astype(np.int16),
                        lat=lat.astype(np.float32), lon=lon.astype(np.float32), iy=iy.astype(np.uint16), ix=ix.astype(np.uint16),
                        mid_ut=mid[iy, ix].astype(np.float32), dist_km=dist[iy, ix].astype(np.float32),
                        clear_at=CLEAR, margin_km=MARGIN_KM, source=SOURCE, credit=CREDIT, **arrays)
    return fp


if __name__ == "__main__":
    main()
