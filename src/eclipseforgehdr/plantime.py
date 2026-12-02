"""A camera's run through the eclipse at one place (Plan tab, 2026-11-29).

planexpo.py says which bracket a set-up should shoot. This module lays that
bracket on the clock: the contacts at the picked place, the sets of the
bracket inside totality, the frames of the partial phases, and the seconds
kept free at second and third contact. From the same layout come the
timeline on the page, the plan sheet and the bracket written as script
lines.

WHAT IS LAID OUT, AND WHAT IS NOT
  * Totality: KEEP seconds are left free after second and before third
    contact (planexpo's keep, 15 s as it comes). The sets of the bracket
    follow one another in the room between, the whole run centred on
    mid-eclipse. A frame takes its exposure (twice that from 1 s on when
    the camera follows long exposures with a dark frame) and the gap.
  * Partial phases: one frame every PARTIAL_EVERY seconds, counted from
    first contact forwards and from fourth contact backwards (so the two
    halves mirror each other), none nearer than FILTER seconds to
    totality: there the filter comes off and goes on again.
  * The seconds at the contacts (diamond ring, beads, chromosphere,
    prominences) are shown as a window with the shutter speeds
    planexpo.phases names. Their frames are not laid out one by one: how
    many, and how fast the camera can follow, is the photographer's plan.

SCRIPT LINES (script_lines). The bracket's frames as lines of the plain
text format that programs for running cameras through an eclipse read:
one line a frame, thirteen fields separated by commas,

    TAKEPIC,MAX,-,02:41.5,CAM1,1/250,6.3,100,0.000,RAW,None,N,Corona set 1 frame 1

command, anchor, sign, offset MM:SS.s, camera name, shutter, f-number, ISO,
exposure compensation, file format, a column kept for an older format, the
flag "send only what changed" (N: send everything), comment. Times count
from mid-eclipse (MAX). The lines hold for the place they were made for:
elsewhere totality has another length, and they are to be made anew. Only
the bracket is written; this is no script generator.

READING SUCH LINES BACK (parse_lines, resolve, overlaps): for the check of
a script made elsewhere, and for this module's own test.
"""
import math
import re

KEEP_S = 15.0                # left free after C2 and before C3
PARTIAL_EVERY_S = 300.0      # partial phases: a frame every five minutes
FILTER_S = 30.0              # no partial frame nearer than this to totality
TICK = 0.1                   # script times are written to a tenth of a second


def contacts(loc):
    """Seconds of the UT day for C1, C2, mid, C3, C4 from eclipses.local();
    None where there is none."""
    def s(k):
        v = loc.get(k)
        return None if v is None else float(v) * 3600.0
    return dict(c1=s("c1_ut"), c2=s("c2_ut"), mid=s("mid_ut"), c3=s("c3_ut"), c4=s("c4_ut"))


