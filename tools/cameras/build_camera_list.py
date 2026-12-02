"""Builds src/eclipseforgehdr/cameras.json, the camera bodies the Plan tab
offers, from the open camera sensor database's detailed file
(sensor_database_detailed.csv: maker, model, description, sensor width and
height in mm, sensor width and height in pixels; MIT licence, its LICENSE
file is copied beside the result as cameras_LICENSE.txt).

    python3 tools/cameras/build_camera_list.py ~/Tools/efhdr_downloads/sensor_database_detailed.csv \
        ~/Tools/efhdr_downloads/camera_db_LICENSE.txt

The database stops at about 2014 (no current mirrorless bodies). Current
bodies are added from current_bodies.csv beside this script: sensor width
and height in mm and the image's pixels as published, one checked source
per row (2026-12-01); a body in both takes the current file's numbers.

Kept: rows with all four numbers; the maker's name once (not "Canon Canon
EOS R5"); the larger pixel count as the width. Rows that look wrong (a
pixel bigger than 20 µm or smaller than 0.5 µm, width and height pointing
at different pixel sizes by more than 5 %) are left out and counted."""
import csv
import json
import os
import shutil
import sys


def main(src, lic):
    here = os.path.dirname(os.path.abspath(__file__))
    pkg = os.path.join(here, "..", "..", "src", "eclipseforgehdr")
    rows, bad, seen = [], 0, set()
    with open(src, newline="", encoding="utf-8", errors="replace") as fh:
        for r in csv.reader(fh):
            if len(r) < 7 or r[0].lower().startswith("cameramaker"):
                continue
            mk, md = r[0].strip(), r[1].strip()
            try:
                sw, sh, pw, ph = float(r[3]), float(r[4]), int(float(r[5])), int(float(r[6]))
            except ValueError:
                bad += 1
                continue
            if min(sw, sh) <= 0 or min(pw, ph) <= 0:
                bad += 1
                continue
            if pw < ph:
                sw, sh, pw, ph = sh, sw, ph, pw
            px_w, px_h = sw * 1000.0 / pw, sh * 1000.0 / ph
            if not (0.5 <= px_w <= 20.0) or abs(px_w / px_h - 1.0) > 0.05:
                bad += 1
                continue
            name = md if md.lower().startswith(mk.lower().split()[0]) else f"{mk} {md}"
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            rows.append([name, round(sw, 2), round(sh, 2), pw, ph])
    cur = os.path.join(here, "current_bodies.csv")
    added = 0
    if os.path.exists(cur):
        with open(cur, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                sw, sh = float(r["sensor_width_mm"]), float(r["sensor_height_mm"])
                pw, ph = int(r["width_px"]), int(r["height_px"])
                if abs((sw / pw) / (sh / ph) - 1.0) > 0.05:
                    bad += 1
                    continue
                key = r["camera"].strip().lower()
                rows = [q for q in rows if q[0].lower() != key]
                seen.add(key)
                rows.append([r["camera"].strip(), round(sw, 2), round(sh, 2), pw, ph])
                added += 1
    rows.sort(key=lambda q: q[0].lower())
    out = os.path.join(pkg, "cameras.json")
    json.dump({"source": "Open camera sensor database (MIT licence; cameras_LICENSE.txt), to about 2014; "
                         f"{added} current bodies added from published sensor sizes, checked 2026-12-01",
               "cameras": rows},
              open(out, "w"), separators=(",", ":"))
    shutil.copy(lic, os.path.join(pkg, "cameras_LICENSE.txt"))
    print(f"{len(rows)} cameras written to {out} ({os.path.getsize(out) / 1e3:.0f} kB), {added} of them current; {bad} rows left out")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
