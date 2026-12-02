#!/usr/bin/env python3
"""Steady sky, one reference moment, corona re-alignment (2026-11-27).

Twelve brackets of three exposures, shot round-robin without tracking (the
picture drifts 1.5 px/s), the first six through thin cloud (the corona at 55-70 %).
The pipeline must stack only the steady second half in every exposure and
take every exposure's reference frame from the same moment. A second set,
tracked and steady, must be left alone. Run: python tools/smoke_steady.py
"""
import os, sys, json, shutil, tempfile
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
from smoke_pipeline import write_fits, _P


def shoot(folder, cloud=True, drift=1.5, H=420, W=760, R=46.0, secs=(1 / 60, 1 / 8, 1.0),
          nb=12, pedestal=4.0, peak=6.0e5):
    rng = np.random.default_rng(7); n = 0; t = 0
    for b in range(nb):
        g = (0.55 + 0.15 * rng.random()) if (cloud and b < nb // 2) else 1.0
        for s in secs:
            cy, cx = H / 2.0, 230.0 + drift * t
            yy = np.arange(H, dtype=np.float64)[:, None] - cy
            xx = np.arange(W, dtype=np.float64)[None, :] - cx
            r = np.hypot(yy, xx); th = np.arctan2(yy, xx)
            base = peak * (R / np.maximum(r, R)) ** 4 * (1.0 + 0.30 * np.sin(3 * th + 0.7) + 0.10 * np.sin(11 * th)
                                                       + 0.05 * np.sin(23 * th) * np.cos(r / 7.0))
            base[r < R] = 0.0
            a = base * s * g + pedestal
            a = a + rng.normal(0, np.sqrt(np.maximum(a, 1)))
            write_fits(os.path.join(folder, "f%03d.fits" % n), a, s,
                       "2026-08-12T18:%02d:%02d.0" % (t // 60, t % 60))
            n += 1; t += 1
        t += 2
    return n


def one(cloud, drift):
    from eclipseforgehdr.pipeline import run, workdir
    folder = tempfile.mkdtemp(prefix="efhdr_steady_")
    try:
        nf = shoot(folder, cloud=cloud, drift=drift)
        prog = _P(False)
        run(folder, prog)
        rep = json.load(open(os.path.join(workdir(folder), "report.json")))
        return nf, rep, list(getattr(prog, "lines", []))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    nf, rep, _ = one(True, 1.5)
    st = rep.get("steady_sky") or {}
    used = sum(int(t.get("used", 0)) for t in (rep.get("tiers") or []) if isinstance(t, dict)) if isinstance(rep.get("tiers"), list) else None
    print("cloud + drift: steady_sky", {k: st.get(k) for k in ("t0_s", "t1_s", "frames", "of", "off_share")},
          "left out", len(st.get("left_out") or []), "| align residual", rep.get("align_residual"),
          "| polish", rep.get("align_polish"), "| links", rep.get("photometric_links"))
    assert st.get("left_out") and len(st["left_out"]) == nf // 2, "the cloudy half was not left out"
    nf, rep, _ = one(False, 0.0)
    st = rep.get("steady_sky") or {}
    print("steady + tracked: steady_sky", st, "| polish", rep.get("align_polish"))
    assert not st.get("left_out") and not rep.get("align_polish"), "a steady, tracked set was changed"
    print("OK")


if __name__ == "__main__":
    main()
