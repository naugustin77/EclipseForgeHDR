# EclipseForgeHDR

**High-Dynamic-Range Solar Eclipse Image Processing** — version 0.35.2

![Total solar eclipse corona processed with EclipseForgeHDR](docs/images/EFHDRshowpiece.jpg)

*Example result, stacked and rendered in EFHDR v0.28.0, including
the Moon and prominence layers; noise reduction afterwards in an image
editor.*

**Your bracketed totality frames in, a finished corona picture out:** the inner
and the outer corona in one image, the Moon with its earthshine and the
prominences sharp, without rings at the limb. Free, and it runs on your own
computer — no account, no upload. The interface is a small web server on
`127.0.0.1` that only your computer talks to; the site form and the Plan tab
can optionally use open online services (OpenStreetMap tiles for the maps,
Open-Meteo for a height lookup, open terrain tiles for the horizon). The cloud
statistics come with the app and work offline.

## Download

From the [**Releases page**](https://github.com/naugustin77/EclipseForgeHDR/releases/latest), under *Assets*:

| | |
|---|---|
| **Mac** with Apple silicon (M1 and later) | `EclipseForgeHDR-0.35.2-macOS-arm64.dmg` |
| **Mac** with an Intel processor | `EclipseForgeHDR-0.35.2-macOS-x86_64.dmg` |
| **Windows** 10 and 11 | `EclipseForgeHDR-0.35.2-Windows-Setup.exe` |

- **Mac:** open the .dmg and drag EclipseForgeHDR onto the Applications folder.
  The app is not signed by Apple, so macOS blocks the first start: open
  **System Settings → Privacy & Security**, scroll down and click **Open
  Anyway**. After that it starts normally.
- **Windows:** run the Setup file. If Windows says it protected your PC, click
  **More info → Run anyway** (once). EclipseForgeHDR is then in the Start menu;
  it is removed again under Settings → Apps. On Windows on ARM the program
  runs through Windows' own translation, more slowly.
- Prefer Python? [Install with pipx](#install-with-python) instead — the same
  program.

## Documentation

- **[Getting Started](docs/EclipseForgeHDR_Getting_Started.pdf)** (PDF, 14 pages):
  a first run with screenshots, from download to export, and what to do when
  the picture looks wrong.
- **[Manual](docs/EclipseForgeHDR_Manual.pdf)** (PDF, 43 pages): every tab and
  every setting, what it does and when to change it; preparing your data
  (folder layout, repeated brackets, flats, darks, FITS), the layers, the
  stars, troubleshooting and a glossary.
- **Sample dataset**: no eclipse frames of your own? A complete totality set
  (about 0.9 GB) is on the
  [Sample dataset release](https://github.com/naugustin77/EclipseForgeHDR/releases/tag/sample-data-2026).
  The frames are FITS at half resolution, meant only for a quick test of the
  app. Data: Nico Augustin, CC BY-NC 4.0.

## Three steps

1. **Images** — choose the folder with your raw files. EFHDR checks how the set
   was shot and sets what this set needs.
2. **Processing** — press **Start**. A few minutes later the picture is there.
3. **Result → Export** — pick a look (**All looks** shows every look on your
   own picture), then export the picture, the polar map and the extras.

| | |
|:---:|:---:|
| ![](docs/images/eclipseforge_composite_render_A.jpg) | ![](docs/images/eclipseforge_composite_render_B.jpg) |
| **After stacking** (here with the Sun low in the sky, hence the warm tones) | **After colour and tone adjustments** ("Night navy" preset) |

*The same stack, before and after rendering. Left: the merge as it comes out of
the stack, with the camera's white balance (look "EFHDR as loaded"). With the
Sun low in the sky the atmosphere takes the blue out of the corona's
light, which is the warm cast. Right: the same layers after the colour and tone
adjustments of the "Night navy" preset and the Moon layer.*

![Tab 3, Result: the live preview with the look controls](docs/images/EclipseForgeHDR_GUI_Tab3.jpg)

*Tab 3, Result: the live preview, the look and six main controls; every other
control under **Show all controls**. Under the preview: **All looks** (every look
on your picture), **A/B**, **Undo / Redo**. The picture check reports rings round
the Moon. Every slider re-renders live, with no re-processing.*

![All looks: every look on your own picture](docs/images/EclipseForgeHDR_GUI_Tab3_all-looks.jpg)

*All looks: every look on your own picture, side by side; a click puts it on.*

<details>
<summary><b>The other four tabs</b> (click to open)</summary>

**1 · Images:** the folder, the calibration folders, a checklist of what was
found, the shooting timeline, the pre-check (how this was shot) and the Frames
panel, where every frame can be switched off or forced in.

![Tab 1, Images](docs/images/EclipseForgeHDR_GUI_Tab1.jpg)

**2 · Processing:** the settings the pre-check set for this set, the stacking
options folded under Expert settings, the observing site and time with its map,
Start, and the log with Copy and Save.

![Tab 2, Processing](docs/images/EclipseForgeHDR_GUI_Tab2.jpg)

**4 · Export:** one card per product, each with a small preview: the picture,
the plain HDR stack, the linear HDR merge, the polar map (also in layers) and
the detail views.

![Tab 4, Export](docs/images/EclipseForgeHDR_GUI_Tab4.jpg)

**5 · Extras:** the Sky & Sun overlay, poster, corona in motion, film,
corona sound and the statistics sheet.

![Tab 5, Extras](docs/images/EclipseForgeHDR_GUI_Tab5_Extras.jpg)

</details>

**6 · Statistics:** your eclipse to explore, made from your own frames: the Moon
crossing the Sun, the sky at totality, the stars behind the Sun, the
prominences along the Sun's edge, how your mount held the Sun, your place in
the path, your Moon against the real Moon, the shape of the corona and how
radial its structure runs. Every card says whether its figures are measured in
your frames, computed for your site or published.

![Tab 6, Statistics](docs/images/EclipseForgeHDR_GUI_Tab6_Statistics.jpg)

**7 · Plan:** a coming eclipse, before the first frame and without a folder:
the path of totality with the cloud of past years, a place with its times,
sky, air and wind, the horizon round it, the eclipse on the clock with your
bracket, a printable day plan, and camera and exposure with the frame drawn
on the sky.

| | |
|:---:|:---:|
| ![Tab 7, Plan: where](docs/images/EclipseForgeHDR_GUI_Tab7_Where.jpg) | ![Tab 7, Plan: camera and exposure](docs/images/EclipseForgeHDR_GUI_Tab7_Camera.jpg) |
| **Where:** the path of totality for 2 August 2027, coloured by how often the sky was clear in past years | **Camera and exposure:** the bracket for this camera at this place, and how each shutter speed exposes the corona |

## New in 0.35.2

- **Mac app: the Result tab's preview is several times faster.** With Corona
  glow on, a full picture took about a second in the Mac app; it now takes
  about a fifth of that (measured on one fast Mac: 1241 ms before, 188 ms
  after), and a control drags smoothly. Browsers and the Windows app were not
  slow in this way and gain a little.

## New in 0.35.1

- **Smoother sliders in the Result tab.** While a control is dragged, the
  whole preview is computed on a small copy of the picture and drawn up to
  size smoothly, at the largest size your machine draws fluently (full size
  on a fast one). Before, a draft showed coarse blocks and still cost almost
  as much as the full picture. The helper threads of the preview, which had
  been off since 0.34.0, work again. The full picture when the control rests
  is unchanged.
- **Mac and Windows app:** text can be selected and copied, and the arrow
  keys move the slider last pressed (one step, with Shift ten).

## New in 0.35.0

- **Sets shot the hard way.** A camera that changes ISO or aperture along
  with the shutter is grouped by its camera settings (Tiers: *By camera
  settings*; the pre-check proposes it). A camera re-pointed by hand during
  totality is recognised: each frame is turned and placed by its own
  pointing, and frames that lie far apart count only where they hold data,
  so the whole frame is kept. Frames shot outside totality (test shots,
  partial phase) are left out by the run.
- **Links checked against the Moon.** Every link between two exposures is
  checked against where their Moons lie, and an exposure linked to nothing
  is placed by its Moon. Each link is listed in the log.
- **Apertures compared.** When a set mixes f-numbers, the run measures how
  much light the lens really passes at each one across the frame (wide open
  it vignettes more) and warns when that can print rings.
- **Frames panel.** Each card shows aperture and ISO beside the exposure
  time, an unusual value in amber. Larger cards on request; **Show** filters
  by exposure time, aperture, ISO or frames that stand out; tick several
  frames and give them a role or switch them off at once.
- **Pre-check.** Contact frames are recognised by their camera setting (for
  example the f/11 frames at the start and end of a set). From the previews a
  frame is proposed as a contact frame only when a shorter exposure confirms
  it: in doubt, nothing is proposed. A FITS set's exposure times are checked
  against the frames' brightness in the app itself.
- **Picture check** also says when the exposures' Moons do not lie on each
  other (a doubled or soft Moon edge).
- **Sounds:** a chime when a stack or export is finished, a low tone when a
  job fails (checkbox *Sound* beside Start).
- **Fixed:** frames another program had already registered were moved again
  on the corona (two Moon edges); the sky gradient could run away on a frame
  with the Sun far from the centre.

## New in 0.34.0

- **Statistics (tab 6, new):** your eclipse to explore, made from your own
  run: the Moon crossing the Sun against time with one of your frames at
  totality, the sky at totality with planets, stars and constellation lines,
  the stars found behind the Sun, the prominences along the Sun's edge with
  their heights, how steadily your mount held the Sun, your place in the path
  with the Moon's shadow, your Moon against a map of the real Moon (is the
  earthshine real?), the shape of the corona in the solar cycle, and how
  radial its structure runs. Every card says whether it is measured, computed
  or published. The same as a sheet for print and social media in Extras.
- **Plan (tab 7, new):** a coming eclipse before the first frame, no folder
  needed. The path on a map with the cloud of past years (2005–2025) and, from
  the same records, temperature, humidity and wind (odds, not a forecast); a
  place by click, coordinates or a map link, with its height; the contacts in
  local time, the Sun's height, the Moon's shadow; the horizon round the place
  from open terrain data. Camera and exposure: a bracket proposed for your
  camera and lens at that place, your camera's auto bracketing, or your own,
  each judged; the frame drawn on the sky with the stars and planets, level on
  a tripod. The eclipse on the clock with every frame, the card space, a plan
  sheet and a printable two-page **day plan** (PDF). A finished set's camera
  and bracket can be taken into the plan.
- **Comets and planets:** a comet found in your stack (you confirm it) is
  named and marked, with the Kreutz sungrazers' path for those; planets in
  the frame are named in the overlay and the sky map.
- **Thin cloud during totality:** the run stacks only the steady part of
  totality, in every exposure. A set that drifts takes every exposure's
  reference frame from the same moment. A turn of the frame is measured and
  corrected only where it is clearly there.
- **Wrong exposure data are caught:** exposure times that do not fit the
  frames' brightness stop the run, with a button that sets the tiers by
  measured brightness and starts again.
- **Result:** a histogram at the top of the panel; plain names for the detail
  layers (Multi-scale detail, Outer streamers, Rays only, Streamer sharpening,
  Prominence mask) with the methods in the tooltips; a new layer,
  **Directional contrast** (off in every look); right-click the picture for
  **Copy image** or **Save image…**.
- **Easier first steps:** every step on the welcome page opens its tab, empty
  tabs say what they need, and a folder of JPEG pictures says why it cannot be
  merged.
- **Re-stack once:** caches from 0.33.0 are not reused. Saved settings and
  export sidecars of older versions load as before.

---

## What it is

A purpose-built corona pipeline. It assumes the subject is a solar corona around
an occulting Moon — a smooth radial brightness falloff of roughly 10,000:1 with
faint structure on top — and every stage is built around that rather than around
stars.

## What it is not

- **Not a general astrophotography stacker.** No star registration,
  deconvolution, dithering or drizzle; stars are found and checked against a
  catalogue, but only to treat them as stars. (Flats, bias and darks it does
  take — see the [Manual](docs/EclipseForgeHDR_Manual.pdf).)
- **Not a raw developer.** It does its own demosaic, white balance and colour
  transform from the sensor data, and does not read your develop settings.
- **Not for partial phases.** It expects frames taken during totality; frames
  showing a bright crescent are detected and dropped.
- **Rotation only where it is there.** On an equatorial mount the field does
  not turn. On an alt-az mount over a long totality it does: the turn is
  measured on the corona and corrected only where it is clearly there; a turn
  that only one exposure shows is refused.
- **Not a mosaic or multi-camera tool.** One camera, one focal length, one
  bracket per run.
- **Not finished, and not licensed yet.** Source-available rather than open
  source — see [Licence](#licence).

---

## Features

- Import a finished HDR instead of a bracket — one 16-bit TIFF or FITS from
  a stacking program, astronomy software or an image editor gets every enhancement layer, with the tone
  curve read from the file's own colour profile
- Automatic tier detection, best-frame selection, hot-pixel repair
- The lunar disc is found from its limb *edge*, so nothing depends on focal
  length: it works from a disc filling 3% of the frame to one filling 30%
- Optional flat-field calibration from a `flats/` folder, with the master flat's
  own noise measured and the smoothing set from it
- Sub-pixel alignment within and across tiers, with prominence anchoring and a
  measured, reported error budget
- Photometric tier cross-calibration
- Seam-free saturation-weighted HDR merge in linear colour
- Per-tier lunar masking, applied only when it measurably improves the limb
- Automatic crop of the alignment border
- Independent structure layers, each on its own slider and each viewable
  alone: multi-scale detail (MGN), outer streamers (FNRGF), rays only
  (tangential filter), streamer sharpening (partial convolution), inner corona,
  inner detail, filament detail, directional contrast, prominences
- Look presets that set detail, colour and tone together: EFHDR as loaded,
  Bright desaturated streamers, Calm blue, Deep sunset, Clean Steel M4 / M5 / M6,
  Silver rays, Night navy, Midnight silver, Golden hour, Sunflower, each
  also in a soft version with a brighter, smoother inner corona
- Star layer, with an optional catalogue check and a sky map of the field
- Optional observing site and time, with a map picker showing the path of
  totality for 14 eclipses from 2017 to 2037
- Frames panel: every frame with a preview, switched off or forced in by hand
- A pre-check of how the set was shot, which sets the stacking options it needs
- Picture check for rings round the Moon, before export
- All looks side by side on your picture, A/B compare, undo and redo
- Polar map (angle × radius) as an export, also in layers and as tiles
- Extras: Sky & Sun overlay, poster, corona in motion, film, corona sound and
  the statistics sheet, in social-media sizes with safe zones
- Statistics tab: your eclipse to explore, every figure marked measured,
  computed or published
- Plan tab: path, cloud statistics of past years, times, horizon, bracket,
  frame on the sky and a printable day plan for a coming eclipse
- 1:1 crop of the export at any point of the preview
- Moon layer (earthshine) from the longest exposures; prominence layer from
  the shortest
- Diamond-ring blending from a separate contact frame
- Colour controls that separate sky cast from corona colour, plus warmth, tint,
  saturation and highlight compression
- Zoomable, pannable live preview; every parameter is a slider
- Export at full or half resolution as 16-bit TIFF, 8-bit TIFF, 16-bit PNG or
  JPG, each with a `.params.json` sidecar recording the exact settings
- Optional export of the **aligned exposure tiers** as 16-bit TIFFs with an
  embedded ICC profile (sRGB or scene-linear), for hand-blending or HDR
  combining in other software
- A written run report: alignment residuals, lunar drift, tier variance,
  calibration factors, and every gate the pipeline opened or closed
- Raw input from any Bayer camera LibRaw supports; 16-bit TIFF brackets and FITS
  (colour, mono or 3-plane) also accepted

---

## Install with Python

The downloadable app above needs none of this. To run EFHDR from Python instead:

## Before you install

EFHDR is a Python program. It runs on **macOS, Windows and Linux** — everything
it needs (numpy, scipy, scikit-image, Pillow, tifffile, rawpy, exifread, Flask,
certifi, imageio-ffmpeg) ships ready-built for all three. Testing so far has been on macOS and Windows;
treat Linux as untested rather than unsupported.

The one real requirement is **memory**. A run holds every tier of the bracket in
RAM at once: budget roughly 2 GB per 4 tiers at 45 MP, so a deep bracket from a
high-resolution camera wants 16 GB.

The install is the same three steps on either platform — get Python, get `pipx`,
then install EFHDR with it. `pipx` puts the app in its own private environment,
so it cannot disturb anything else on your machine and can be removed cleanly
later with `pipx uninstall eclipseforgehdr`.

You do **not** need Git or a GitHub account.

## Install on macOS

**1. Install Homebrew.** Skip this if you already have it. Open **Terminal**
(Applications → Utilities → Terminal), paste this line and press Enter:

    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

It asks for your password and may install Apple's command line tools first,
which takes a few minutes. When it finishes it prints two or three lines
starting with `eval` — run those, or simply quit Terminal and open it again.

**2. Install pipx.** This brings its own Python with it:

    brew install pipx
    pipx ensurepath

Quit Terminal and open a new window, so the changed PATH takes effect.

**3. Download EFHDR.** On the
[project page](https://github.com/naugustin77/EclipseForgeHDR), click the green
**Code** button, then **Download ZIP**. Double-click the downloaded file to
unpack it.

**4. Install it.** In Terminal type `cd ` — with a space after it — then **drag
the unpacked folder onto the Terminal window**, which fills in the path for you.
Press Enter, then:

    pipx install .

**5. Start it:**

    eclipseforgehdr

Your browser opens at `http://127.0.0.1:8765`.

## Install on Windows

**1. Install Python.** Download it from
[python.org/downloads](https://www.python.org/downloads/) — not from the
Microsoft Store. On the first screen of the installer, tick **"Add python.exe to
PATH"** before clicking Install.

On a Windows-on-ARM machine (Surface and similar), choose the **64-bit x86-64**
build rather than the ARM64 one. Raw decoding has no ARM64 version at all;
Windows runs the x86-64 build under emulation and everything works.

**2. Install pipx.** Open **PowerShell** from the Start menu and run:

    py -m pip install --user pipx
    py -m pipx ensurepath

Close PowerShell and open a new window.

**3. Install the Visual C++ Redistributable.** A fresh Windows does not have it
and raw decoding cannot load without it. Download and run
[vc_redist.x64.exe](https://aka.ms/vs/17/release/vc_redist.x64.exe), then
reboot.

**4. Download EFHDR.** On the
[project page](https://github.com/naugustin77/EclipseForgeHDR), click the green
**Code** button, then **Download ZIP**. Right-click the downloaded file and
choose **Extract All**.

**5. Install it.** In PowerShell type `cd ` — with a space after it — then
**drag the extracted folder onto the PowerShell window** and press Enter,
followed by:

    pipx install .

**6. Start it:**

    eclipseforgehdr

Your browser opens at `http://127.0.0.1:8765`.

## Updating

Download the new ZIP, unpack it, `cd` into it the same way, and:

    pipx install --force .

If you would rather use Git, `git clone` the repository once and then update
with `git pull` followed by the same `pipx install --force .`.

macOS users who prefer Homebrew can install from a clone instead:

    ECLIPSEFORGE_SRC=$PWD brew install --formula ./formula/eclipseforgehdr.rb

## If something goes wrong

**`eclipseforgehdr: command not found`** — `pipx ensurepath` has not taken
effect yet. Close the terminal window and open a new one. On Windows, log out
and back in if a fresh PowerShell still cannot find it.

**Windows: `DLL load failed while importing _rawpy`** — raw decoding cannot
load. Either the Visual C++ Redistributable is missing (step 3 above), or you
installed the ARM64 build of Python, which has no raw support and never will.
The app says which one applies. FITS input needs neither and works either way.

**Your camera is newer than the bundled raw decoder** — the install succeeds but
decoding fails. The simple fix is to convert the raws to DNG first with a free DNG
converter. On macOS you can instead build the current decoder:

    brew install libraw --HEAD
    RAWPY_USE_SYSTEM_LIBRAW=1 pipx install --force .

## Run

    eclipseforgehdr                     # opens http://127.0.0.1:8765
    eclipseforgehdr ~/Pictures/eclipse  # same, with the folder preloaded
    eclipseforgehdr --version

`efhdr` is a short alias for all of these.

In the interface: paste or edit the folder path, **Load folder**, **Start** (the
first run takes several minutes; progress is logged live), then adjust the
sliders on the preview (scroll to zoom, drag to pan, double-click to reset) and
**Export full resolution**. Switch folders at any time — each folder keeps its
own cache.

Intermediates live in `.eclipseforgehdr/` inside the raw folder; outputs land in
`eclipseforge_output/` next to the raws.

## Licence

Source-available, **not open source**: copyright is reserved and no licence has
been granted yet — see [LICENSE](LICENSE) for the full text. In short:

- **Run it on your own images, for anything.** Modify your copy. Open issues and
  pull requests.
- **The images you make with it are entirely yours.** No rights claimed, no
  royalty, no attribution required. Sell the prints, license the photographs,
  publish them. The restriction is on the software and does not reach through to
  your pictures.
- **Not granted:** redistributing the code outside GitHub, publishing modified
  versions, bundling it into a product, selling it, or offering it as a service.
  Ask — the answer is likely yes with conditions.

The intent is that people should be free to use and improve this without paying,
that nobody should be able to sell it or close it off, and that improvements
stay available on the same terms. No widely used licence expresses exactly that,
so it stays unlicensed while the question is open rather than taking a poor fit
in a hurry. Suggestions are welcome in an issue.

**Data used by the site form:** map tiles © OpenStreetMap contributors (and
© CARTO for the dark style); heights from the Copernicus DEM GLO-90
(© DLR e.V. 2010–2014 and © Airbus Defence and Space GmbH 2014–2018, provided
under COPERNICUS by the European Union and ESA), served by the Open-Meteo
elevation API; eclipse elements from NASA's eclipse web site; city lists from
GeoNames. The typefaces Inter and Lora ship under the SIL Open Font License.

**Data used by the Plan tab:** cloud, temperature, humidity and wind from the
ERA5 reanalysis, 2005–2025 (Hersbach et al., *Q. J. R. Meteorol. Soc.* **146**,
1999, 2020); contains modified Copernicus Climate Change Service information
(ERA5, CC BY 4.0). Terrain: Terrain Tiles on AWS; SRTM and GMTED2010 courtesy of
the U.S. Geological Survey, ETOPO1 of the U.S. National Oceanic and Atmospheric
Administration, and national elevation models by region. Coastlines: Natural
Earth (public domain). Camera bodies: the Camera Sensor Size Database (MIT
licence, `cameras_LICENSE.txt`) and a list of current bodies checked against
the makers' specifications. Corona brightness: the profile of *Astron. Nachr.*
**263**, 121 (1937), as quoted in *J. Space Weather Space Clim.* **11**, 11
(2021); exposures for beads, chromosphere, prominences and the diamond ring
from NASA/TP-2004-212762, Table 23.

## Methods and references

The enhancement layers implement published methods. Where this code deviates
from a paper's constants, the deviation is marked in the source at the point it
happens.

- Druckmüller, *ApJ* **706**, 1605 (2009) — phase correlation; the alignment
  approach.
- Druckmüller, *ApJS* **207**, 25 (2013) — NAFE.
- Druckmüller et al., *IWCIA 2014*, LNCS 8466, 262 — adaptive fuzzy
  equalization with variable neighbourhood (the neighbourhood in value space).
- Druckmüllerová et al., *ApJ* **737**, 88 (2011) — FNRGF.
- Morgan et al., *Solar Physics* **236**, 263 (2006) — NRGF, the ancestor of
  the above.
- Morgan et al., *Solar Physics* **289**, 2945 (2014) — MGN.
- Habbal et al., *IWCIA 2014* — the published NAFE working values (NAFE was
  part of the app up to 0.23.11).
- Debevec et al., *SIGGRAPH* (1997) — recovering high-dynamic-range radiance
  maps; the saturation-weighted HDR merge.
- Malvar et al., *ICASSP* (2004) — linear interpolation for demosaicing Bayer
  images; the demosaic.
- Druckmüllerová, master's thesis, Brno University of Technology (2010) — phase-
  correlation image registration: the semi-phase correlation used for alignment
  (Def. 3.25), the tangential T_σ filter and LDIC.
- Robertson et al., *J. Electronic Imaging* **12**, 219 (2003) — estimation-
  theoretic dynamic range enhancement; the certainty-times-exposure-squared
  merge weight the code's exponent is compared against.
- Chang et al., *Proc. SPIE* **3650**, 36 (1999) — threshold-based variable
  number of gradients (VNG); the optional demosaic.
- Donoho, *IEEE Trans. Inf. Theory* **41**, 613 (1995) — soft thresholding; the
  optional Denoise and the partial-convolution layer's noise threshold.
- Druckmüller et al., *Contrib. Astron. Obs. Skalnaté Pleso* **36**, 131
  (2006) — the tangential (rotational) unsharp filter.
- The partial-convolution unsharp masks follow an approach presented in a
  conference talk on eclipse HDR processing. Everything in this repository
  about it is a summary in our own words; no part of the talk, its slides or
  its transcript is reproduced here, and none should be added.

Data bundled with the package:

- ESA, *The Hipparcos and Tycho Catalogues*, ESA SP-1200 (1997), CDS I/239;
  Hoffleit et al., *The Bright Star Catalogue*, 5th revised ed. (1991), CDS
  V/50; SAO Staff, *Smithsonian Astrophysical Observatory Star
  Catalog* (1966), CDS I/131A — the star catalogue, from the CDS archive,
  Strasbourg.
- "Eclipse Predictions by Fred Espenak, NASA's GSFC" — the Besselian elements
  of the 14 total and hybrid eclipses from 2017 to 2037.
- The constellation lines, drawn for this app on the Bright Star Catalogue's
  positions; the stars to magnitude 5.5 for the sky views from the Hipparcos
  catalogue.
- GeoNames (geonames.org), CC BY 4.0 — the places in the paths of totality.
- NASA's Scientific Visualization Studio, *CGI Moon Kit* — the Lunar
  Reconnaissance Orbiter camera's colour map of the Moon, reduced to a 720 x
  360 grayscale map (public domain); used only to check the earthshine
  structure, never drawn into a picture.

If this is useful in published work, please cite the papers above for the
methods and link this repository for the implementation.

## Support

Questions and problems: open an [issue](https://github.com/naugustin77/EclipseForgeHDR/issues)
and attach the log (tab 2, **Save log**) and `eclipseforge_diagnostics.zip`
from `eclipseforge_output/`. The zip holds no raw data. This is a side
project, answered as time allows.

If your bracket will not process, tick **Simple stack** (tab 2, Expert
settings) and read the run report: it skips every stage that can fail on an
awkward bracket and says in plain words what it did and what it left out.

## Changelog

The full history, newest first, is in [CHANGELOG.md](CHANGELOG.md).
