"""Smoke test of planexpo.py: camera and exposure for a coming eclipse.

  * the published profile lies between the equatorial and polar values of a
    measured table (K and F, one eclipse) at 1.1 and 1.3 radii;
  * the clip time follows f-number squared, ISO and the atmosphere;
  * optics: field, image scale and the Sun's size for two lenses;
  * a stack's profile carried to other settings: exact in f-number and ISO,
    and a profile made from the published one gives the published table back;
  * the bracket starts where the innermost corona keeps its room and ends
    at the longest frame worth taking (time, motion, the sky); the ISO the
    rule proposes; two-stop steps; sets that fit into totality;
  * the f-number's rule of thumb for fast, slow and very slow lenses.

Run:  python tools/smoke_planexpo.py
"""
import math
import os
import sys

import numpy as np

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from eclipseforgehdr import planexpo as P  # noqa: E402


def main():
    b = P.corona([1.1, 1.3, 1.5, 2.0, 5.0]) * 1e9
    assert 648.2 < b[0] < 1310.9 * 1.05 and 91.0 < b[1] < 292.8, b          # pole < profile < equator
    assert b[2] > b[3] > b[4] > 0 and abs(b[3] - 20.6) < 0.3, b
    assert abs(P.LSUN / 1.957e9 - 1) < 0.01
    assert abs(P.airmass(90) - 1) < 0.01 and abs(P.airmass(30) - 2.0) < 0.02 and 7.5 < P.airmass(7) < 8.0
    assert abs(P.stops_lost(75) - 0.27) < 0.03 and abs(P.stops_lost(7) - 2.05) < 0.1
    t = float(P.clip_time(1e-6, 8, 100))
    assert abs(t - 120 * 64 / (1e-6 * P.LSUN * 100)) < 1e-9
    assert abs(P.clip_time(1e-6, 5.6, 100) / t - (5.6 / 8) ** 2) < 1e-9 and abs(P.clip_time(1e-6, 8, 400) / t - 0.25) < 1e-9
    o = P.optics(600, 36, 24, 8144)
    assert abs(o["scale_arcsec_px"] - 1.52) < 0.01 and abs(o["field_w_deg"] - 3.44) < 0.01 and abs(o["sun_radius_px"] - 631.5) < 1
    o2 = P.optics(105, 36, 24, 8144)
    assert abs(o2["field_w_deg"] - 19.5) < 0.1 and o2["edge_rho"] > 20
    m = P.motion(o["scale_arcsec_px"], 17.7, 0.40)
    assert abs(m["drift_s_px"] - 0.106) < 0.002 and abs(m["moon_s_px"] - 3.8) < 0.05
    # a stack whose counts are the published profile at f/8, ISO 100, Sun 61 degrees, sky included
    rho = np.array(P.RHO)
    sat = 15000.0
    counts = sat / P.clip_time(P.corona(rho) + P.SKY_B, 8, 100, P.transmission(61.0))
    prof = dict(rho=rho.tolist(), counts_s=counts.tolist(), sat=sat, iso=100.0, f_number=8.0, sun_alt=61.0,
                far_counts_s=float(counts[-1]), far_rho=float(rho[-1]), inner_head=P.INNER_HEAD)
    a = P.table(8, 100, 61.0, profile=prof)
    c = P.table(8, 100, 61.0)
    for ra, rc in zip(a["rows"], c["rows"]):
        # (between two rings the stack's profile is a straight line in the logarithms: a few per cent in the radius)
        assert ra["clip_rho"] == rc["clip_rho"] or abs(ra["clip_rho"] - rc["clip_rho"]) < 0.03 * rc["clip_rho"], (ra, rc)
        assert all(abs(x - y) <= 0.02 * max(y, 0.001) + 1e-4 for x, y in zip(ra["fill"], rc["fill"])), (ra, rc)
    assert a["source"] == "stack" and c["source"] == "books"
    # two stops more light (f/4): every filling four times
    w = P.table(4, 100, 61.0, profile=prof)
    assert abs(w["rows"][10]["fill"][1] / a["rows"][10]["fill"][1] - 4.0) < 0.01
    assert abs(w["inner_rate"] / a["inner_rate"] - 4.0) < 1e-6 and abs(w["sky_rate"] / a["sky_rate"] - 4.0) < 1e-6
    # the same stack at a low Sun: dimmer by the atmosphere's stops
    low = P.table(8, 100, 7.0, profile=prof)
    assert abs(math.log2(a["inner_rate"] / low["inner_rate"]) - (P.stops_lost(7.0) - P.stops_lost(61.0))) < 1e-6
    # the longest frame: time, the Moon's motion with tracking, the sky's drift without
    assert P.frame_cap(True, m) == (4.0, "time") and P.frame_cap(True, dict(moon_s_px=2.0))[1] == "moon"
    cap, why = P.frame_cap(False, m)
    assert why == "drift" and abs(cap - 3.0 * m["drift_s_px"]) < 1e-9
    assert P.frame_cap(True, m, t_cap=2.0)[0] == 2.0
    # the bracket: its first frame leaves the innermost corona its room, the next one would not; no frame over the cap
    b1 = P.suggest(6.3, 100, 74.6, 4.0)
    lad = b1["ladder"]
    assert lad[-1] <= 4.0 and all(y > x for x, y in zip(lad, lad[1:])) and not b1["short_limited"]
    tb = P.table(6.3, 100, 74.6)
    row = {r["t"]: r for r in tb["rows"]}
    nxt = P.SHUTTERS[P.SHUTTERS.index(lad[0]) + 1]
    assert row[lad[0]]["inner_ok"] and not row[nxt]["inner_ok"] and row[lad[0]]["clip_rho"] is None
    assert abs(b1["sky_fill_long"] - row[lad[-1]]["sky_fill"]) < 0.002
    # the ISO the rule proposes: the lowest that gives the longest frame a tenth of saturation in the sky
    auto = P.suggest(8, None, 74.6, 4.0)
    assert auto["iso_auto"] and auto["iso"] == 200 and auto["sky_fill_long"] >= P.OUTER_MIN
    assert P.suggest(8, 100, 74.6, 4.0)["sky_low"] and not auto["sky_low"]
    assert P.suggest(6.3, None, 74.6, 4.0)["iso"] == 100 and P.suggest(11, None, 74.6, 4.0)["iso"] == 400
    # a fast lens: the longest frame ends where the sky passes a quarter of saturation, not at the cap
    fast = P.suggest(2.8, 100, 74.6, 4.0)
    assert fast["long_by"] == "sky" and fast["t_long"] == 2.0 and fast["ladder"][0] == 1 / 2000
    # no tracking at 105 mm: the drift ends the bracket
    m105 = P.motion(o2["scale_arcsec_px"], 17.7, 0.40)
    d105 = P.suggest(2.8, None, 74.6, P.frame_cap(False, m105)[0])
    assert d105["ladder"][-1] == 1.0 and d105["ladder"][0] == 1 / 2000
    # two stops apart: both ends kept, about half the frames
    b2 = P.suggest(6.3, 100, 74.6, 4.0, step=2)
    assert b2["ladder"][0] == lad[0] and b2["ladder"][-1] == lad[-1] and len(b2["ladder"]) == (len(lad) + 1) // 2
    c = dict(c, ladder_labels=b1["labels"])
    # the f-number's rule of thumb: one or two stops down from wide open, not beyond f/8
    assert P.f_rule(1.4) == dict(lo=2.0, hi=2.8, room="two") and P.f_rule(2.8) == dict(lo=4.0, hi=5.6, room="two")
    assert P.f_rule(4) == dict(lo=5.6, hi=8.0, room="two") and P.f_rule(5) == dict(lo=7.1, hi=8.0, room="one")
    assert P.f_rule(6.3) == dict(lo=6.3, hi=8.0, room="none") and P.f_rule(11)["room"] == "slow"
    # one set-up at one place (2 August 2027, the Red Sea coast of Arabia), and what stands in its frame
    st = P.site("2027-08-02", 20.15, 40.27)
    assert abs(st["sun_alt"] - 74.6) < 0.2 and abs(st["totality_s"] - 370.6) < 1.0 and abs(st["moon_arcsec_s"] - 0.40) < 0.02
    pl = P.plan(dict(focal="600", sw="36", sh="24", pw="8144", f="6,3", iso="100", widest="6.3"), st)
    assert pl["bracket"]["labels"][0] == "1/250 s" and pl["bracket"]["labels"][-1] == "4 s" and pl["bracket"]["sets"]["sets"] == 17
    assert pl["f_rule"]["room"] == "none" and pl["cap_by"] == "time" and len(pl["table"]["rows"]) == len(P.SHUTTERS)
    # the bracket's step: a third, two thirds, one or two stops; the finer ones from the third-stop shutter speeds
    assert [P.step_thirds(x) for x in ("1/3", "2/3", "1", 2, "0,33", None, "x")] == [1, 2, 3, 6, 1, 3, 3]
    base = dict(focal="600", sw="36", sh="24", pw="8144", f="6.3", iso="100")
    b3, b23, b2 = (P.plan(dict(base, step=x), st)["bracket"] for x in ("1/3", "2/3", "2"))
    assert len(b3["labels"]) == 31 and b3["labels"][:3] == ["1/250 s", "1/200 s", "1/160 s"] and b3["labels"][-3:] == ["2.5 s", "3.2 s", "4 s"]
    assert len(b23["labels"]) == 16 and b23["labels"][-3:] == ["1.6 s", "2.5 s", "4 s"] and b23["labels"][0] == "1/250 s" and b23["step_text"] == "two thirds of a stop"
    assert b2["labels"] == ["1/250 s", "1/60 s", "1/15 s", "1/4 s", "1 s", "4 s"] and b2["step"] == 2 and pl["bracket"]["step"] == 1
    assert b3["sets"]["sets"] == 6 and b23["sets"]["sets"] == 12 and b2["sets"]["sets"] == 30
    assert len(P.plan(dict(base, step="1/3"), st)["table"]["rows"]) == len(P.THIRDS) and P.THIRDS[::3] == P.SHUTTERS
    assert [P._fmt(t) for t in (1 / 6, 0.3, 0.5, 0.8, 1.3)] == ["1/6 s", "0.3 s", "0.5 s", "0.8 s", "1.3 s"]
    # the camera's own auto bracketing: start, frames, step, the start as the shortest or the middle frame
    cam = dict(base, bkt="camera")
    c1 = P.plan(dict(cam, bstart="1/1000", bn="9", bstep="1"), st)["bracket"]
    assert c1["camera"] and c1["labels"][0] == "1/1000 s" and c1["labels"][-1] == "1/4 s" and len(c1["labels"]) == 9 and c1["step_text"] == "a stop"
    c2 = P.plan(dict(cam, bstart="1/60", bn="5", bstep="2", banchor="middle"), st)["bracket"]
    assert c2["labels"] == ["1/1000 s", "1/250 s", "1/60 s", "1/15 s", "1/4 s"] and c2["step_text"] == "two stops"
    c3 = P.plan(dict(cam, bstart="1/1000", bn="9", bstep="5/3"), st)
    assert c3["bracket"]["labels"][-1] == "10 s" and c3["bracket"]["over_cap"] and c3["bracket"]["step_text"] == "1\u2154 stops" and len(c3["table"]["rows"]) == len(P.THIRDS)
    c4 = P.plan(dict(cam, bstart="1/8000", bn="7", bstep="3", banchor="middle"), st)["bracket"]
    assert c4["lost"] == 3 and len(c4["ladder"]) == 4
    c5 = P.plan(dict(cam, bstart="1/30", bn="5", bstep="1"), st)["bracket"]
    assert c5["short_limited"] and c5["short_needed"] and c5["proposed"] == pl["bracket"]["labels"] and c5["sets"]["sets"] > 0
    # the step: how many frames hold each brightness well, inside the bracket
    assert P.step_check(b3["ladder"])["verdict"] == "narrow" and P.step_check(b23["ladder"])["verdict"] == "narrow"
    assert P.step_check(pl["bracket"]["ladder"])["verdict"] == "ok" and P.step_check(b2["ladder"])["verdict"] == "ok"
    wide = P.plan(dict(cam, bstart="1/250", bn="5", bstep="3"), st)["bracket"]["step_check"]
    assert wide["verdict"] == "wide" and wide["fewest"] == 1 and wide["instead"]["step_thirds"] == 6
    nar = P.plan(dict(base, step="1/3"), st)["bracket"]["step_check"]
    assert nar["verdict"] == "narrow" and nar["instead"]["step_thirds"] == 3 and nar["instead"]["sets"] == 17
    assert P.step_check([1 / 500, 1 / 400, 1 / 320, 1 / 250, 1 / 200])["verdict"] == "narrow" and P.step_check([1 / 250])["verdict"] == "ok"
    assert pl["curve"]["well"] == [P.WELL_LO, P.WELL_HI]
    cv = pl["curve"]                                     # the page's picture of the bracket: filling for each second along the radius
    assert len(cv["rho"]) == len(cv["rate"]) == 56 and cv["rho"][0] == 1.0 and abs(cv["rho"][-1] - pl["optics"]["corner_rho"]) < 0.01
    assert all(a_ > b_ for a_, b_ in zip(cv["rate"], cv["rate"][1:])) and cv["rate"][-1] > cv["sky_rate"] > 0 and pl["shutters"] == P.SHUTTERS
    short = P.plan(dict(focal=105, sw=36, sh=24, pw=8144, f=2.8, iso=100, tracked="0"), st, full=False)
    assert short["cap_by"] == "drift" and "table" not in short and short["bracket"]["labels"][-1] == "1 s"
    fr = P.in_frame(st, pl["optics"], 20.15, 40.27)
    assert fr["planets"] == [] and any(abs(q["sep"] - 0.83) < 0.05 for q in fr["stars"]), fr
    wide = P.in_frame(st, P.optics(14, 36, 24, 8144, st["sun_sd"]), 20.15, 40.27)
    names = [q["name"] for q in wide["planets"]]
    assert names[:3] == ["Venus", "Mercury", "Jupiter"] and abs(wide["planets"][0]["sep"] - 2.8) < 0.2 and wide["planets"][0]["inside"]
    assert wide["stars"][0]["mag"] < 0 and wide["counts"]["6"][1] >= wide["counts"]["6"][0] > 50
    # the other phases: the published table's rows as they stand, the partial phases as computed
    ph = P.phases(8, 100, 74.6)
    assert [r["label"] for r in ph["rows"]] == ["1/6400 s", "1/3200 s", "1/800 s", "1/50 s"] and not any(r["too_fast"] for r in ph["rows"])
    assert [abs(r["t"] - 64.0 / (100 * 2.0 ** r["q"])) < 1e-12 for r in ph["rows"]] == [True] * 4
    pa = ph["partial"]
    assert pa["label"] == "1/500 s" and pa["table_label"] == "1/400 s" and abs(pa["clip_t"] / pa["t"] - 2.0) < 1e-9
    assert 2.5 < ph["table_under_clip_stops"] < 3.3 and pl["phases"]["partial"]["nd"] == 5.0
    fast = P.phases(6.3, 100, 74.6)["rows"][0]
    assert fast["too_fast"] and fast["label"] == "1/8000 s" and fast["iso_for_shutter"] == 78 and fast["over_stops"] == 0.4
    # a filter a density step thinner passes ten times the light; the Sun low costs light
    assert abs(P.phases(8, 100, 74.6, nd=4.0)["partial"]["clip_t"] * 10 - pa["clip_t"]) < 1e-9
    assert P.phases(8, 100, 7.0)["partial"]["clip_t"] > 3 * pa["clip_t"] and P.phases(8, 100, 74.6, nd=3.8)["partial"]["table_q"] is None
    s = P.sets_that_fit([0.5, 1.0, 2.0], 370.0, gap_s=1.0, keep_free_s=15.0)
    assert s["set_s"] == 6.5 and s["sets"] == 52 and s["open_s"] == 3.5
    assert P.sets_that_fit([0.5, 1.0, 2.0], 370.0, 1.0, 15.0, long_factor=2.0)["set_s"] == 9.5
    # a finished set into the plan: camera, sensor with what the crop took, pixel size from the
    # measured scale, the bracket and the gap between frames (made-up report, no pixels)
    import tempfile, json as _json
    with tempfile.TemporaryDirectory() as td:
        _json.dump({"camera_info": {"camera": "MAKER MAKER X1", "lens": "L", "focal_mm": 120.0, "f_number": 8.0}, "iso": "100",
                    "tiers": [{"sec": 1.0, "n": 30}, {"sec": 1 / 60, "n": 31, "n_avail": 33}, {"sec": 0.125, "n": 30}],
                    "W": 5352, "H": 3705, "autocrop_px": {"top": 18, "bottom": 5, "left": 188, "right": 60},
                    "stars_catalogue": {"arcsec_per_px": 7.4558}, "shot_first": "2024:04:08 13:52:14",
                    "brackets": {"n": 40, "span_s": 120.0, "list": [{"t0": 3.0 * k} for k in range(40)]}}, open(os.path.join(td, "report.json"), "w"))
        _json.dump({"meta": {"a": {"model": "X1"}, "b": {"model": "X1"}}}, open(os.path.join(td, "survey.json"), "w"))
        su = P.stack_setup(td)
        assert su["camera"] == "X1" and su["pixels"] == [5600, 3728] and abs(su["pixel_um"] - 4.338) < 0.002
        assert su["ladder"] == [1 / 60, 0.125, 1.0] and su["frames"] == [33, 30, 30] and su["step_thirds"] == 9
        assert su["set_s"] == 3.0 and abs(su["gap_s"] - (3.0 - (1 / 60 + 0.125 + 1.0)) / 3) < 0.01 and su["date"] == "2024-04-08"
        assert P.stack_setup(os.path.join(td, "none")) is None
    # your own bracket: shortest, longest and step typed; a longest frame off the step is added last
    ob = P.own_bracket("1/1000", "2", 6, 6.3, 100, 74.6, 4.0)
    assert ob["labels"] == ["1/1000 s", "1/250 s", "1/60 s", "1/15 s", "1/4 s", "1 s", "2 s"] and ob["own"] and ob["last_step_thirds"] == 3
    assert P.own_bracket("2", "1/1000", 3, 6.3, 100, 74.6, 4.0)["ladder"][0] == 0.001 and not P.own_bracket("1/1000", "8", 3, 6.3, 100, 74.6, 4.0)["sky_low"]
    assert P.own_bracket("1/1000", "8", 3, 6.3, 100, 74.6, 4.0)["over_cap"]
    # the place's height moves the contacts a little (sea level by default)
    s0, s2 = P.site("2027-08-02", 18.2164, 42.5053), P.site("2027-08-02", 18.2164, 42.5053, 2200.0)
    assert 0.0 < s2["totality_s"] - s0["totality_s"] < 1.0 and abs(s2["sun_alt"] - s0["sun_alt"]) < 0.01
    print(f"profile at 1.1 / 1.3 / 2 radii: {b[0]:.0f} / {b[1]:.0f} / {b[3]:.1f} e-9 of the disc; clip at 1e-6, f/8, ISO 100: {t:.4f} s; "
          f"600 mm: {o['scale_arcsec_px']:.2f} arcsec a pixel; bracket from the books at f/6.3, ISO 100, Sun 74.6, 4 s at most: "
          f"{c['ladder_labels'][0]} to {c['ladder_labels'][-1]}")
    print("smoke_planexpo: ok")


if __name__ == "__main__":
    main()
