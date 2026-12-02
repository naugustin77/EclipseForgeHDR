"""THE ECLIPSE DAY PLAN (lab, 2026-12-01): every saved set-up at one place on
two printable A4 pages, on white paper (asked: "a printable PDF with some
graphics, for white paper, useful and not too distracting; the important
bits to concentrate on").

Page 1, the overview: the place and the eclipse there, the five moments in
local time with the Sun's height and direction, the whole eclipse and
totality as two drawn time lines with a lane a camera, one card a camera
(lens, settings, bracket, sets, partial phases, the frames at the contacts,
the card), the totals over all cameras, and the sky in past years.

Page 2, the shooting list: what happens when, in local time and counted
from second and third contact, for all cameras at once; the partial phases
as one line each side, the minutes round totality line by line. A list for
people, not a script: nothing here drives a camera.

Everything comes from the plan the Plan tab computes (planexpo, plantime);
nothing is added that the plan does not hold. The frames at the contacts
(diamond ring, beads, chromosphere, prominences) are named with the shutter
speeds of the published table and the seconds kept free for them; they are
not laid out frame by frame, as on the tab.
"""
import math
import os
import datetime as _dt

from PIL import Image, ImageDraw, ImageFont

DPI = 200
W, H = 1654, 2339                      # A4 at 200 dots an inch
M = 92                                 # margin
INK, SOFT, FAINT, RULE, PALE = (24, 26, 30), (92, 98, 108), (140, 146, 156), (206, 210, 216), (240, 242, 245)
GOLD, BLUE, ORANGE, RED, GREEN = (176, 122, 16), (47, 109, 181), (214, 122, 38), (192, 64, 48), (46, 125, 80)
_HERE = os.path.dirname(os.path.abspath(__file__))