def lay_sets(ladder, totality_s, gap_s=1.0, keep_s=KEEP_S, long_factor=1.0):
    """The bracket's sets inside totality. Returns dict(n, set_s, frames
    [(offset in the set, exposure)], starts [seconds after C2], spare_s:
    room left over, half before the first set and half after the last)."""
    ladder = [float(t) for t in ladder]
    takes = [t * (long_factor if t >= 1.0 else 1.0) + gap_s for t in ladder]
    one = sum(takes)
    room = max(0.0, float(totality_s) - 2.0 * keep_s)
    n = int(room // one) if one > 0 else 0
    frames, at = [], 0.0
    for t, d in zip(ladder, takes):
        frames.append((round(at, 3), t))
        at += d
    used = n * one - gap_s if n else 0.0                 # the last frame needs no gap after it
    spare = room - used
    first = keep_s + spare / 2.0
    first = math.floor(first / TICK + 1e-9) * TICK       # on the script's tenth of a second
    return dict(n=n, set_s=one, frames=frames, starts=[round(first + i * one, 3) for i in range(n)],
                spare_s=round(spare, 2), room_s=round(room, 2))


def partial_times(c, every_s=PARTIAL_EVERY_S, filter_s=FILTER_S):
    """Times of the partial phases' frames: (seconds after C1, seconds
    before C4), each list counted outwards from its contact."""
    if c["c1"] is None or c["c4"] is None or not every_s or every_s <= 0:
        return [], []
    if c["c2"] is None:                      # not total here: the filter stays on, frames up to the maximum
        filter_s = 0.0
    end_in = (c["c2"] if c["c2"] is not None else c["mid"]) - filter_s - c["c1"]
    end_out = c["c4"] - (c["c3"] if c["c3"] is not None else c["mid"]) - filter_s
    before = [k * every_s for k in range(1, int(max(0.0, end_in) // every_s) + 1)]
    after = [k * every_s for k in range(1, int(max(0.0, end_out) // every_s) + 1)]
    return before, after


def run(loc, plan, name=None, gap_s=1.0, long_factor=1.0, every_s=PARTIAL_EVERY_S, filter_s=FILTER_S, phases=None):
    """One set-up's run: plan is planexpo.plan(...) for the place, loc is
    eclipses.local(...). Everything the page, the sheet and the script
    lines need."""
    c = contacts(loc)
    b = plan["bracket"]
    tot = plan.get("totality_s")
    sets = lay_sets(b["ladder"], tot, gap_s, plan.get("keep_s", KEEP_S), long_factor) if tot else None
    before, after = partial_times(c, every_s, filter_s)
    out = dict(name=name, f_number=b["f_number"], iso=b["iso"], tracked=plan.get("tracked"), labels=b["labels"],
               ladder=b["ladder"], gap_s=gap_s, keep_s=plan.get("keep_s", KEEP_S), sets=sets,
               frames_totality=(sets["n"] * len(b["ladder"]) if sets else 0),
               partial=dict(every_s=every_s, filter_s=filter_s, before=before, after=after, n=len(before) + len(after)))
    if phases:
        out["phases"] = dict(partial=phases["partial"]["label"], nd=phases["partial"]["nd"],
                             rows=[dict(name=r["name"], key=r["key"], label=r["label"], too_fast=r["too_fast"]) for r in phases["rows"]])
    return out


# ------------------------------------------------------------ script lines
def _offset(sec):
    """Seconds -> 'MM:SS.s' (with hours 'HH:MM:SS.s')."""
    sec = round(abs(sec) / TICK) * TICK
    h, r = divmod(sec + 1e-9, 3600.0)
    m, s = divmod(r, 60.0)
    return ("%02d:%02d:%04.1f" % (h, m, s)) if h >= 1 else ("%02d:%04.1f" % (m, s))


def _shutter(t):
    """A shutter speed as a script writes it: a fraction where the camera
    names one (1/250, 1/6, 1/2), else seconds with a decimal (0.3, 0.8, 1.3)."""
    if t >= 1.0:
        return ("%d" % round(t)) if abs(t - round(t)) < 1e-6 else ("%.1f" % t)
    n = 1.0 / t
    return ("1/%d" % round(n)) if abs(n - round(n)) < 0.02 * n else ("%.1f" % t)


def _num(x):
    return ("%d" % round(x)) if abs(x - round(x)) < 0.05 else ("%.1f" % x)


def bracket_events(r, totality_s):
    """The bracket's frames of a run as (seconds from mid-eclipse, exposure,
    set number, frame number), in the order they are shot."""
    s = r.get("sets")
    if not s or not s["n"]:
        return []
    half = float(totality_s) / 2.0
    return [(st + off - half, t, i + 1, j + 1) for i, st in enumerate(s["starts"]) for j, (off, t) in enumerate(s["frames"])]


def script_lines(r, totality_s, camera="CAM1", head=None):
    """The bracket of a run as script lines (see SCRIPT LINES). head: lines
    of comment put first."""
    cam = re.sub(r"[,\s]+", " ", str(camera or "CAM1")).strip() or "CAM1"
    out = ["# " + h for h in (head or [])]
    end = None
    for sec, t, i, j in bracket_events(r, totality_s):
        sec = math.floor(sec / TICK + 1e-6) * TICK           # on the tenth of a second, never into the frame before
        if end is not None and sec < end - 1e-6:
            sec = math.ceil(end / TICK - 1e-6) * TICK
        end = sec + t
        out.append(",".join(["TAKEPIC", "MAX", "-" if sec < 0 else "+", _offset(sec), cam, _shutter(t), _num(r["f_number"]),
                             "%d" % round(r["iso"]), "0.000", "RAW", "None", "N", "Corona set %d frame %d" % (i, j)]))
    return "\n".join(out) + "\n"


# ------------------------------------------------------ reading lines back
ANCHORS = ("C1", "C2", "MAX", "C3", "C4")


def _seconds(text):
    """'MM:SS.s' or 'HH:MM:SS.s' -> seconds; None when it is neither."""
    p = str(text).strip().split(":")
    try:
        v = [float(x) for x in p]
    except ValueError:
        return None
    if len(v) == 2:
        return v[0] * 60.0 + v[1]
    if len(v) == 3:
        return v[0] * 3600.0 + v[1] * 60.0 + v[2]
    return None


def _exposure(text):
    """A shutter field -> seconds; None for blank or auto."""
    s = str(text).strip().lower().rstrip("s").strip().strip('"')
    if not s or s == "auto":
        return None
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            return float(a) / float(b)
        return float(s)
    except (ValueError, ZeroDivisionError):
        return None


def _val(v):
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def parse_lines(text):
    """TAKEPIC lines of a script -> list of dict(line, anchor, sign, offset_s,
    camera, shutter_s, shutter, f_number, iso, comment, loop, assumed).
    Loops are unrolled where their reading is known:
      FOR,(VAR),from,step,to with (VAR) in the anchor (the guide's magnitude
        loop, MAGPRE / MAGPOST): one frame for every value from `from` to `to`;
      FOR,(INTERVALOMETER),first,every,count (written by the wizard, not in
        the guide): read as `count` frames, `first`, `first + every`, ...
        seconds after the line's own time; these frames carry assumed=True.
    Other loops are left as they are (loop=True, no time). Second value:
    counts of the other commands met, of unreadable lines, and the CAMSET
    gaps per camera (gaps: {camera: (gap_same, gap_change)})."""
    frames, other, stack, gaps = [], {}, [], {}
    for n, raw in enumerate(str(text).splitlines(), 1):
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        f = [x.strip() for x in ln.split(",")]
        cmd = f[0].upper()
        if cmd == "FOR":
            stack.append(dict(var=(f[1].upper() if len(f) > 1 else ""), a=_val(f[2]) if len(f) > 2 else None,
                              step=_val(f[3]) if len(f) > 3 else None, b=_val(f[4]) if len(f) > 4 else None, line=n))
        elif cmd == "ENDFOR":
            if stack:
                stack.pop()
        elif cmd == "CAMSET" and len(f) > 1:
            kv = dict(x.split("=", 1) for x in f[2:] if "=" in x)
            gs, gc = _val(kv.get("gap_same", "")), _val(kv.get("gap_change", ""))
            gaps[f[1]] = (gs, gc if gc is not None else gs)
        if cmd != "TAKEPIC":
            other[cmd] = other.get(cmd, 0) + 1
            continue
        if len(f) < 8:
            other["unreadable"] = other.get("unreadable", 0) + 1
            continue
        off = _seconds(f[3])
        try:
            fn = float(f[6]) if f[6] and f[6].lower() != "auto" else None
            iso = float(f[7]) if f[7] and f[7].lower() != "auto" else None
        except ValueError:
            fn = iso = None
        base = dict(line=n, anchor=f[1].upper(), sign=(-1.0 if f[2] == "-" else 1.0), offset_s=off, camera=f[4],
                    shutter=f[5], shutter_s=_exposure(f[5]), f_number=fn, iso=iso,
                    comment=(",".join(f[12:]) if len(f) > 12 else ""), loop=False, assumed=False, from_loop=None)
        lp = stack[-1] if stack else None
        if lp is None:
            frames.append(base)
            continue
        ok = None not in (lp["a"], lp["step"], lp["b"]) and lp["step"] != 0
        if ok and lp["var"] == "(VAR)" and "(VAR)" in base["anchor"]:
            k, v = 0, lp["a"]
            while (v <= lp["b"] + 1e-9) if lp["step"] > 0 else (v >= lp["b"] - 1e-9):
                frames.append(dict(base, anchor=base["anchor"].replace("(VAR)", ("%g" % round(v, 6))), from_loop=lp["line"]))
                k += 1
                v = lp["a"] + k * lp["step"]
                if k > 5000:
                    break
        elif ok and lp["var"] == "(INTERVALOMETER)" and off is not None and 0 < lp["b"] <= 5000:
            for k in range(int(lp["b"])):
                t_ = base["sign"] * off + lp["a"] + k * lp["step"]
                frames.append(dict(base, sign=(-1.0 if t_ < 0 else 1.0), offset_s=abs(t_), assumed=True, from_loop=lp["line"]))
        else:
            frames.append(dict(base, loop=True, from_loop=lp["line"]))
    other["_gaps"] = gaps
    return frames, other


def mag_time(series, value, before):
    """The time (seconds of the day) at which the magnitude reaches `value`
    (0 to 1) on the way in (before=True) or falls back to it on the way out;
    series: (times, magnitudes) through the eclipse. None if never reached."""
    ts, ms = series
    if not ts:
        return None
    k = max(range(len(ms)), key=lambda i: ms[i])
    if ms[k] < value - 1e-9:
        return None
    rng = range(0, k) if before else range(k, len(ms) - 1)
    for i in rng:
        a, b = ms[i], ms[i + 1]
        if (before and a <= value <= b) or (not before and a >= value >= b):
            w = 0.0 if b == a else (value - a) / (b - a)
            return ts[i] + w * (ts[i + 1] - ts[i])
    return ts[k]


def resolve(frames, c, utc_offset_h=None, mags=None):
    """Seconds of the UT day for each parsed frame whose anchor is a contact,
    mid-eclipse, a clock time ("A HH:MM:SS" UTC; "L HH:MM:SS" or a bare time
    local, with utc_offset_h) or LAST (the timed frame before it). Sets
    f['t']; None where the anchor is of another kind (a magnitude, sunrise,
    a loop) or the offset is unreadable."""
    key = dict(C1="c1", C2="c2", MAX="mid", C3="c3", C4="c4", U1="c1", U2="c2", U3="c3", U4="c4")
    last = None
    for f in frames:
        a = f["anchor"]
        base = c.get(key.get(a, ""))
        if base is None and a == "LAST":
            base = last
        if base is None and mags is not None:
            mm = re.match(r"^MAG(PRE|POST)\s+([0-9.]+)$", a)
            if mm:
                base = mag_time(mags, float(mm.group(2)) / 100.0, mm.group(1) == "PRE")
                f["unreached"] = base is None
        if base is None:
            m = re.match(r"^(?:([AL])\s+)?(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)$", a)
            if m:
                hms = [float(x) for x in m.group(2).split(":")] + [0.0]
                clock = hms[0] * 3600.0 + hms[1] * 60.0 + hms[2]
                if m.group(1) == "A":
                    base = clock
                elif utc_offset_h is not None:
                    base = clock - float(utc_offset_h) * 3600.0
        f["t"] = None if (base is None or f["offset_s"] is None or f["loop"]) else base + f["sign"] * f["offset_s"]
        if f["t"] is not None:
            last = f["t"]
    return frames


def overlaps(frames, gap_s=0.0):
    """Pairs of consecutive frames on one camera where the second starts
    before the first has ended (plus gap_s). Frames without a time or an
    exposure are left out."""
    bad, by = [], {}
    for f in frames:
        if f.get("t") is not None and f.get("shutter_s") is not None:
            by.setdefault(f["camera"], []).append(f)
    for cam, fs in by.items():
        fs.sort(key=lambda f: f["t"])
        for a, b in zip(fs, fs[1:]):
            if b["t"] < a["t"] + a["shutter_s"] + gap_s - 1e-6:
                bad.append((a, b))
    return bad


def _phase_of(comment):
    """The phase a wizard's comment names: corona, diamond ring, beads,
    prominences, earthshine, partial (also the full-Sun baselines and the
    contacts), or None."""
    c = str(comment).lower()
    for key, words in (("diamond", ("diamond",)), ("beads", ("bead", "baily")), ("prom", ("prominence",)), ("chromo", ("chromosphere",)),
                       ("earthshine", ("earthshine",)), ("corona", ("corona",)), ("partial", ("partial", "full sun", "contact", "baseline"))):
        if any(w in c for w in words):
            return key
    return None


def check(text, c, utc_offset_h=None, gap_s=0.0, cap_s=None, keep_s=KEEP_S, mags=None):
    """A script made elsewhere, laid on the clock of the picked place.
    Returns for each camera named in it: the frames that could be placed
    (seconds from C2 and exposure), how many lie before, in and after
    totality, the shutter speeds used in totality, the phases its comments
    name with their settings, and what stands out: frames that overlap the
    one before, frames closer than the camera's gap (the script's own CAMSET
    line where it has one, else gap_s), frames longer than cap_s in
    totality, frames tied to totality that fall outside it at this place,
    magnitude anchors this place never reaches. Second value: what could
    not be placed."""
    frames, other = parse_lines(text)
    gaps = other.pop("_gaps", {})
    resolve(frames, c, utc_offset_h, mags)
    placed = [f for f in frames if f["t"] is not None]
    loose = dict(loops=sum(1 for f in frames if f["loop"]),
                 anchors=sorted({f["anchor"].split()[0] for f in frames if f["t"] is None and not f["loop"] and not f.get("unreached")}),
                 lines=sum(1 for f in frames if f["t"] is None), unreached=sum(1 for f in frames if f.get("unreached")),
                 unrolled=sum(1 for f in frames if f["from_loop"] and not f["loop"]), assumed=sum(1 for f in frames if f["assumed"]),
                 other={k: v for k, v in other.items() if k not in ("FOR", "ENDFOR")})
    total = c.get("c2") is not None and c.get("c3") is not None
    cams = {}
    for f in placed:
        cams.setdefault(f["camera"] or "?", []).append(f)
    out = []
    for cam, fs in cams.items():
        fs.sort(key=lambda f: f["t"])
        ref = c["c2"] if total else c["mid"]
        inn = [f for f in fs if total and c["c2"] <= f["t"] and f["t"] + (f["shutter_s"] or 0.0) <= c["c3"]]
        row = dict(camera=cam, n=len(fs), frames=[[round(f["t"] - ref, 2), f["shutter_s"]] for f in fs],
                   before=sum(1 for f in fs if total and f["t"] < c["c2"]), inside=len(inn),
                   after=sum(1 for f in fs if total and f["t"] >= c["c3"]), flags=[], assumed=sum(1 for f in fs if f["assumed"]),
                   camset=(list(gaps[cam]) if cam in gaps else None))
        # the phases its comments name, each with its settings and shutter speeds
        ph = {}
        for f in fs:
            k = _phase_of(f["comment"]) or "other"
            q = ph.setdefault(k, dict(phase=k, n=0, settings=set(), shutters=set()))
            q["n"] += 1
            if f["f_number"] and f["iso"]:
                q["settings"].add((f["f_number"], f["iso"]))
            if f["shutter_s"]:
                q["shutters"].add(f["shutter_s"])
        row["phases"] = [dict(phase=q["phase"], n=q["n"], settings=sorted(q["settings"]), shutters=sorted(q["shutters"])) for q in ph.values()]
        cor = [f for f in inn if _phase_of(f["comment"]) in ("corona", None)] or inn
        sh = sorted({f["shutter_s"] for f in cor if f["shutter_s"] is not None})
        row["shutters"] = [_fmt_s(t) for t in sh]
        row["corona_ladder"] = sh
        pairs = {}
        for f in cor:
            if f["f_number"] and f["iso"]:
                pairs[(f["f_number"], f["iso"])] = pairs.get((f["f_number"], f["iso"]), 0) + 1
        row["settings"] = [max(pairs, key=pairs.get)] if pairs else []
        ov = overlaps(fs)
        if ov:
            row["flags"].append(dict(kind="overlap", n=len(ov), lines=[b["line"] for _a, b in ov[:6]],
                                     text="%d frame%s start%s before the frame before has ended" % (len(ov), "" if len(ov) == 1 else "s", "s" if len(ov) == 1 else "")))
        # the camera's gap: its own CAMSET line (same settings / changed settings), else the one typed
        g_same, g_change = (gaps.get(cam) or (gap_s, gap_s))
        tight = []
        for a_, b_ in zip(fs, fs[1:]):
            if a_["shutter_s"] is None:
                continue
            same = (a_["shutter_s"], a_["f_number"], a_["iso"]) == (b_["shutter_s"], b_["f_number"], b_["iso"])
            need = (g_same if same else g_change) or 0.0
            free = b_["t"] - (a_["t"] + a_["shutter_s"])
            if 0 <= free < need - TICK - 1e-6:
                tight.append((a_, b_))
        if tight:
            src = "its CAMSET line (%g s, %g s on a change)" % (g_same, g_change) if cam in gaps else "the %.1f s typed as the camera's gap" % gap_s
            row["flags"].append(dict(kind="tight", n=len(tight), lines=[b["line"] for _a, b in tight[:6]],
                                     text="%d frame%s follow%s closer than %s" % (len(tight), "" if len(tight) == 1 else "s", "s" if len(tight) == 1 else "", src)))
        if cap_s:
            long_ = [f for f in cor if f["shutter_s"] is not None and f["shutter_s"] > cap_s * 1.01]
            if long_:
                row["flags"].append(dict(kind="long", n=len(long_), lines=[f["line"] for f in long_[:6]],
                                         text="%d corona frame%s longer than %s" % (len(long_), "" if len(long_) == 1 else "s", _fmt_s(cap_s))))
        unr = [f for f in frames if f.get("unreached") and f["camera"] == cam]
        if unr:
            row["flags"].append(dict(kind="unreached", n=len(unr), lines=[f["line"] for f in unr[:6]],
                                     text="%d frame%s tied to a magnitude this place never reaches" % (len(unr), "" if len(unr) == 1 else "s")))
        if total:
            # tied to second or third contact from the inside, but past the other contact here
            lost = [f for f in fs if (f["anchor"] in ("C2", "U2") and f["sign"] > 0 and f["t"] + (f["shutter_s"] or 0.0) > c["c3"])
                    or (f["anchor"] in ("C3", "U3") and f["sign"] < 0 and f["t"] < c["c2"])
                    or (f["anchor"] == "MAX" and not (c["c2"] <= f["t"] and f["t"] + (f["shutter_s"] or 0.0) <= c["c3"]))]
            if lost:
                row["flags"].append(dict(kind="outside", n=len(lost), lines=[f["line"] for f in lost[:6]],
                                         text="%d frame%s tied to totality fall%s outside it at this place" % (len(lost), "" if len(lost) == 1 else "s", "s" if len(lost) == 1 else "")))
            if inn:
                row["first_s"] = round(min(f["t"] for f in inn) - c["c2"], 1)
                row["last_s"] = round(c["c3"] - max(f["t"] + (f["shutter_s"] or 0.0) for f in inn), 1)
        out.append(row)
    return out, loose


def _fmt_s(t):
    return ("%g s" % round(t, 1)) if t >= 1.0 else (_shutter(t) + " s")
