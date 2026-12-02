"""Smoke test for plantime.py: the bracket's sets on the clock, the partial
phases' frames, the script lines and their reading back. No frames needed.

    python tools/smoke_plantime.py
"""
import os
import sys

os.environ.setdefault("ECLIPSEFORGE_LAB", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from eclipseforgehdr import planexpo as P, plantime as T, eclipses as E      # noqa: E402


def main():
    # sets inside totality: centred, the seconds at the contacts left free
    s = T.lay_sets([0.5, 1.0, 2.0], 100.0, gap_s=1.0, keep_s=15.0)
    assert s["n"] == 10 and abs(s["set_s"] - 6.5) < 1e-9 and [f[0] for f in s["frames"]] == [0.0, 1.5, 3.5]
    end = s["starts"][-1] + s["frames"][-1][0] + s["frames"][-1][1]
    assert s["starts"][0] >= 15.0 and end <= 85.0 + 1e-6 and abs((s["starts"][0] - 15.0) - (85.0 - end)) <= T.TICK + 1e-6
    assert T.lay_sets([0.5, 1.0, 2.0], 100.0, 1.0, 15.0, long_factor=2.0)["set_s"] == 9.5
    assert T.lay_sets([4.0], 20.0, 1.0, 15.0)["n"] == 0
    # partial phases: counted outwards from first and fourth contact, none within the filter's half minute
    c = dict(c1=0.0, c2=4000.0, mid=4100.0, c3=4200.0, c4=8000.0)
    b, a = T.partial_times(c, 300.0, 30.0)
    assert b == [300.0 * k for k in range(1, 14)] and a == [300.0 * k for k in range(1, 13)]
    b, a = T.partial_times(dict(c, c2=None, c3=None), 300.0, 30.0)
    assert len(b) == 13 and len(a) == 13
    # one set-up at one place (2 August 2027, the Red Sea coast of Arabia)
    loc, st = E.local("2027-08-02", 20.15, 40.27, 0.0), P.site("2027-08-02", 20.15, 40.27)
    pl = P.plan(dict(focal="600", sw="36", sh="24", pw="8144", f="6.3", iso="100"), st, full=False)
    r = T.run(loc, pl, "tele", 1.0, 1.0, phases=P.phases(6.3, 100, st["sun_alt"]))
    assert r["sets"]["n"] == pl["bracket"]["sets"]["sets"] == 17 and r["frames_totality"] == 187
    assert len(r["partial"]["before"]) == 16 and len(r["partial"]["after"]) == 14 and r["phases"]["partial"] == "1/800 s"
    # the bracket as script lines, read back: every frame there, in totality, none overlapping, thirteen fields
    txt = T.script_lines(r, st["totality_s"], "CAM 1, left", ["a comment"])
    lines = txt.splitlines()
    assert lines[0] == "# a comment" and len(lines) == 188 and all(len(x.split(",")) == 13 for x in lines[1:])
    assert lines[1].startswith("TAKEPIC,MAX,-,02:41.1,CAM 1 left,1/250,6.3,100,0.000,RAW,None,N,Corona set 1 frame 1")
    fr, other = T.parse_lines(txt)
    cc = T.contacts(loc)
    T.resolve(fr, cc)
    assert len(fr) == 187 and other == {"_gaps": {}} and not T.overlaps(fr) and not T.overlaps(fr, 0.85)
    assert min(f["t"] for f in fr) > cc["c2"] + 15.0 and max(f["t"] + f["shutter_s"] for f in fr) < cc["c3"] - 15.0
    assert abs(sum(f["shutter_s"] for f in fr) - 17 * sum(pl["bracket"]["ladder"])) < 1e-6
    # lines of other kinds: counted, loops not unrolled, an overlap found
    fr, other = T.parse_lines("# x\nPLAY,C2,-,00:00:20.0,, , , , , , , ,Filters off\nFOR,(VAR),1,1,3\nTAKEPIC,MAGPRE (VAR),+,00:00.0,A,1/500,8,100\n"
                              "ENDFOR\nTAKEPIC,C2,+,00:10.0,A,2,8,100,0.000,RAW,None,N,one\nTAKEPIC,C2,+,00:11.0,A,1/2,8,100,0.000,RAW,None,N,two\nTAKEPIC,C2\n")
    T.resolve(fr, cc)
    assert {k: v for k, v in other.items() if k != "_gaps"} == dict(PLAY=1, FOR=1, ENDFOR=1, unreadable=1)
    assert [f["anchor"] for f in fr[:3]] == ["MAGPRE 1", "MAGPRE 2", "MAGPRE 3"] and not any(f["loop"] for f in fr)   # the magnitude loop, unrolled
    assert fr[0]["t"] is None and abs(fr[3]["t"] - cc["c2"] - 10.0) < 1e-9 and len(T.overlaps(fr)) == 1           # no magnitudes given: no time
    # magnitudes through the eclipse place MAGPRE / MAGPOST; the interval loop and CAMSET are read
    ts = [cc["c1"] + 10.0 * k for k in range(int((cc["c4"] - cc["c1"]) // 10) + 1)]
    ms = E.magnitude_series("2027-08-02", 20.15, 40.27, [x / 3600.0 for x in ts])
    assert max(ms) > 1.0 and ms[0] < 0.01 and ms[-1] < 0.01
    t50 = T.mag_time((ts, ms), 0.5, True)
    assert cc["c1"] < t50 < cc["c2"] and abs(E.magnitude_series("2027-08-02", 20.15, 40.27, [t50 / 3600.0])[0] - 0.5) < 0.002
    assert cc["c3"] < T.mag_time((ts, ms), 0.5, False) < cc["c4"] and T.mag_time((ts, ms), 1.2, True) is None
    fr, other = T.parse_lines("CAMSET,A,gap_same=0.3,gap_change=0.5\nFOR,(INTERVALOMETER),300,300,4\nTAKEPIC,C1,+,00:00.0,A,1/640,6.3,100\nENDFOR\n"
                              "FOR,(VAR),99,-1,97\nTAKEPIC,MAGPOST (VAR),+,00:00.0,A,1/640,6.3,100\nENDFOR\n")
    T.resolve(fr, cc, None, (ts, ms))
    assert other["_gaps"] == {"A": (0.3, 0.5)} and [round(f["t"] - cc["c1"]) for f in fr[:4]] == [300, 600, 900, 1200] and all(f["assumed"] for f in fr[:4])
    assert [f["anchor"] for f in fr[4:]] == ["MAGPOST 99", "MAGPOST 98", "MAGPOST 97"] and fr[4]["t"] < fr[5]["t"] < fr[6]["t"]
    # clock times and the frame before; and the check of a script laid on this place
    fr, _o = T.parse_lines("TAKEPIC,A 10:00:00,+,00:10.0,B,1/500,8,100\nTAKEPIC,L 13:00:00,-,00:10.0,B,1/500,8,100\nTAKEPIC,13:00,+,00:00.0,B,1/500,8,100\n"
                           "TAKEPIC,LAST,+,00:02.0,B,1/500,8,100\nTAKEPIC,L 13:00:00,+,00:00.0,B,1/500,8,100\n")
    T.resolve(fr, cc, 3.0)
    assert [f["t"] for f in fr[:4]] == [36010.0, 35990.0, 36000.0, 36002.0]
    T.resolve(fr, cc)
    assert fr[0]["t"] == 36010.0 and fr[1]["t"] is None and fr[2]["t"] is None
    rows, loose = T.check(txt + "TAKEPIC,C2,+,06:30.0,CAM 1 left,8,6.3,100\nTAKEPIC,C2,+,00:05.0,CAM 1 left,2,6.3,100\nTAKEPIC,C2,+,00:06.0,CAM 1 left,1/500,6.3,100\n"
                          "FOR,(VAR),1,1,3\nTAKEPIC,MAGPRE (VAR),+,00:00.0,CAM 1 left,1/500,8,100\nENDFOR\nPLAY,C2,-,00:00:20.0,, , , , , , , ,x\n", cc, 3.0, 1.0, 4.0)
    assert len(rows) == 1 and rows[0]["n"] == 190 and rows[0]["inside"] == 189 and rows[0]["after"] == 1 and loose["unrolled"] == 3 and loose["lines"] == 3
    assert loose["other"] == dict(PLAY=1)
    kinds = {f["kind"]: f["n"] for f in rows[0]["flags"]}
    assert kinds == dict(overlap=1, outside=1), kinds                  # our own lines are not called too close
    assert rows[0]["shutters"][0] == "1/500 s" and rows[0]["shutters"][-1] == "4 s" and rows[0]["settings"] == [(6.3, 100.0)]
    assert T._offset(3725.04) == "01:02:05.0" and T._offset(-9.96) == "00:10.0" and T._shutter(0.5) == "1/2" and T._shutter(4.0) == "4"
    assert [T._shutter(t) for t in (1 / 6, 1 / 13, 0.3, 0.4, 0.6, 0.8, 1.3, 3.2)] == ["1/6", "1/13", "0.3", "0.4", "0.6", "0.8", "1.3", "3.2"]
    assert [T._exposure(T._shutter(t)) for t in (0.3, 0.8, 1.3)] == [0.3, 0.8, 1.3]
    # the two endpoints behind the timeline and the drawn frame (left out where the server cannot be loaded)
    try:
        import tempfile
        from eclipseforgehdr import cloudstats as CS
        CS.USER_DIR = tempfile.mkdtemp()
        from eclipseforgehdr import server as S
        cl = S.app.test_client()
    except Exception as e:                                   # noqa: BLE001
        cl = None
        print("server part skipped:", type(e).__name__)
    if cl is not None:
        j = cl.get("/api/plan/run?date=2027-08-02&lat=20.15&lon=40.27&focal=600&sw=36&sh=24&pw=8144&f=6.3&iso=100&tracked=1").get_json()
        assert j["ok"] and j["total"] and len(j["rows"]) == 1 and j["rows"][0]["name"] == "as typed" and j["rows"][0]["sets"]["n"] == 17
        sc = cl.get("/api/plan/script?date=2027-08-02&lat=20.15&lon=40.27&focal=600&sw=36&sh=24&pw=8144&f=6.3&iso=100&tracked=1&id=0&cam=A").get_json()
        assert sc["ok"] and sc["frames"] == 187 and sc["text"].count("TAKEPIC,MAX,") == 187 and sc["text"].startswith("# ") and "path" not in sc
        ck = cl.post("/api/plan/check", json=dict(text=sc["text"], date="2027-08-02", lat=20.15, lon=40.27, utc_offset=3,
                                                  camera=dict(focal="600", sw="36", sh="24", pw="8144", gap="1", tracked="1"))).get_json()
        assert ck["ok"] and ck["rows"][0]["inside"] == 187 and ck["rows"][0]["flags"] == [] and ck["rows"][0]["ours"] == ["1/250 s", "4 s"]
        k = cl.get("/api/plan/sky?date=2027-08-02&lat=20.15&lon=40.27").get_json()
        assert k["ok"] and abs(k["sun"]["alt"] - 74.6) < 0.2 and 1.07 < k["moon_ratio"] < 1.08 and len(k["stars"]) > 500 and len(k["near"]) > 100
        venus = next(o for o in k["objects"] if o["name"] == "Venus")
        assert abs(venus["sep"] - 2.8) < 0.2 and k["track"][0][0] < -5000 and k["track"][-1][0] > 4500 and len(k["ecliptic"]) == 49
        assert abs(k["pole"][1] - 20.15) < 0.5 and (k["pole"][0] < 1.0 or k["pole"][0] > 359.0)
        na = k["north_angle"]                       # celestial north at the Sun, from up: an alt-az mount sees the sky turn by the difference
        assert abs(na["mid"] - 78.4) < 0.3 and 0.4 < na["c3"] - na["c2"] < 0.8 and abs((na["c4"] - na["c1"]) - 143.0) < 2.0
    print(f"600 mm, f/6.3, ISO 100: {r['sets']['n']} sets of {len(r['ladder'])} frames, first {r['sets']['starts'][0]:.1f} s after C2; "
          f"{r['partial']['n']} partial frames; first line: {lines[1]}")
    print("smoke_plantime: ok")


if __name__ == "__main__":
    main()