def _font(size, bold=False):
    for name in (("Inter-Medium.otf",) if bold else ("Inter-Light.otf",)) + ("Inter-Medium.otf",):
        try:
            return ImageFont.truetype(os.path.join(_HERE, "fonts", name), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _hms(sec_ut, off_h, seconds=True):
    """Seconds of the UT day -> local clock time."""
    t = (sec_ut + off_h * 3600.0) % 86400.0
    t = round(t) if seconds else round(t / 60.0) * 60
    h, r = divmod(int(t), 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if seconds else f"{h:02d}:{m:02d}"


def _rel(sec):
    """Seconds -> '−1:30', '+0:19', '0:00'."""
    s = int(round(abs(sec)))
    return ("−" if sec < -0.5 else "+" if sec > 0.5 else "") + f"{s // 60}:{s % 60:02d}"


def _sh(t):
    if t >= 1.0:
        return (f"{round(t):d} s" if abs(t - round(t)) < 0.01 else f"{t:.1f} s")
    n = 1.0 / t
    return f"1/{round(n):d} s" if abs(n - round(n)) < 0.02 * n else f"{t:.1f} s"


def _fno(x):
    return f"{round(x):d}" if abs(x - round(x)) < 0.05 else f"{x:.1f}"


def _compass(az):
    return ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"][int((az % 360) / 22.5 + 0.5) % 16]


def sun_at(date, lat, lon, sec_ut):
    """The Sun's height and direction (degrees) at seconds of the UT day."""
    from . import starcat as _sc
    Y, Mo, D = (int(v) for v in str(date).split("-"))
    jd = _sc._jd(Y, Mo, D, sec_ut / 3600.0)
    ra, de = _sc.sun_j2000(jd)
    al, az = _sc.altaz_of_date_j2000(ra, de, jd, lat, lon)
    return float(al), float(az)


def build(date, lat, lon, h_m, off_h, rows, contacts, totality_s, keep_s, filter_s, place_name="", eclipse_name="",
          sky=None, weather=None):
    """The day plan's content from the Plan tab's runs (server._plan_runs)."""
    c = contacts
    moments = []
    for k, lab in (("c1", "First contact"), ("c2", "Second contact"), ("mid", "Mid-eclipse"), ("c3", "Third contact"), ("c4", "Fourth contact")):
        if c.get(k) is None:
            continue
        al, az = sun_at(date, lat, lon, c[k])
        moments.append(dict(key=k, name=lab, ut=c[k], local=_hms(c[k], off_h), utc=_hms(c[k], 0.0), alt=al, az=az))
    cams = []
    for r in rows:
        S = r.get("sets") or {}
        lad = r.get("ladder") or []
        P = r.get("partial") or {}
        npart = len(P.get("before") or []) + len(P.get("after") or [])
        n_all = (r.get("frames_totality") or 0) + npart
        mp = r.get("mp")
        gb = (round(mp * 1e6 * 1.2 * n_all / 1e9, 1), round(mp * 1e6 * 2.0 * n_all / 1e9, 1)) if mp else None
        step = None
        if len(lad) > 1:
            st = sorted({round(3 * math.log2(b / a)) for a, b in zip(lad, lad[1:])})
            step = st[0] if len(st) == 1 else None
        first = last = None
        if S.get("n"):
            f_last = S["frames"][-1]
            first = c["c2"] + S["starts"][0]
            last = c["c2"] + S["starts"][-1] + f_last[0] + f_last[1]
        cams.append(dict(name=("as typed (not saved)" if r.get("name") == "as typed" else r.get("name")) or "set-up", focal=r.get("focal"), f=r.get("f_number"), iso=r.get("iso"),
                         tracked=r.get("tracked"), labels=r.get("labels") or [], ladder=lad, step3=step,
                         sets=S.get("n") or 0, set_s=S.get("set_s"), frames_totality=r.get("frames_totality") or 0,
                         first=first, last=last, starts=[c["c2"] + s_ for s_ in (S.get("starts") or [])],
                         set_len=(S["frames"][-1][0] + S["frames"][-1][1]) if S.get("n") else 0,
                         partial=P, n_partial=npart, n_all=n_all, gb=gb, mp=mp, phases=r.get("phases") or {}))
    tot = dict(cameras=len(cams), frames=sum(x["n_all"] for x in cams),
               gb=(round(sum(x["gb"][0] for x in cams if x["gb"]), 1), round(sum(x["gb"][1] for x in cams if x["gb"]), 1))
               if any(x["gb"] for x in cams) else None)
    try:
        from . import eclipses as _ec
        sh = _ec.shadow_motion(date, lat, lon, h_m or 0.0)
    except Exception:
        sh = None
    return dict(shadow=sh, date=date, lat=lat, lon=lon, h=h_m, off=off_h, place=place_name, eclipse=eclipse_name, moments=moments,
                contacts=c, totality_s=totality_s, keep_s=keep_s, filter_s=filter_s, cams=cams, totals=tot,
                sky=sky, weather=weather, events=events(c, cams, keep_s, filter_s, off_h))


def events(c, cams, keep_s, filter_s, off_h):
    """The shooting list: (UT seconds or None, relative text, what, details)
    in time order."""
    ev = []
    if c.get("c2") is None:
        return ev
    each = cams[0]["partial"].get("every_s") if cams else None
    every = f"every {round(each / 60):d} min" if each else ""
    def ph(cam, key):
        for r in cam["phases"].get("rows", []):
            if r.get("key") == key:
                return r.get("label")
        return None
    part = "; ".join(f"{x['name']}: {x['phases'].get('partial', '?')}, f/{_fno(x['f'])}, ISO {round(x['iso'])}" for x in cams if x["phases"])
    nd = next((x["phases"].get("nd") for x in cams if x["phases"].get("nd") is not None), None)
    filt = f"filter density {nd:.1f}" if nd is not None else "filter on"
    ev.append((c["c1"], "C1", "First contact: the partial phase begins", ""))
    if each:
        ev.append((c["c1"] + each, f"C1 {_rel(each)}", f"Partial frames {every}, {filt}, until C2 {_rel(-filter_s)}", part))
    ev.append((c["c2"] - 120, "C2 −2:00", "Get ready: focus checked, cards and batteries, cameras on the right settings", ""))
    ev.append((c["c2"] - filter_s, f"C2 {_rel(-filter_s)}", "Filters off, all cameras", "Only now: before this the Sun's disc burns sensor and eyes."))
    dr = "; ".join(f"{x['name']}: diamond ring {ph(x, 'diamond') or '?'}, Baily's beads {ph(x, 'beads') or '?'}" for x in cams)
    ev.append((c["c2"] - keep_s, f"C2 {_rel(-keep_s)} to C2", "Diamond ring, then Baily's beads", dr))
    ev.append((c["c2"], "C2", "Second contact: totality begins", ""))
    pr = "; ".join(f"{x['name']}: chromosphere {ph(x, 'chromo') or '?'}, prominences {ph(x, 'prom') or '?'}" for x in cams)
    ev.append((c["c2"] + 0.1, f"C2 to C2 {_rel(keep_s)}", "Chromosphere, prominences", pr))
    for x in sorted((x for x in cams if x["first"] is not None), key=lambda x: x["first"]):
        L = x["labels"]
        ev.append((x["first"], f"C2 {_rel(x['first'] - c['c2'])}",
                   f"{x['name']}: corona sets start", f"{x['sets']} sets of {len(L)} frames, {L[0]} to {L[-1]}, f/{_fno(x['f'])}, ISO {round(x['iso'])}; "
                   f"last frame ends C3 {_rel(x['last'] - c['c3'])}"))
    ev.append((c["mid"], "Max", "Mid-eclipse: look up for a moment", ""))
    ev.append((c["c3"] - keep_s, f"C3 {_rel(-keep_s)} to C3", "Prominences, chromosphere", pr))
    ev.append((c["c3"], "C3", "Third contact: totality ends; Baily's beads, then the diamond ring", dr))
    ev.append((c["c3"] + filter_s, f"C3 {_rel(filter_s)}", "Filters on, all cameras", "The disc is back: no camera or eye without a filter from now on."))
    if each:
        ev.append((c["c3"] + filter_s + 1, f"C3 {_rel(filter_s)} to C4", f"Partial frames {every}, {filt}, up to C4", part))
    ev.append((c["c4"], "C4", "Fourth contact: the eclipse is over", ""))
    return [dict(ut=e[0], local=_hms(e[0], off_h), rel=e[1], what=e[2], details=e[3]) for e in sorted(ev, key=lambda e: e[0])]


# ------------------------------------------------------------------ drawing
class _Page:
    def __init__(self):
        self.im = Image.new("RGB", (W, H), (255, 255, 255))
        self.d = ImageDraw.Draw(self.im)

    def text(self, xy, s, size=24, bold=False, fill=INK, anchor="la"):
        f = _font(size, bold)
        self.d.text(xy, s, font=f, fill=fill, anchor=anchor)
        return self.d.textlength(s, font=f)

    def wrap(self, x, y, s, width, size=22, bold=False, fill=INK, lh=None):
        """Words over lines inside a width; returns the y under the text."""
        f = _font(size, bold)
        lh = lh or int(size * 1.35)
        line = ""
        for w in str(s).split():
            t = (line + " " + w).strip()
            if self.d.textlength(t, font=f) > width and line:
                self.d.text((x, y), line, font=f, fill=fill)
                y += lh
                line = w
            else:
                line = t
        if line:
            self.d.text((x, y), line, font=f, fill=fill)
            y += lh
        return y


def _head(p, D, sub):
    p.text((M, M - 8), "ECLIPSE DAY PLAN", 22, True, GOLD)
    p.text((W - M, M - 8), sub, 20, False, FAINT, "ra")
    title = (D["place"] + " · " if D["place"] else "") + f"{abs(D['lat']):.4f}° {'N' if D['lat'] >= 0 else 'S'}, {abs(D['lon']):.4f}° {'E' if D['lon'] >= 0 else 'W'}"
    p.text((M, M + 26), title, 44, True)
    line = (D["eclipse"] or D["date"]) + f"  ·  {round(D['h'] or 0)} m above sea level  ·  times local (UTC{'+' if D['off'] >= 0 else '−'}{_fno(abs(D['off']))})"
    p.text((M, M + 88), line, 24, False, SOFT)
    p.d.line((M, M + 132, W - M, M + 132), fill=RULE, width=2)
    return M + 156


def _moments(p, D, y):
    ms = D["moments"]
    n = len(ms)
    if not n:
        return y
    bw = (W - 2 * M - (n - 1) * 16) / n
    for i, m in enumerate(ms):
        x = M + i * (bw + 16)
        key = m["key"] in ("c2", "c3")
        p.d.rounded_rectangle((x, y, x + bw, y + 178), 14, fill=(252, 246, 232) if key else PALE, outline=(222, 196, 140) if key else RULE, width=2)
        p.text((x + 20, y + 18), {"c1": "C1", "c2": "C2", "mid": "MAX", "c3": "C3", "c4": "C4"}[m["key"]] + "  " + m["name"].split(":")[0], 19, True, GOLD)
        p.text((x + 20, y + 52), m["local"], 46, True)
        p.text((x + 20, y + 112), f"UTC {m['utc']}", 19, False, SOFT)
        p.text((x + 20, y + 140), f"Sun {m['alt']:.0f}° high, {_compass(m['az'])} ({m['az']:.0f}°)", 19, False, SOFT)
    y += 196
    if D["totality_s"]:
        s = int(round(D["totality_s"]))
        tw = p.text((M, y), f"Totality {s // 60} min {s % 60:02d} s", 30, True)
        y = max(y + 46, p.wrap(M + tw + 30, y + 6, f"Filters off {round(D['filter_s'])} s before C2 and on {round(D['filter_s'])} s after C3; "
               f"{round(D['keep_s'])} s at each contact kept free for the diamond ring, beads, chromosphere and prominences."
               + (f" The Moon's shadow comes from the {_compass(D['shadow']['from_az'])} at {D['shadow']['speed_km_s']:.2f} km/s."
                  if D.get("shadow") else ""), W - 2 * M - tw - 30, 20, False, SOFT)) + 8
    return y


def _timelines(p, D, y):
    c, cams = D["contacts"], D["cams"]
    if c.get("c2") is None or not cams:
        return y
    lane, gap, lx = 34, 10, M + 230
    x1 = W - M
    # the whole eclipse
    p.text((M, y), "The whole eclipse", 22, True)
    y += 40
    t0, t1 = c["c1"], c["c4"]
    X = lambda t: lx + (t - t0) / (t1 - t0) * (x1 - lx)
    top = y
    for i, cam in enumerate(cams):
        yy = y + i * (lane + gap)
        p.text((M, yy + 6), cam["name"][:22], 20, False, SOFT)
        p.d.rectangle((lx, yy, x1, yy + lane), fill=PALE)
        p.d.rectangle((X(c["c2"]), yy, X(c["c3"]), yy + lane), fill=(250, 226, 160))
        P = cam["partial"]
        for o in P.get("before") or []:
            xx = X(c["c1"] + o)
            p.d.line((xx, yy + 6, xx, yy + lane - 6), fill=BLUE, width=3)
        for o in P.get("after") or []:
            xx = X(c["c4"] - o)
            p.d.line((xx, yy + 6, xx, yy + lane - 6), fill=BLUE, width=3)
    bot = y + len(cams) * (lane + gap) - gap
    for k, lab in (("c1", "C1"), ("c2", "C2"), ("c3", "C3"), ("c4", "C4")):
        xx = X(c[k])
        p.d.line((xx, top - 6, xx, bot + 6), fill=INK if k in ("c2", "c3") else FAINT, width=2)
    p.text((X(c["c1"]), bot + 12), "C1 " + _hms(c["c1"], D["off"], False), 19, False, SOFT)
    p.text((X(c["c4"]), bot + 12), "C4 " + _hms(c["c4"], D["off"], False), 19, False, SOFT, "ra")
    p.text(((X(c["c2"]) + X(c["c3"])) / 2, bot + 12), "totality", 19, True, GOLD, "ma")
    y = bot + 52
    # totality, a minute either side
    p.text((M, y), "Totality, a minute either side", 22, True)
    y += 66
    t0, t1 = c["c2"] - 60, c["c3"] + 60
    X = lambda t: lx + (t - t0) / (t1 - t0) * (x1 - lx)
    top = y
    for i, cam in enumerate(cams):
        yy = y + i * (lane + gap)
        p.text((M, yy + 6), cam["name"][:22], 20, False, SOFT)
        p.d.rectangle((lx, yy, x1, yy + lane), fill=PALE)
        # filter off: hatched until it is off, and again after it is on
        for a, b in ((t0, c["c2"] - D["filter_s"]), (c["c3"] + D["filter_s"], t1)):
            xa, xb = X(a), X(b)
            p.d.rectangle((xa, yy, xb, yy + lane), fill=(226, 230, 236))
            k = xa - lane
            while k < xb:
                p.d.line((max(xa, k), yy + lane - max(0, xa - k), min(xb, k + lane), yy + lane - min(lane, xb - k) if k + lane > xb else yy), fill=(200, 205, 212), width=1)
                k += 12
        for a, b in ((c["c2"] - D["keep_s"], c["c2"] + D["keep_s"]), (c["c3"] - D["keep_s"], c["c3"] + D["keep_s"])):
            p.d.rectangle((X(a), yy, X(b), yy + lane), fill=(250, 226, 160))
        for st in cam["starts"]:
            p.d.rectangle((X(st), yy + 7, max(X(st) + 2, X(st + cam["set_len"])), yy + lane - 7), fill=(150, 160, 176), outline=(110, 120, 136))
    bot = y + len(cams) * (lane + gap) - gap
    for k, lab in (("c2", "C2"), ("mid", "MAX"), ("c3", "C3")):
        xx = X(c[k])
        p.d.line((xx, top - 6, xx, bot + 6), fill=INK if k != "mid" else FAINT, width=2)
        p.text((xx, bot + 12), lab + " " + _hms(c[k], D["off"]), 19, k != "mid", INK if k != "mid" else SOFT, "ma")
    p.text((X(c["c2"] - D["filter_s"]), top - 28), "filters off ↓", 18, True, SOFT, "ma")
    p.text((X(c["c3"] + D["filter_s"]), top - 28), "↓ filters on", 18, True, SOFT, "ma")
    y = bot + 50
    # the key
    kx = M
    for col, lab in (((250, 226, 160), "kept free at the contacts: diamond ring, beads, chromosphere, prominences"), ((150, 160, 176), "a corona set"),
                     ((226, 230, 236), "filter on"), (BLUE, "a partial frame")):
        p.d.rectangle((kx, y + 4, kx + 22, y + 22), fill=col)
        kx += 32 + p.text((kx + 30, y), lab, 18, False, SOFT) + 24
    return y + 44


def _cards(p, D, y):
    cams = D["cams"]
    if not cams:
        return y
    p.text((M, y), "The cameras", 22, True)
    y += 42
    cols = 2
    cw = (W - 2 * M - 20) / cols
    rows_h = []
    for r0 in range(0, len(cams), cols):
        hmax = 0
        for i in range(r0, min(r0 + cols, len(cams))):
            hmax = max(hmax, _card(p, cams[i], M + (i % cols) * (cw + 20), y, cw, dry=True))
        for i in range(r0, min(r0 + cols, len(cams))):
            _card(p, cams[i], M + (i % cols) * (cw + 20), y, cw, hh=hmax)
        y += hmax + 20
    y += 6
    T = D["totals"]
    s = f"All cameras: {T['cameras']} set-up{'s' if T['cameras'] != 1 else ''}, {T['frames']} frames" + (f", {T['gb'][0]:g}–{T['gb'][1]:g} GB on the cards" if T["gb"] else "") \
        + f"; a spare battery for each camera ({T['cameras']}), on for {_dur(D['contacts']['c4'] - D['contacts']['c1'])} from C1 to C4."
    p.d.rounded_rectangle((M, y, W - M, y + 64), 12, fill=(252, 246, 232), outline=(222, 196, 140), width=2)
    p.wrap(M + 22, y + 16, s, W - 2 * M - 44, 22, True)
    return y + 88


def _card(p, x, cx_, cy_, cw, hh=None, dry=False):
    """One camera's card; dry: only its height."""
    L = x["labels"]
    st = {1: "⅓ stop", 2: "⅔ stop", 3: "a stop", 6: "2 stops"}.get(x["step3"], f"{x['step3'] / 3:.2f} stops" if x["step3"] else "uneven steps")
    lines = [(f"{_fno(x['focal'] or 0)} mm, f/{_fno(x['f'])}, ISO {round(x['iso'])}", False, INK),
             (f"Bracket {L[0]} to {L[-1]}: {len(L)} frames, {st} apart" if L else "no bracket", True, INK),
             (f"{x['sets']} sets in totality = {x['frames_totality']} frames" if x["sets"] else "no set fits into totality", False, INK)]
    if x["phases"]:
        lines.append((f"Partial phases: {x['phases'].get('partial', '?')} through the filter, {x['n_partial']} frames", False, SOFT))
        lines.append(("At the contacts: " + ", ".join(f"{r['name'].replace('Baily’s ', '').lower()} {r['label']}" for r in x["phases"].get("rows", [])), False, SOFT))
    if x["gb"]:
        lines.append((f"Card: {x['gb'][0]:g}–{x['gb'][1]:g} GB for {x['n_all']} frames", False, SOFT))
    if dry:
        q = _Page.__new__(_Page); q.d = p.d; yy = cy_ + 62
        for s_, b_, c_ in lines:
            yy = _measure(p, s_, cw - 44, 21, b_, yy)
        return yy - cy_ + 44
    p.d.rounded_rectangle((cx_, cy_, cx_ + cw, cy_ + hh), 14, fill=(255, 255, 255), outline=RULE, width=2)
    p.text((cx_ + 22, cy_ + 18), x["name"][:34], 26, True)
    p.text((cx_ + cw - 22, cy_ + 22), "tracked" if x["tracked"] else "not tracked", 19, True, GREEN if x["tracked"] else ORANGE, "ra")
    yy = cy_ + 62
    for s_, b_, c_ in lines:
        yy = p.wrap(cx_ + 22, yy, s_, cw - 44, 21, b_, c_, 29)
    # the bracket as a strip of shutter speeds, short (blue) to long (orange)
    if x["ladder"]:
        n = len(x["ladder"])
        sx, sw_ = cx_ + 22, (cw - 44) / max(n, 1)
        for j, t in enumerate(x["ladder"]):
            f = j / max(1, n - 1)
            col = tuple(int(BLUE[q] + (ORANGE[q] - BLUE[q]) * f) for q in range(3))
            p.d.rectangle((sx + j * sw_ + 2, cy_ + hh - 28, sx + (j + 1) * sw_ - 2, cy_ + hh - 16), fill=col)
    return hh


def _measure(p, s, width, size, bold, y):
    f = _font(size, bold)
    line = ""
    for w in str(s).split():
        t = (line + " " + w).strip()
        if p.d.textlength(t, font=f) > width and line:
            y += 29
            line = w
        else:
            line = t
    return y + (29 if line else 0)


def _dur(s):
    m = int(round(s / 60.0))
    return f"{m // 60} h {m % 60:02d} min"


def _sky(p, D, y):
    sk, wx = D.get("sky"), D.get("weather")
    parts = []
    if sk and sk.get("clear") is not None:
        parts.append(f"clear sky on {round(sk['clear'])} % of the days round the date in past years" +
                     (f", free of low and middle cloud on {round(sk['below'])} %" if sk.get("below") is not None else ""))
    if wx and wx.get("t_med") is not None:
        parts.append(f"{wx['t_med']:.0f} °C at mid-eclipse on a typical day ({wx['t_lo']:.0f} to {wx['t_hi']:.0f} °C)" +
                     (f", wind {wx['ws_med']:.1f} m/s" if wx.get("ws_med") is not None else ""))
    if not parts:
        return y
    p.text((M, y), "The sky in past years", 22, True)
    return p.wrap(M, y + 38, "; ".join(parts) + ". Statistics of past years, not a forecast.", W - 2 * M, 21, False, SOFT) + 10


def _list(p, D, y):
    p.text((M, y), "Shooting list", 30, True)
    y += 56
    xs = (M, M + 150, M + 340)
    p.text((xs[0], y), "LOCAL", 17, True, FAINT)
    p.text((xs[1], y), "FROM CONTACT", 17, True, FAINT)
    p.text((xs[2], y), "WHAT", 17, True, FAINT)
    y += 30
    p.d.line((M, y, W - M, y), fill=RULE, width=2)
    y += 12
    for e in D["events"]:
        key = e["rel"] in ("C2", "C3") or "Filters" in e["what"]
        if key:
            p.d.rectangle((M - 10, y - 6, W - M + 10, y + 40), fill=(252, 246, 232))
        p.text((xs[0], y), e["local"], 24, key)
        p.text((xs[1], y), e["rel"], 24, key, GOLD if key else SOFT)
        yy = p.wrap(xs[2], y, e["what"], W - M - xs[2], 24, True)
        if e["details"]:
            yy = p.wrap(xs[2], yy + 2, e["details"], W - M - xs[2], 20, False, SOFT)
        y = max(yy, y + 34) + 14
        p.d.line((M, y - 7, W - M, y - 7), fill=(232, 234, 238), width=1)
    return y + 10


def _day(p, D, y):
    p.text((M, y), "On the day", 22, True)
    y += 40
    checks = ["Filters on every lens and finder until C2; a filter fixed so that wind cannot take it.",
              "Focus at full magnification on the Sun's edge through the filter; the ring taped.",
              "Cards empty and in, spare batteries, cameras in raw, the settings above; clocks set to the second.",
              "Long-exposure noise reduction off; image stabilisation off on a tripod.",
              "At C2 the filters come off; at C3 they go back on."]
    if any(not x["tracked"] for x in D["cams"]):
        checks.append("Untracked cameras: the Sun drifts through the frame; frame it with room on the side it moves to.")
    for s in checks:
        p.d.rectangle((M, y + 5, M + 20, y + 25), outline=SOFT, width=2)
        y = p.wrap(M + 36, y, s, W - 2 * M - 36, 21) + 6
    return y


def render(D):
    """The two pages as PIL images."""
    p1 = _Page()
    y = _head(p1, D, "page 1 of 2: overview")
    y = _moments(p1, D, y)
    y = _timelines(p1, D, y + 16)
    y = _cards(p1, D, y + 10)
    y = _sky(p1, D, y)
    p1.wrap(M, H - M + 10, "Computed by the Plan tab for a smooth Moon at the height typed: contacts good to 1 to 3 s. Exposures from a published brightness "
            "profile or the loaded stack; the frames at the contacts from a published table.", W - 2 * M - 260, 16, False, FAINT, 22)
    p2 = _Page()
    y = _head(p2, D, "page 2 of 2: shooting list")
    y = _list(p2, D, y)
    y = _day(p2, D, y + 10)
    stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    for pg in (p1, p2):
        pg.text((W - M, H - M + 30), f"made {stamp}", 16, False, FAINT, "ra")
    return [p1.im, p2.im]


def save_pdf(pages, path):
    pages[0].save(path, "PDF", resolution=DPI, save_all=True, append_images=pages[1:])
    return path
