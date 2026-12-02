"""Recombination render from cached layers, preview generation, exports."""
from __future__ import annotations
import os, sys, json
import numpy as np
from scipy import ndimage
from .parallel import gaussian_filter as _pgauss   # scipy's, on several threads
from scipy.special import erf
from PIL import Image

# NAFE REMOVED (2026-10-08). With Denoise Off as the default the rank
# equaliser turned unsmoothed noise near the limb into 4-sd blobs (18 between
# 1.02 and 1.47 R on the reference set) and added nothing measurable to the
# streamers. The layer is no longer built, loaded or mixed; True brings it back.
NAFE_ENABLED = False

# Starting points, not truths. These are the settings the reference bracket was
# worked to by eye once the layers were behaving (0.12.0); every one of them is
# a taste call and every one is a slider.
DEFAULTS = {
    "fnMix": 0.17, "detailGain": 1.0, "baseLift": 0.255, "envGamma": 1.0,
    "logK": 0.0,
    # The partial-convolution chain. pconvMix 0 renders exactly as every build before 0.22.64;
    # pconv0..pconv4 are the published 100:60:20:10 ratios at 2:4:8:16 px, extended one
    # octave, and pconvGain is the one master that scales the set.
    # pconvDenoise 3.0 (was 0): measured on the reference set at threshold 0 the
    # masks beyond 2 R are pure photon noise, amplified into visible grain; at
    # 3 sigma they are zero there and the inner corona keeps its structure.
    # 0.23.7 defaults are what the reference set settled on, viewed as
    # the published recipe views its own (masks on mid grey, half size): raw base, no threshold,
    # the 2 px mask off -- on this set it carries noise only -- and the
    # ladder starting at 4 px.
    "pconvMix": 0.0, "pconvGain": 0.025, "pconvLogK": 3.0, "pconvDenoise": 0.0,
    # pconvBase: how much of the log-mapped base the Partial-conv view shows
    # under the masks. 1 = the recipe's im_enhanced; 0 = the masks alone on mid
    # grey, which is its "E" panel, the layer the blend overlays, and the
    # honest way to judge them -- the default since 0.23.7.
    "pconvBase": 0.0,
    "pconv0": 0.0, "pconv1": 1.0, "pconv2": 0.6, "pconv3": 0.2, "pconv4": 0.1,
    "radialFlatten": 0.5, "mgnContrast": 0.15, "fnCompress": 0.9,
    "structure": 0.0, "clarity": 0.39, "smoothing": 0.25, "pelGain": 0.15,
    "nafeMix": 0.0, "innerMix": 0.31, "innerDenoise": 0.4, "innerDim": 0.05, "promGain": 0.4,
    # How much of the detail inside the prominence gate comes from the
    # prominence's own layer rather than from the corona filters. 0 reproduces
    # every build before 0.18 exactly. See detail.prominence_detail.
    "promDetail": 0.7,
    # Where the MGN layer sits between all six scales weighted alike (0, every
    # build before 0.22) and the three FINE scales alone (1). See the long note
    # in detail.build_layers: our gains are noise-normalisation constants, not
    # the published 1:0.6:0.2:0.1 amplification ladder, and the difference is slabs
    # against filaments.
    #
    # DEFAULT 1.0 -- chosen by eye from a blind-ish four-way contact sheet at
    # matched contrast, against my metric, which rates it 44% WORSE at the limb.
    # amp*coh cannot see "delicate": it rewards radially coherent structure and
    # the coarse scales carry plenty. Drag to 0 for the old look.
    "detailScale": 1.0,
    # Prominence structure carried in green/blue instead of luminance -- see
    # the long note where it is applied. OFF by default: the measurement is
    # sound and the mechanism works, but at +0.6 it makes dense prominence
    # material go pink, and pink prominences look wrong. Negative values run it
    # the other way (dense material goes deeper red), which is the direction
    # worth trying before this is called a dead end.
    "promChroma": 0.0,
    # THE 0.24 PROMINENCE LAYER (promlayer.py). Used when the work directory has
    # one; the three prominence controls above are then inactive, because the
    # corona they acted on no longer contains the prominences.
    #   promLayer   strength of the layer (opacity scale); 0 = no prominences
    #   promStretch the layer's own curve (lower = faint parts brighter)
    #   promRim     the chromosphere rim along the limb, 0..1
    #   promSat     the layer's colour saturation
    #   promFade    how far the corona's partial-conv detail is eased out under the
    #               layer (1 = fully where the layer covers it)
    "promLayer": 1.0, "promStretch": 0.5, "promRim": 1.0, "promSat": 1.3, "promFade": 1.0,
    #   promSoft    soft highlights: no flat core, no hard step to the rim (0 = off)
    "promSoft": 0.0,
    # the bright corona dimmed around the prominences (promlayer.dim_backdrop),
    # 0 = off; width as a fraction of R (2026-11-21)
    "promDim": 0.0, "promDimWidth": 0.02,
    #   promLight   the prominences ADD brightness to the corona instead of being
    #               laid over it as an opaque colour; how close the brightest
    #               core may come to white (0 = the opaque colour as before)
    "promLight": 0.8,
    # THE STAR LAYER (stars.py, 0.25.1): stars found in the stack, lifted
    # out of the corona and laid back over the finished picture.
    #   starStrength  1 = as bright as in the stack, above 1 brighter; the page
    #                 does not go below 1 (the stars are part of the stack)
    #   starColour    the stars' measured colour, 0 = white, 1 = as measured
    "starStrength": 1.0, "starColour": 1.0,
    # A CONFIRMED COMET (comets.py, lab 2026-11-27): 1 = as it is in the
    # stack, above 1 its light above the surroundings is raised
    "cometStrength": 1.0,
    # THE INNER DETAIL LAYER (detail.build_inner_detail): loops and fine
    # structure near the limb, rays damped; 1 = gain INNER_DETAIL_GAIN
    "innerDetail": 0.0,
    # THE FILAMENT DETAIL LAYER (detail.build_band_detail): per-scale contrast,
    # each band's gain capped by its own noise; 1 = the layer as built
    "bandDetail": 0.0,
    # ... its coarse part (6-24 px bands): 1 = the layer as built (default,
    # unchanged pictures), 0 = the fine-only layer band_detail_fine.npy
    # (2026-10-12, Experimental M4/M5: calmer limb, filaments kept)
    "bandCoarse": 1.0,
    # ... faded out in the darker parts of the picture: 0 = everywhere, else the
    # display brightness above which it acts in full (smooth below, 0 at black)
    "bandFaint": 0.0,
    # THE THREAD DETAIL LAYER (detail.build_thread_detail, 2026-11-25): the
    # coherent part of the streamers' threads, found along lines in many
    # directions and lifted where it stands above its own noise; the grain is
    # left as it is. 1 = exp(THREAD_DETAIL_GAIN x layer) (variant D of the
    # picture test); 0 = off (every look, until it is tested on more sets)
    "threadDetail": 0.0,
    # where the inner-detail and filament layers start, in full-resolution px
    # outside the disc mask; they reach full strength at twice that (min 4 px)
    "detailStart": 8.0,
    # INNER SOFTENING (2026-10-28): eases the detail and sharpening near the
    # limb and gives them in full from `limbSoftR` (in R) outward -- see
    # limb_soft_weight. 0 = off and the picture is exactly as before.
    "limbSoft": 0.0, "limbSoftR": 1.4,
    # RAW-PATH WHITE BALANCE, SOLVED RATHER THAN EYEBALLED.
    #
    # These were 0.9 / 1.205, a by-eye correction from 0.12.0, and tint at 1.205
    # is a straight 20% GREEN MULTIPLY. After the unit-luminance renormalisation
    # below (green carries 0.7152 of luminance) the net is green +5% and red and
    # blue -13% relative -- the green-grey sky seen in testing, and the same cast
    # the IMPORT_DEFAULTS note below had already measured and fixed for imports
    # while the raw path was left alone. Half a fix for two years.
    #
    # Solvable exactly, because the far sky is neutral before these are applied:
    # `ratio` is driven to 1.0 where the signal is near the noise floor, and the
    # bgNeutral division is weighted by `cconf`, which measures 0.015 out there.
    # So the rendered sky chroma is just (temp, tint, 1/temp) renormalised, and
    #     R/G = temp/tint        B/G = 1/(temp*tint)
    #
    # A version of the same frames from astronomy processing software -- "lowered the green curve a bit and raised
    # the blue curve a little" -- measured off its JPEG, linearised, normalised
    # to green: sky R/G 1.064, B/G 1.884. Inverting the two expressions gives
    # temp 0.752, tint 0.706, which reproduces that sky exactly.
    #
    #              temp   tint    sky R/G   sky B/G
    #   was        0.900  1.205     0.747     0.922      green-dominant
    #   now        0.752  0.706     1.064     1.884      that target, exactly
    #
    # Relative to green this is R/G x1.425 and B/G x2.043 -- the two curve moves,
    # as numbers. It cools the corona too, which is why `satur` is the other half
    # of that edit: it pushed saturation to restore the warm/cool separation.
    #
    # BOTH BACK TO 1.0 IN 0.22.23, and the derivation above
    # deserves the correction rather than quiet deletion.
    #
    # It rests on "the far sky is neutral before these are applied". Measured on
    # hdr_rgb, the far sky is not neutral on ANY of the five datasets, and the
    # five do not agree with each other:
    #
    #     set                    far sky R/G   B/G
    #     test set A                 1.244    0.908
    #     test set B                 1.206    0.880
    #     test set C                 1.116    0.757
    #     reference set              0.992    0.647
    #     test set E                 0.553    1.328
    #
    # So a pair of numbers solved against one photographer's rendering of one
    # eclipse cannot transfer: they landed near that target on that set because
    # its own sky chroma was folded into the fit, and they render violet on a
    # Canon whose sky chroma differs. 1.0/1.0 applies no cast at all and leaves
    # the decision where it belongs -- with the two sliders and the person
    # looking at the picture.
    #
    # The principled fix is a corona-referenced white balance: the K-corona is
    # Thomson-scattered photospheric light and is white by physics, so the
    # 1.05-1.6 R annulus is a defensible white reference. `corona_white_balance`
    # already does exactly this, and is gated to files with no camera WB, so it
    # never runs on a raw bracket. Opening that gate is the real answer and is
    # not this change.
    "temp": 1.0, "tint": 1.0, "bgNeutral": 1.0, "satur": 1.0, "hlCompress": 0.0, "hlDesat": 0.0,
    "outGamma": 1.0, "bgBlack": 0.02,
    # Sky pedestal (2026-10-19): the share of the measured sky light that
    # is taken off before the envelope curve -- see Layers.sky_p3. 0 = off.
    "skySub": 0.0,
    # Final sharpening (Oct 2026): a published image-editor finish with a
    # noise gate. All off by default -- it is a finish, not a default look.
    "finalMid": 0.0, "finalDark": 0.0, "finalLight": 0.0, "finalNoise": 3.0,
    "discLevel": 0.045, "discTrim": 0.0, "earthShine": 0.0,
    # Moon glow (2026-11-18): the corona's light scattered onto the disc, 0 = off;
    # starts at 0.5 (2026-11-21, after the 0.33 tests; 0.6 from 2026-11-19)
    "moonGlow": 0.5,
    # cinematic finish (2026-11-19) -- see cine(). A touch of corona glow by
    # default (0.05, 2026-11-21); vignette and Moon sky tint off
    "coronaGlow": 0.05, "vignette": 0.0, "moonSky": 0.0,
    # block 3a: zoned partial-conv gains, tone curve, contained whites, disc edge
    "pconvZone": 0.0, "pconvZoneR": 1.8,
    "toneCurve": [[0.0, 0.0], [1.0, 1.0]], "containWhites": 1.0,
    "discSoft": 12.0,
    "ringBlend": 0.0, "ringScale": 1.0, "ringDX": 0.0, "ringDY": 0.0,
    # the diamond ring's own light only, with its own colour and highlight
    # controls (2026-11-19) -- see ring_light()
    "ringSize": 0.5, "ringExpo": 2.0, "ringTemp": 1.2, "ringSat": 1.0, "ringHL": 0.5, "ringFall": 0.6,
    # the look controls (0.24), all off -- see look()
    "coronaLevel": 0.0, "skyLevel": 0.0, "skyColour": 0.0, "moonColour": 0.0,
    # THE MOON GROUP (0.24): the Moon's own tone curve -- the main curve no
    # longer reaches the disc -- and the colour its tint heads towards, picked
    # on the page (display RGB; the default is the look's blue, LOOK_BLUE).
    "moonCurve": [[0.0, 0.0], [1.0, 1.0]],
    "moonHueR": 0.579, "moonHueG": 0.756, "moonHueB": 1.0,
    # the sky lift's colour (2026-10-08): the colour the lift heads towards
    # at Sky lift colour 1, picked as for the Moon; the default is the old blue
    # axis exactly, so every look before it renders unchanged
    "skyHueR": 0.579, "skyHueG": 0.756, "skyHueB": 1.0,
    # COLOUR MODE (2026-10-08): 0 = colour from the data (as before),
    # 1 = monochrome (no colour anywhere; the composite exports as one
    # channel), 2 = mono + tints (grey corona; sky, Moon and prominences take
    # the picked colours). promHue*: the prominence colour used in mode 2.
    # promPeak: the prominences' brightest channel is held to this (1 = off).
    "colourMode": 0, "promHueR": 1.0, "promHueG": 0.70, "promHueB": 0.75, "promPeak": 1.0,
    # coronaHue*: the corona's tint in mode 2 (2026-10-18). In place of the
    # measured chroma the bright corona takes this colour and the faint
    # corona and the sky take the Sky colour, blended by brightness between
    # TINT_GRADE (stage luminance); white = grey.
    "coronaHueR": 1.0, "coronaHueG": 1.0, "coronaHueB": 1.0,
}
TINT_GRADE = (0.10, 0.30)

# An IMPORTED image has already been through somebody's colour management --
# that is what makes it an import rather than a stack -- so `temp` and `tint`
# start neutral there.
#
# WHY: on the raw path the merge applies the camera's daylight white balance
# and colour matrix, and 0.9/1.205 is the by-eye correction that sat on top of
# THAT, for THAT camera, under a sun 7 degrees up. It is a taste call about one
# specific pipeline, not a property of coronae. Applied a second time to a file
# that is already balanced it is simply a tint.
#
# MEASURED on an imported 16-bit sRGB stack (4680x3132), median chroma
# normalised to unit luminance, source against the rendered composite:
#
#                       source           as shipped        temp/tint 1.0
#   limb  1.02-1.15 R   1.058 .990 .925  0.832 1.062 .885  1.046 .996 .901
#   inner 1.15-1.5  R   1.088 .985 .889  0.853 1.058 .853  1.074 .991 .868
#   mid   1.5 -2.5  R   1.155 .973 .811  0.902 1.050 .791  1.133 .980 .803
#
# Green becomes the strongest channel in every shell -- the teal cast seen
# in testing. Neutral reproduces the source to within 2%, the remainder being
# `bgNeutral` (1.5%). The per-channel sky-gradient division, the other
# suspect, was measured on the same file at 0.1% or less: its tilt is +89 deg,
# so it cancels in a radial median.
IMPORT_DEFAULTS = dict(DEFAULTS, temp=1.0, tint=1.0)


def defaults_for(mode):
    """Slider starting points for a workdir built by `mode` ('import' or not)."""
    return IMPORT_DEFAULTS if mode == "import" else DEFAULTS


# WHICH SETTINGS TRAVEL TO A DIFFERENT STACK, AND WHICH DO NOT.
#
# A settings file is for carrying a look from one bracket to another, and for
# sending one to somebody else. That only works for the settings that mean the
# same thing on data they have never seen.
#
# LOCAL settings are tied to the geometry or the level of the one image they
# were set on. Applied blind to another stack they do not carry a look across,
# they carry a mistake across, and the result is worse than the defaults -- so
# they are skipped unless the file came from the very folder being loaded into.
#
#   discLevel, discTrim   the occulting disc: radius and margin in pixels
#   ring*                 the diamond ring, registered to one contact frame
#   bgBlack               a black point in this image's own level units
#
# Everything else is dimensionless or is normalised against something the app
# measures per dataset, so the number means the same amount of the same thing
# anywhere. Two are worth naming because they were NOT portable until recently:
#
#   pconvGain    normalised since 0.22.84 against the 2 px mask's STRUCTURE rms
#               rather than its total rms. Before that the same value meant
#               "this much noise" on a noisy set and "this much detail" on a
#               clean one -- 0.63 against 1.00 between two of the test sets --
#               so it did not transfer at all. A settings file written by an
#               older build therefore carries a pconvGain that means something
#               else, which is why the file records the version that wrote it.
#   coronaNeutral, bgNeutral
#               these scale a correction that is re-measured on every dataset,
#               so the SLIDER travels even though the correction it scales does
#               not, which is exactly what portability means here.
#
# baseLift, logK, pconvLogK and envGamma are the awkward ones. They are stretch
# parameters, and the coronal range runs 6.7 to 8.2 EV across the test sets, so
# the same stretch lands differently. They travel -- a look is mostly stretch
# and refusing to carry them would make the feature pointless -- but they are
# the first thing to reach for when a loaded look is close but not right.
_LOCAL_KEYS = frozenset({
    "discLevel", "discTrim", "bgBlack",
    "ringBlend", "ringSize", "ringScale", "ringDX", "ringDY",
})


def classify_settings(keys=None):
    """({portable}, {local}) over the render parameters."""
    ks = set(DEFAULTS) if keys is None else set(keys)
    return frozenset(ks - _LOCAL_KEYS), frozenset(ks & _LOCAL_KEYS)




# Orientation is the one property of the output that no measurement depends on.
#
# The limb fit is a circle, MGN, FNRGF, NAFE and the tangential filter are all radial or
# tangential about that circle, and the Bayer decode was settled at read time.
# Turn the finished picture any way up and every number in the report is the
# number it was. So this belongs at the very last step, applied to the array on
# its way out -- never at read time, where it would change what is cached and
# cost a full re-stack to undo something purely cosmetic.
#
# It exists because a FITS file cannot say which way up the camera was. ROWORDER
# describes row order, not camera rotation, and there is no orientation keyword
# in FITS at all -- a portrait-shot frame arrives on its side and nothing in a
# corona can tell you so. A rotationally symmetric subject has no up.
_ORIENT = {"": lambda a: a,
           "flipv": lambda a: a[::-1],
           "fliph": lambda a: a[:, ::-1],
           "180":   lambda a: a[::-1, ::-1],
           "cw":    lambda a: np.rot90(a, -1),
           "ccw":   lambda a: np.rot90(a, 1)}


def apply_orient(a, orient):
    """Turn a finished image. Lossless: every one of these is a view permutation."""
    f = _ORIENT.get(str(orient or "").lower())
    return a if f is None else np.ascontiguousarray(f(a))


def _decim(a, q):
    """Decimate by q with an area average. See the note at the call site: plain
    subsampling of a fine detail layer aliases into coarse mottle."""
    if q <= 1:
        return np.asarray(a, np.float32)
    a = np.asarray(a, np.float32)
    H, W = a.shape[:2]
    h, w = H // q * q, W // q * q
    if h < q or w < q:
        return a[::q, ::q]
    out = a[:h, :w].reshape(h // q, q, w // q, q, *a.shape[2:]).mean(axis=(1, 3))
    return np.ascontiguousarray(out, np.float32)


def _fill_disc(a, cy, cx, Rm):
    """Continue the layer across the disc edge by reflecting it inward.

    The detail layers are a flat 0.5 inside the disc. Any blur taken across that
    boundary -- which is what Clarity and Grain smoothing subtract -- averages
    the plateau together with the corona and comes back too low just outside the
    limb, so the unsharp difference prints a bright rim. Measured on the
    reference layer, Clarity at 0.39 amplified the rim by 25% and at 1.0 by 64%;
    reflecting first removes most of that (0.0588 -> 0.0494 and 0.0772 -> 0.0532).

    Only the blurred VARIANTS are built from the filled copy. The layer itself
    is untouched, so nothing invented inside the disc reaches the output.
    """
    H, W = a.shape
    # the reflection reaches 2 Rm from the centre: work in that box only
    # (audit 2026-10-10: the full-frame trigonometry took 1.3 s for a disc
    # of 1.2 M px)
    b = int(np.ceil(2.0 * Rm)) + 2
    y0, y1 = max(0, int(cy) - b), min(H, int(cy) + b + 1)
    x0, x1 = max(0, int(cx) - b), min(W, int(cx) + b + 1)
    yy = np.arange(y0, y1, dtype=np.float32)[:, None] - cy
    xx = np.arange(x0, x1, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx)
    inside = r < Rm
    if not inside.any():
        return a
    rr = np.where(inside, 2.0 * Rm - r, r)
    th = np.arctan2(yy, xx)
    ys = np.clip(cy + rr * np.sin(th), 0, H - 1)
    xs = np.clip(cx + rr * np.cos(th), 0, W - 1)
    out = a.copy()
    sub = out[y0:y1, x0:x1]
    sub[inside] = ndimage.map_coordinates(a, [ys[inside], xs[inside]],
                                          order=1, mode="nearest")
    return out


# Amplification slider reference: see Layers.pconv_ref. The ratio, on the
# reference stack, between the 32 px mask's spread at Rmask-1.5 R and the old
# normaliser (0.25 x the 2 px mask's spread over the frame).
PCONV_REF_C = 6.25


class Layers:
    """Cached full-res layers, plus a decimated copy for interactive previews."""

    def __init__(self, wd, preview_decim=4):
        self.wd = wd
        from .oldnames import migrate_workdir
        migrate_workdir(wd)
        # How these products were built. Only the colour defaults read it, but
        # they have to: an import is already white-balanced (see IMPORT_DEFAULTS).
        self.mode = None
        try:
            self.mode = json.load(open(os.path.join(wd, "opts.json"))).get("mode")
        except Exception:
            pass
        geo = json.load(open(os.path.join(wd, "geometry.json")))
        self.cy, self.cx, self.R = geo["cy"], geo["cx"], geo["R"]
        self.Rmask = float(geo.get("Rmask", self.R + 4.0))
        self.limb_prof = geo.get("limb_prof")
        self.limb_margin = float(geo.get("limb_margin", self.Rmask - self.R))
        lum = np.load(os.path.join(wd, "hdr_lum.npy"))
        # THE 0.24 PROMINENCE LAYER: the picture is built on the corona without
        # its prominence light -- but its WHITE POINT stays the merge's, so taking
        # the brightest thing in the frame out does not re-stretch the corona.
        from . import promlayer as _plm
        self.has_promlayer = False
        _cl = os.path.join(wd, _plm.CORONA_LUM)
        _use_corona = (_plm.layer_mode() and os.path.exists(_cl)
                       and os.path.exists(os.path.join(wd, _plm.CORONA_RGB))
                       and os.path.exists(os.path.join(wd, _plm.LIGHT_FILE)))
        _hi_merge = float(np.percentile(lum, 99.97))
        if _use_corona:
            lum = np.load(_cl)
        self.shape = lum.shape
        H, W = lum.shape
        yy = np.arange(H, dtype=np.float32)[:, None] - self.cy
        xx = np.arange(W, dtype=np.float32)[None, :] - self.cx
        r = np.sqrt(yy * yy + xx * xx)
        # BLACK POINT FROM THE SKY, NOT FROM A PERCENTILE (fixed in 0.11.5)
        #
        # This used lo = percentile(lum, 2). On a wide field the sky IS most of
        # the frame, so that lands the sky within a noise sigma of the clip
        # point -- and then `xn` is a small difference between two nearly equal
        # numbers, which turns a tiny real variation in the sky into an
        # enormous one on screen. Measured on the reference set:
        #
        #                         corner   mid-edge   ratio   sky clipped
        #   the data itself                            1.030
        #   lo = p2          Bg   0.0478   0.0637      1.332      2.4%
        #   lo = sky - 5 sig Bg   0.1253   0.1284      1.025      0.0%
        #
        # A 3% brightness difference across the frame was being shown as 33%,
        # and 2.4% of the sky was crushed to pure black. That -- not any detail
        # layer -- is the "vignetting" that survived every layer being set to
        # zero.
        #
        # It also un-pins the radial flatten control: with the sky that close to
        # the floor, `rprof` sat on its 0.12 clamp everywhere in the outer field
        # (corner and mid-edge both exactly 0.1200), so radial flattening did
        # nothing out there. After the fix it reads 0.165-0.170 and works.
        # Net through both: 1.332 -> 1.013, against 1.030 in the data.
        hi = _hi_merge
        _far = r > 2.5 * max(float(self.R), 1.0)
        lo = float(np.percentile(lum, 2))
        if _far.sum() > 20000:
            _sv = lum[_far]
            _sm = float(np.median(_sv))
            _ss = 1.4826 * float(np.median(np.abs(_sv - _sm)))
            if np.isfinite(_sm) and _ss > 0:
                # never ABOVE the 1st percentile, so this can only ever clip
                # less than the old rule, never more
                lo = min(_sm - 5.0 * _ss, float(np.percentile(lum, 1)))
        del _far
        if not np.isfinite(lo) or hi <= lo:
            lo = float(np.percentile(lum, 2)); hi = _hi_merge
        self.black_point = lo
        self.lum_span = float(hi - lo)
        xn = np.clip((lum - lo) / (hi - lo), 0, 1)
        Bg = xn ** (1 / 3.0)
        # THE SKY PEDESTAL (2026-10-19). A sunset (or bright) sky adds a
        # smooth light level under the whole frame, and the black point above
        # deliberately keeps it (it sits 5 sigma under the sky). Radial flatten
        # then multiplies that pedestal along with the corona, so the sky
        # turns into a bright plateau while the corona still falls. Measured
        # here once, in xn units: the 2nd percentile of the outer frame
        # (beyond 80 % of the largest radius and beyond 3 R). The Sky pedestal
        # control takes that share of it off in linear light before the
        # envelope curve -- a constant, with no radial shape, so it can not
        # draw a circle (a radius-shaped gain that falls does: tested
        # 2026-10-19 and dropped).
        _rmax = float(r.max())
        _fm = (r > 0.8 * _rmax) & (r > 3.0 * max(float(self.R), 1.0))
        if _fm.sum() < 2000:
            _fm = r > 3.0 * max(float(self.R), 1.0)
        self.sky_p3 = float(np.percentile(xn[_fm], 2)) if _fm.sum() > 100 else 0.0
        del _fm
        # Sized from the image, not capped at a literal 6000 px: on a larger
        # sensor, or with the disc off-centre, every radius past the cap
        # collapsed into one bin and the radial-flatten control quietly stopped
        # working in the outer field.
        #
        # Built by sorting once instead of scanning the whole frame 1500 times.
        # The old loop was ~2 minutes on a 45 MP frame, paid on every load.
        nr = int(r.max()) + 2
        rid = np.clip(r.astype(np.int32), 0, nr - 1)
        nb = (nr + 3) // 4
        bins = rid.ravel() // 4
        order = np.argsort(bins, kind="stable")
        bs = bins[order]
        vs = Bg.ravel()[order]
        edges = np.searchsorted(bs, np.arange(nb + 1))
        prof = np.zeros(nr, np.float32)
        for kb in range(nb):
            a, b = edges[kb], edges[kb + 1]
            if b - a > 300:
                prof[kb * 4:min(kb * 4 + 4, nr)] = np.median(vs[a:b])
        del order, bs, vs, bins
        ok = prof > 0
        if ok.any():
            idx = np.flatnonzero(ok)
            prof[~ok] = np.interp(np.flatnonzero(~ok), idx, prof[idx])
        prof = ndimage.gaussian_filter1d(prof, 25)
        self.prof_max = float(max(prof.max(), 1e-6))   # for the Sky pedestal
        prof /= max(prof.max(), 1e-6)
        # INTERPOLATE, do not round the radius. `prof[rid]` with
        # rid = r.astype(int) makes the divisor piecewise-constant inside each
        # one-pixel-wide annulus, so radial flattening divides the picture by a
        # staircase and prints concentric rings. Measured on a reference frame,
        # the step between neighbouring integer radii is 0.28% of the local
        # level near the limb -- small, but perfectly circular and coherent,
        # which is what both the eye and the detail filters pick out. Reported
        # as "radial flatten introduces some radial pattern; with it off, gone".
        rprof = np.maximum(
            np.interp(r, np.arange(nr, dtype=np.float32), prof),
            0.12).astype(np.float32)
        # Kept so the page can evaluate the profile itself. Sending it as a
        # full-resolution 8-BIT image was the second ring source: in the outer
        # field only 1-9% of radii differed at all, leaving wide flat annuli
        # separated by jumps of up to 2%. It is one number per radius, so there
        # is no reason to rasterise it.
        self.rprof_1d = prof.astype(np.float32)

        mg = np.load(os.path.join(wd, "mgn.npy"))
        _p1, _p997 = np.percentile(mg, [1, 99.7])     # one partition for both (audit C10)
        mg = np.clip((mg - _p1) / (_p997 - _p1), 0, 1)
        _mfp = os.path.join(wd, "mgn_fine.npy")
        self.has_mgn_fine = os.path.exists(_mfp)
        if self.has_mgn_fine:
            mgf = np.load(_mfp)
            _p1, _p997 = np.percentile(mgf, [1, 99.7])
            mgf = np.clip((mgf - _p1) / (_p997 - _p1), 0, 1)
        D = np.load(os.path.join(wd, "fnrgf.npy"))
        nfp = os.path.join(wd, "nafe.npy")
        # ABSENT, NOT FLAT (0.22.78). A workdir stacked before NAFE existed got
        # a constant 0.5 here, which is not "no NAFE" -- the default nafeMix of
        # 0.15 then blended 15% of a flat field into mg and fn and took ~5% of
        # the local contrast out of the picture, with the slider still moving
        # and nothing in the log. Leaving the key out makes the blend below skip
        # it, the same way a missing promdet is handled.
        self.has_nafe = NAFE_ENABLED and os.path.exists(nfp)
        nfl = np.load(nfp) if self.has_nafe else None
        fnl = np.clip(D / 8.0 + 0.5, 0, 1)     # raw sigma units, ±4σ window
        del D
        inner = np.load(os.path.join(wd, "inner.npy"))
        inner0 = np.load(os.path.join(wd, "inner0.npy"))
        # THE MOON LAYER (moonlayer.py, 0.24) when the work directory has
        # one; the old Earthshine-option layer otherwise
        # (or its Force earthshine variant when that box is ticked)
        from . import moonlayer as _mlm
        _mlp = _mlm.layer_path(wd)
        ep = _mlp if os.path.exists(_mlp) else os.path.join(wd, "earth.npy")
        self.has_earth = os.path.exists(ep)
        earth = (np.load(ep).astype(np.float32) if self.has_earth
                 else np.full(lum.shape, 0.5, np.float32))
        if earth.shape != lum.shape:
            self.has_earth = False
            earth = np.full(lum.shape, 0.5, np.float32)
        # THE MOON GLOW'S RADIAL SHAPE (Moon layer build 12): measured on this
        # set's Moon-aligned stack when it shows one, the sample dataset's
        # otherwise -- the glow itself takes its brightness from the corona
        # beside the limb, so it works on every set
        self.glow_shape = list(_mlm.DEFAULT_GLOW_SHAPE)
        try:
            _mm = json.load(open(os.path.join(wd, _mlm.MOON_META)))
            # only where the disc's light was confirmed as the real Moon's
            # (the maria check): on a set where it was not, the stack's rings
            # are noise -- measured on a thin test set, a shape that jumped
            # from 0.07 at 0.75 R to 0.74 at 0.95 R and drew a grey ring
            _ok = str((_mm.get("maria_check") or {}).get("verdict", "")) == "confirmed"
            _gs = _mm.get("glow_shape") if (int(_mm.get("build", 0)) >= 12 and _ok) else None
            if isinstance(_gs, list) and len(_gs) == len(self.glow_shape):
                self.glow_shape = [float(v) for v in _gs]
        except Exception:
            pass
        self.glow_shape = glow_profile(self.glow_shape)
        gate = np.load(os.path.join(wd, "prom.npy"))
        pelp = os.path.join(wd, "tangential.npy")
        pel = np.load(pelp) if os.path.exists(pelp) else np.full(lum.shape, 0.5, np.float32)
        from .pipeline import load_big
        hdr = load_big(os.path.join(wd, _plm.CORONA_RGB if _use_corona else "hdr_rgb.npy"))
        Ls = _pgauss(lum, 6)
        # Colour is only meaningful where something was actually detected.
        #
        # The divisor used to be floored at a literal 1e-3 in linear luminance
        # units, which means nothing across cameras and exposures. On a short,
        # noisy bracket the far field sits near zero, each channel's ratio slams
        # into its [0.2, 3.0] clip in a random direction, and the render paints
        # the sky as fully saturated RGB speckle. Floor at the sky's own noise
        # instead, and fade the chroma to neutral where the signal is not above
        # it -- an undetected sky has no colour to report.
        _sk = Ls[r > 0.80 * float(r.max())]
        if _sk.size > 5000:
            _bg = float(np.median(_sk))
            _nz = 1.4826 * float(np.median(np.abs(_sk - _bg))) + 1e-9
        else:
            _bg, _nz = 0.0, max(float(np.median(Ls)) * 1e-3, 1e-9)
        _floor = max(_bg + 2.0 * _nz, 1e-9)
        # SMOOTHSTEP, AND OVER A WIDER SPAN. This used to be
        # np.clip((Ls - _floor) / (4 * _nz), 0, 1) -- a linear ramp with the
        # corners left on, so the derivative jumped at both ends of it.
        #
        # In the far field the luminance falls slowly with radius, so four
        # sigmas of it occupy a narrow annulus, and a chroma that is fading in a
        # straight line and then stops dead draws a RING there. It was found by
        # setting the white balance to None, which puts a strong green inside
        # against the exactly-neutral far field and makes the boundary obvious;
        # it is present at every white balance, just quieter. The check that
        # settles what it is: the ring is not in the single raws even
        # pushed hard in curves, and it cannot be -- this fade exists only here.
        #
        # 8 sigmas instead of 4, with a smoothstep, so both knees are C1. The
        # fade still reaches exactly neutral at the floor, which is the point of
        # it: an undetected sky has no colour to report, and letting its chroma
        # noise through is what this was written to stop.
        _t = np.clip((Ls - _floor) / (8.0 * _nz), 0.0, 1.0)
        _conf = (_t * _t * (3.0 - 2.0 * _t)).astype(np.float32)
        del _t
        # WHERE THE FADE GOES WHEN THE SKY WAS SUBTRACTED (0.24). With the
        # sky in the merge, the far field's colour IS the sky's and fading it to
        # neutral is harmless. With the sky subtracted it is the corona's own
        # colour (and a floor in that colour) all the way out -- on the reference
        # set R:G:B 1.59 : 0.88 : 0.44 of luminance, a low Sun's reddened
        # corona -- and fading THAT to neutral put a hue edge around the whole
        # corona at 3-4.5 R: a brown ring against grey under the camera's
        # balance, a grey ring against blue under the corona white. So when the
        # pipeline reports the sky subtracted, the fade goes to the far field's
        # measured colour instead, and the colour is continuous through the edge.
        _fade_to = np.ones(3, np.float32)
        try:
            _ssub = (json.load(open(os.path.join(wd, "report.json"))).get("sky_sub") or {})
        except Exception:
            _ssub = {}
        if _ssub.get("applied"):
            _fm = r > 0.72 * float(r.max())
            if _fm.sum() > 10000:
                _fc = np.median(np.asarray(hdr[::4, ::4], np.float32)[_fm[::4, ::4]].reshape(-1, 3), axis=0)
                _fl = 0.2126 * _fc[0] + 0.7152 * _fc[1] + 0.0722 * _fc[2]
                if np.isfinite(_fc).all() and _fc.min() > 0 and _fl > 0:
                    _fade_to = np.clip(_fc / _fl, 0.2, 3.0).astype(np.float32)
            del _fm
        self.colour_fade_to = _fade_to
        ratio = np.empty(lum.shape + (3,), np.float32)
        for c in range(3):
            rc = _pgauss(
                np.ascontiguousarray(hdr[:, :, c]), 6) / np.maximum(Ls, _floor)
            ratio[:, :, c] = _fade_to[c] + _conf * (rc - _fade_to[c])
            del rc
        self.colour_floor = float(_floor)
        self.colour_conf_frac = float((_conf > 0.5).mean())
        # THE CORONA AS A WHITE REFERENCE, measured here so it costs no re-run.
        #
        # The K-corona is photospheric light Thomson-scattered off free
        # electrons, and Thomson scattering is wavelength-independent. The inner
        # corona therefore carries the SUN's spectrum: it is the one thing in
        # the frame that is white by physics rather than by convention. The
        # dusty F-corona is redder and takes over further out, so the reference
        # is taken close in, at 1.05-1.6 R, and the genuine outward reddening
        # the file contains is left alone.
        #
        # WHY IT IS MEASURED FOR EVERY DATASET, not only for the ones that
        # arrived without a camera white balance. `neutralise_corona_colour`
        # has always done this in the pipeline, gated on there being no camera
        # white balance to use -- on the theory that a raw bracket keeps the
        # body's own numbers and is therefore already right. Measured on a
        # raw test bracket that HAS camera white balance, the merged corona
        # reads R/G 1.95 and B/G 0.28 at 1.05 R: twice the red and a quarter of
        # the blue. The pipeline's own prominence gate reports the same thing
        # from the other side ("corona R/GB 3.02") and has been calibrated
        # around it for as long as it has existed. So the gate was wrong, and
        # the gains belong to every dataset as a CONTROL rather than to a few as
        # an automatic fallback.
        #
        # Stored, never applied here. `coronaNeutral` in the render decides how
        # much of it to use, so the default picture is unchanged and the
        # correction is adjustable without re-stacking.
        self.corona_gain = np.ones(3, np.float32)
        self.corona_r_over_gb = None
        try:
            _cm = (r > 1.05 * self.R) & (r < 1.60 * self.R)
            if _cm.sum() >= 2000:
                _md = np.median(hdr[_cm].reshape(-1, 3),
                                axis=0).astype(np.float64)
                if np.isfinite(_md).all() and _md.min() > 0:
                    _l = 0.2126 * _md[0] + 0.7152 * _md[1] + 0.0722 * _md[2]
                    _gg = _l / _md
                    # A few times' correction is a colour cast; more than that
                    # is a broken channel or a mono frame read as colour, and
                    # dividing by it would invent colour rather than correct it.
                    if float(_gg.max() / max(_gg.min(), 1e-6)) <= 8.0:
                        self.corona_gain = _gg.astype(np.float32)
                        self.corona_r_over_gb = float(
                            _md[0] / max(0.5 * (_md[1] + _md[2]), 1e-9))
            del _cm
        except Exception:
            pass
        # Keep the confidence map. Neutralising the sky cast has to be applied
        # WITH it: `ratio` above is already faded to exactly neutral wherever
        # the signal is below the noise, so dividing that region by the sky's
        # colour a second time does not neutralise anything -- it tips an
        # already-grey sky blue. Weighted by confidence the correction is
        # consistent: full where there is real chroma to correct, absent where
        # the chroma was discarded. (0.11.4)
        self._cconf = _conf
        # colour of the sky far from the corona. At low sun altitude extinction
        # crushes blue, so the background carries a real yellow-green cast that
        # is atmosphere, not corona; dividing it out neutralises the sky while
        # leaving the corona's own (very different) colour recognisable.
        # Measured on the HDR itself, not on `ratio` (fixed in 0.11.4).
        # `ratio` carries the confidence fade above, which drives it to exactly
        # 1.0 wherever the signal is near the noise floor -- which is precisely
        # this region. Mean confidence out here measures 0.015, so the old
        # measurement returned R 1.000 G 1.000 B 1.000 on a sky whose real
        # colour is R 0.985 G 1.037 B 0.681, and the Neutralise sky cast slider
        # did nothing at any setting.
        rmx = float(r.max())
        farm = r > 0.72 * rmx
        if farm.sum() > 10000:
            # subsampled: hdr is a memmap and this region is tens of millions
            # of pixels; a median over every 4th row and column is the same
            # number for a fraction of the memory
            _fs = farm[::4, ::4]
            _hs = np.asarray(hdr[::4, ::4], np.float32)[_fs].reshape(-1, 3)
            bc = (np.median(_hs, axis=0).astype(np.float32) if _hs.shape[0] > 2000
                  else np.ones(3, np.float32))
            del _hs, _fs
            if not np.isfinite(bc).all() or bc.min() <= 0:
                bc = np.ones(3, np.float32)
        else:
            bc = np.ones(3, np.float32)
        bl = 0.2126 * bc[0] + 0.7152 * bc[1] + 0.0722 * bc[2]
        self.bg_chroma = np.clip(bc / max(float(bl), 1e-6), 0.3, 3.0).astype(np.float32)
        # No sky cast is left to neutralise once the sky was subtracted: the far
        # field is the corona's own colour (see _fade_to above). Dividing by it
        # whitened the corona where the colour is trusted and not beyond, which
        # is the same hue edge the other way round (0.24).
        if bool((_ssub or {}).get("applied")):
            self.bg_chroma = np.ones(3, np.float32)
        # The prominence detail layer is optional: a workdir built before 0.18
        # does not have one, and a run whose gate found nothing does not write
        # one. When it is missing the key is ABSENT, not filled with 0.5 --
        # a flat 0.5 is NOT the identity here, because the blend pulls `det`
        # TOWARDS the layer, so a flat one would erase detail inside the gate
        # rather than do nothing. Caught by the fallback test, which is the
        # only reason this comment is not still claiming otherwise.
        _pdp = os.path.join(wd, "promdet.npy")
        self.has_promdet = os.path.exists(_pdp)
        # PARTIAL-CONVOLUTION CHAIN: the log-mapped base and its set of unsharp masks. Both
        # optional -- a workdir stacked before 0.22.64 has neither, and the
        # renderer falls back to the multiplicative path with pconvMix ignored.
        _hp, _hl = os.path.join(wd, "pconv.npy"), os.path.join(wd, "pconv_log.npy")
        self.has_pconv = os.path.exists(_hp) and os.path.exists(_hl)
        self.pconv_scales, self.pconv_rms, self.pconv_rms_struct = [], [], []
        if self.has_pconv:
            _hm = np.load(_hp, mmap_mode="r")
            self.n_pconv = int(_hm.shape[0])
            try:
                _rep = json.load(open(os.path.join(wd, "report.json")))
                _hs = (_rep.get("pconv") or {})
                self.pconv_scales = [float(x) for x in _hs.get("scales", [])]
                self.pconv_rms = [float(x) for x in _hs.get("rms", [])]
                self.pconv_rms_struct = [float(x)
                                        for x in _hs.get("rms_struct", [])]
            except Exception:
                pass
            if len(self.pconv_rms) != self.n_pconv:
                # Measure it here rather than render with an unknown scale.
                # ROBUSTLY: a plain std over the whole plane is dominated by the
                # occulted disc, where the masks are the difference between a
                # black plateau and a partial convolution that has no data to
                # work with. On the reference fixture that read 3.4e-2 against a
                # true 5.7e-3 -- a factor of six, straight into the slider scale.
                #
                # Excluding the disc, which is the SAME estimator build_pconv
                # records, so a slider means one thing whichever path measured
                # it. A robust spread was tried instead and reads half the value
                # on this data: the masks are peaky, most of the frame carries
                # nothing, and MAD is not std on a distribution like that.
                _keep = (r[::8, ::8] > self.Rmask)
                self.pconv_rms = []
                for i in range(self.n_pconv):
                    _s = np.asarray(_hm[i, ::8, ::8], np.float32)[_keep]
                    _s = _s[np.isfinite(_s)]
                    self.pconv_rms.append(float(np.std(_s)) if _s.size else 1.0)
                del _keep
            if not self.pconv_scales:
                from .detail import PCONV_SCALES as _HS
                self.pconv_scales = [float(x) for x in _HS[:self.n_pconv]]
            # the k the masks were BUILT at; the render can move away from it
            self.pconv_resp = []
            try:
                _hj = (json.load(open(os.path.join(
                    wd, "report.json"))).get("pconv") or {})
                self.pconv_logk = float(_hj.get("logK", 6.0))
                self.pconv_resp = [float(x) for x in _hj.get("resp", [])]
            except Exception:
                self.pconv_logk = 6.0
            # THE AMPLIFICATION SLIDER'S REFERENCE (0.23.9): the spread of the
            # COARSEST mask just outside the limb, Rmask to 1.5 R. Measured on
            # the reference stack that shell of the 32 px mask is 99%
            # structure, while the figure used before (rms_struct[0], the 2 px
            # mask over the whole frame) was a fixed 25% of a spread made of
            # far-field noise -- the photon model reads 13-24% high at 1.5-4 R,
            # so total^2 - noise^2 went negative on every scale and every
            # scale sat on the floor. PCONV_REF_C = 6.25 is that stack's ratio
            # between the two, so any slider value gives the picture it gave
            # before on the reference set; other stacks now get the same
            # amount of STRUCTURE per slider unit, not the same amount of noise.
            # Computed here from pconv.npy, so no mask rebuild is needed.
            self.pconv_ref = 0.0
            try:
                _top = self.n_pconv - 1
                _q = 4
                _mt = np.asarray(_hm[_top, ::_q, ::_q], np.float32)
                _ry = (np.arange(_mt.shape[0], dtype=np.float32) * _q - self.cy)[:, None]
                _rx = (np.arange(_mt.shape[1], dtype=np.float32) * _q - self.cx)[None, :]
                _rq = np.sqrt(_ry * _ry + _rx * _rx)
                _sh = (_rq > self.Rmask) & (_rq < 1.5 * float(self.R)) & (_mt != 0) & np.isfinite(_mt)
                if _sh.sum() > 1000:
                    self.pconv_ref = float(np.std(_mt[_sh]))
                del _mt, _ry, _rx, _rq, _sh
            except Exception:
                self.pconv_ref = 0.0
            # the per-pixel sigma of im_log; absent on masks built before
            # 0.22.74, in which case the noise threshold is simply unavailable
            _hs = os.path.join(wd, "pconv_sigma.npy")
            self.has_pconv_sigma = (os.path.exists(_hs)
                                   and len(self.pconv_resp) == self.n_pconv)
        self.full = {"bg": Bg, "rprof": rprof, "mgn": mg, "fnrgf": fnl,
                     "inner": inner, "inner0": inner0, "earth": earth,
                     "prom": gate, "pel": pel, "ratio": ratio,
                     "cconf": self._cconf}
        if self.has_nafe:
            self.full["nafe"] = nfl
        if self.has_mgn_fine:
            self.full["mgn_fine"] = mgf
        if self.has_promdet:
            self.full["promdet"] = np.load(_pdp, mmap_mode="r")
        if self.has_pconv:
            self.full["pconvlog"] = np.load(_hl, mmap_mode="r")
            if self.has_pconv_sigma:
                self.full["pconvsigma"] = np.load(_hs, mmap_mode="r")
            for i in range(self.n_pconv):
                self.full[f"pconv{i}"] = _hm[i]
        q = preview_decim
        # THE PREVIEW IS AREA-AVERAGED, NOT SUBSAMPLED.
        #
        # This used to be `v[::q, ::q]`, which throws away 15 of every 16 pixels
        # with no prefilter. On a detail layer whose finest scale is 1.4 px that
        # is aliasing, and aliasing of fine radial threads does not look like
        # missing detail -- it looks like COARSE detail, because the energy folds
        # down into low frequencies as mottle. The preview was therefore a
        # systematically rougher picture than the export it was supposed to
        # stand for, and every judgement about "too coarse" was being made on
        # it. Averaging costs nothing and makes the preview an honest miniature.
        self.prev = {k: _decim(v, q) for k, v in self.full.items()}
        # clarity/smoothing variants (preview scale; full-res computed on demand)
        for key in (("mgn", "fnrgf") + (("nafe",) if self.has_nafe else ())
                    + (("mgn_fine",) if self.has_mgn_fine else ())):
            f = _fill_disc(self.prev[key], self.cy / q, self.cx / q, self.Rmask / q)
            self.prev[key + "_lo"] = _pgauss(f, 8.0 / q * 2)
            self.prev[key + "_sm"] = _pgauss(f, 0.6)
            del f
        self.prev_decim = q
        # THE 0.24 PROMINENCE LAYER: its maps on the disc box at full resolution
        # (the full-frame arrays would cost ~0.7 GB), and full-frame at preview
        # scale, area-averaged on the same q grid as everything else.
        self.pl_box, self.pl_full = None, None
        if _use_corona:
            try:
                _r = _plm.display_maps(wd, geo)
                if _r is not None:
                    self.pl_box, self.pl_full = _r
                    self.has_promlayer = True
                    y0, y1, x0, x1 = self.pl_box
                    Y0, X0 = y0 // q * q, x0 // q * q
                    Y1, X1 = min(-(-y1 // q) * q, H), min(-(-x1 // q) * q, W)
                    hp_, wp_ = self.prev["bg"].shape
                    for _k, _v in self.pl_full.items():
                        _sh = (Y1 - Y0, X1 - X0) + _v.shape[2:]
                        _tmp = np.zeros(_sh, np.float32)
                        if _k == "C":
                            _tmp[...] = 1.0
                        _tmp[y0 - Y0:y1 - Y0, x0 - X0:x1 - X0] = _v
                        _d = _decim(_tmp, q)
                        _full = np.zeros((hp_, wp_) + _v.shape[2:], np.float32)
                        if _k == "C":
                            _full[...] = 1.0
                        _ty, _tx = Y0 // q, X0 // q
                        _hh = min(_d.shape[0], hp_ - _ty); _ww = min(_d.shape[1], wp_ - _tx)
                        _full[_ty:_ty + _hh, _tx:_tx + _ww] = _d[:_hh, :_ww]
                        self.prev["pl_" + _k] = _full
                    del _tmp, _d, _full
            except Exception as _e:
                print(f"prominence layer maps not loaded ({_e})")
                self.has_promlayer = False
        # THE STAR LAYER (stars.py): each star's light as a small patch at full
        # resolution in the merge's luminance units, and full-frame at preview
        # scale, area-averaged on the same q grid as everything else. Per star
        # also the corona's grain amplitude around it on both grids, which the
        # overlay divides the picture's grain by to get the local display gain.
        # THE INNER DETAIL LAYER (detail.build_inner_detail), log units
        self.has_inner_detail = False
        _idp = os.path.join(wd, "inner_detail.npy")
        if os.path.exists(_idp):
            try:
                self.full["indet"] = np.load(_idp, mmap_mode="r")
                _hp, _wp = self.prev["bg"].shape
                self.prev["indet"] = _decim(self.full["indet"], q)[:_hp, :_wp]
                self.has_inner_detail = True
            except Exception as _e:
                print(f"inner detail layer not loaded ({_e})")
        self.has_band_detail = False
        _bdp = os.path.join(wd, "band_detail.npy")
        if os.path.exists(_bdp):
            try:
                self.full["bdet"] = np.load(_bdp, mmap_mode="r")
                _hp, _wp = self.prev["bg"].shape
                self.prev["bdet"] = _decim(self.full["bdet"], q)[:_hp, :_wp]
                self.has_band_detail = True
            except Exception as _e:
                print(f"filament detail layer not loaded ({_e})")
        self.has_band_fine = False
        _bfp = os.path.join(wd, "band_detail_fine.npy")
        if self.has_band_detail and os.path.exists(_bfp):
            try:
                self.full["bdetf"] = np.load(_bfp, mmap_mode="r")
                _hp, _wp = self.prev["bg"].shape
                self.prev["bdetf"] = _decim(self.full["bdetf"], q)[:_hp, :_wp]
                self.has_band_fine = True
            except Exception as _e:
                print(f"fine filament detail layer not loaded ({_e})")
        self.has_thread_detail = False
        _tdp = os.path.join(wd, "thread_detail.npy")
        if os.path.exists(_tdp):
            try:
                self.full["tdet"] = np.load(_tdp, mmap_mode="r")
                _hp, _wp = self.prev["bg"].shape
                self.prev["tdet"] = _decim(self.full["tdet"], q)[:_hp, :_wp]
                self.has_thread_detail = True
            except Exception as _e:
                print(f"thread detail layer not loaded ({_e})")
        self.has_stars, self.st_full, self.st_prev = False, [], []
        if _use_corona:
            try:
                from . import stars as _stm
                _sl = _stm.load_layer(wd)
                if _sl is not None:
                    _bx, _pp, _cc, _pk, _ce = _sl
                    hp_, wp_ = self.prev["bg"].shape
                    _pL = np.zeros((hp_, wp_), np.float32)
                    _pN = np.zeros((hp_, wp_), np.float32)
                    _pC = np.ones((hp_, wp_, 3), np.float32)
                    for (_y0, _x0, _h, _w), _p, _c, _k, (_cy, _cx, _ra) in zip(_bx, _pp, _cc, _pk, _ce):
                        _y0, _x0, _h, _w = int(_y0), int(_x0), int(_h), int(_w)
                        _Np = (_p / max(float(_k), 1e-30)).astype(np.float32)
                        _c = np.asarray(_c, np.float32)
                        ri, ro = _stm.rings(float(_ra), 1)
                        sf = _stm._hp_mad(lum, float(_cy), float(_cx), ri, ro)
                        self.st_full.append((float(_cy), float(_cx), ri, ro, sf, _y0, _x0,
                                             _p.astype(np.float32), _Np, _c))
                        # preview: the patch on the q grid
                        Y0, X0 = _y0 // q * q, _x0 // q * q
                        Y1, X1 = -(-(_y0 + _h) // q) * q, -(-(_x0 + _w) // q) * q
                        _tl = np.zeros((Y1 - Y0, X1 - X0), np.float32); _tn = _tl.copy()
                        _tl[_y0 - Y0:_y0 - Y0 + _h, _x0 - X0:_x0 - X0 + _w] = _p
                        _tn[_y0 - Y0:_y0 - Y0 + _h, _x0 - X0:_x0 - X0 + _w] = _Np
                        _dl, _dn = _decim(_tl, q), _decim(_tn, q)
                        _ty, _tx = Y0 // q, X0 // q
                        _hh = min(_dl.shape[0], hp_ - _ty); _ww = min(_dl.shape[1], wp_ - _tx)
                        if _hh <= 0 or _ww <= 0:
                            continue
                        _pL[_ty:_ty + _hh, _tx:_tx + _ww] += _dl[:_hh, :_ww]
                        _pN[_ty:_ty + _hh, _tx:_tx + _ww] = np.maximum(
                            _pN[_ty:_ty + _hh, _tx:_tx + _ww], _dn[:_hh, :_ww])
                        _pC[_ty:_ty + _hh, _tx:_tx + _ww][_dl[:_hh, :_ww] > 0] = _c
                        # the corona's grain on the preview grid, around the star
                        rpi, rpo = _stm.rings(float(_ra), q)
                        _m = int(np.ceil(rpo + 2)) * q
                        _wy0, _wx0 = max(0, int(_cy) - _m) // q * q, max(0, int(_cx) - _m) // q * q
                        _win = np.asarray(lum[_wy0:int(_cy) + _m, _wx0:int(_cx) + _m], np.float32)
                        _win = _win[:_win.shape[0] // q * q, :_win.shape[1] // q * q]
                        sp = _stm._hp_mad(_decim(_win, q), (_cy - _wy0 - (q - 1) / 2.0) / q,
                                          (_cx - _wx0 - (q - 1) / 2.0) / q, rpi, rpo)
                        self.st_prev.append(((_cy - (q - 1) / 2.0) / q, (_cx - (q - 1) / 2.0) / q,
                                             rpi, rpo, sp, _ty, _tx,
                                             _dl[:_hh, :_ww], _dn[:_hh, :_ww], _c))
                    self.prev["st_L"], self.prev["st_N"], self.prev["st_C"] = _pL, _pN, _pC
                    self.st_lmax = float(max(_pL.max(), 1e-30))
                    self.has_stars = bool(self.st_full)
            except Exception as _e:
                print(f"star layer not loaded ({_e})")
                self.has_stars = False
        self.reload_comets()
        # HOW MUCH OF EACH MASK THE PREVIEW'S AREA AVERAGE REMOVES.
        #
        # Averaging 4x4 is the honest way to shrink a picture, and for every
        # LINEAR term the preview is then a true miniature of the export: the
        # amplification is a weighted sum of the masks, so averaging the masks
        # and summing gives the same answer as summing and averaging.
        #
        # The NOISE THRESHOLD is not linear, and that is where the preview and
        # the export came apart. It compares |M| against k*resp*sigma. A 2 px
        # unsharp mask is zero-mean over a 4 px box, so the average knocks its
        # amplitude down to about a third -- while `pconv_sigma` is a smooth
        # photon-noise map that the same average leaves untouched. Measured on
        # the smoke fixture, preview std / full-res std per scale:
        #
        #     2 px 0.29   4 px 0.45   8 px 0.70   16 px 0.90   32 px 0.96
        #
        # So at one slider setting the threshold was cutting the 2 px mask at
        # roughly 3.5x its intended level on screen and at the intended level in
        # the TIFF: the preview looked cleaner than the file it stood for, which
        # is the same class of dishonesty the area average was introduced to fix
        # and the reason the export could look grainier than what was tuned.
        #
        # The fix is NOT to subsample the masks instead. That would restore the
        # amplitude by aliasing the finest layers in the app -- the 2 px mask is
        # the worst case there is for it -- and buy an honest threshold with a
        # dishonest picture. Scale the THRESHOLD by the same factor the average
        # took out, and the preview cuts the same FRACTION of coefficients the
        # export does while staying a true miniature.
        #
        # Measured per work directory rather than assumed: the ratio depends on
        # the plate scale, which is why it is not a constant in the code.
        self.pconv_prev_att = []
        if self.has_pconv:
            _rr = np.hypot(
                np.arange(self.full["bg"].shape[0], dtype=np.float32)[:, None]
                - self.cy,
                np.arange(self.full["bg"].shape[1], dtype=np.float32)[None, :]
                - self.cx)
            _mf = _rr[::8, ::8] > self.Rmask          # corona only; the disc is 0
            _mp = _rr[::q, ::q][:self.prev["pconv0"].shape[0],
                                :self.prev["pconv0"].shape[1]] > self.Rmask
            del _rr
            for i in range(self.n_pconv):
                try:
                    _sf = float(np.std(np.asarray(
                        self.full[f"pconv{i}"][::8, ::8], np.float32)[_mf]))
                    _sp = float(np.std(np.asarray(
                        self.prev[f"pconv{i}"], np.float32)[_mp]))
                    _a = _sp / _sf if _sf > 1e-12 else 1.0
                except Exception:
                    _a = 1.0
                self.pconv_prev_att.append(
                    float(_a) if np.isfinite(_a) and 0 < _a <= 1.0 else 1.0)
            del _mf, _mp
        _geom_for_fill["g"] = (self.cy, self.cx, self.Rmask)   # full-res variants
        self.flat_range = None
        self.flat_error = None
        self._load_flat(geo)
        self._load_noise(wd)
        self.reload_contact()

    def reload_comets(self):
        """The confirmed comets of this folder (comets.py) on the export's and
        the preview's grid; read again after an answer on the page."""
        self.cm_full, self.cm_prev = [], []
        try:
            from . import comets as _cm
            self.cm_full = _cm.patches(self.wd, 1)
            self.cm_prev = _cm.patches(self.wd, self.prev_decim)
        except Exception as _e:
            print(f"comets not loaded ({_e})")
        self.has_comet = bool(self.cm_full)

    def reload_earth(self):
        """Swap the Moon layer for the one the Force earthshine box now asks
        for (moonlayer.layer_path), at full and at preview scale. True when a
        layer was loaded."""
        from . import moonlayer as _mlm
        ep = _mlm.layer_path(self.wd)
        if not os.path.exists(ep):
            return False
        e = np.load(ep).astype(np.float32)
        if e.shape != self.full["earth"].shape:
            return False
        self.full["earth"] = e
        self.prev["earth"] = _decim(e, self.prev_decim)
        return True
    def _load_flat(self, geo):
        """The master flat as a QC view.

        It is the one cached product that is neither aligned nor trimmed, so it
        has to be cut down to the layer grid before it can be shown beside the
        others -- crop_origin says where that grid sits in the sensor frame.
        Displayed on its own p0.5-p99.5, because a 16% falloff shown linearly
        over 0..1 is invisible, which is exactly the kind of thing this view
        exists to catch.

        The layer grid is FULL sensor resolution (the merge demosaics to it),
        while the master flat is a Bayer array on that same grid. The first
        version of this reduced the flat to superpixels -- which does kill the
        Bayer checkerboard, but leaves it at half the layer grid, so the crop
        could never match and the view silently never appeared. Reduce to
        superpixels and then put it BACK on the full grid: the checkerboard is
        gone and the geometry lines up with everything else.
        """
        p = os.path.join(self.wd, "masterflat.npy")
        if not os.path.exists(p):
            return False
        try:
            m = np.load(p).astype(np.float32)
            h2, w2 = m.shape[0] // 2, m.shape[1] // 2
            sp = m[:2 * h2, :2 * w2].reshape(h2, 2, w2, 2).mean(axis=(1, 3))
            del m
            H, W = self.full["bg"].shape
            # crop_origin is in full-res px and even (Bayer phase), so it maps
            # exactly onto the superpixel grid; crop there, then expand, so the
            # full-res copy that gets made is only the size of the view.
            oy, ox = geo.get("crop_origin") or (0, 0)
            oy, ox = int(oy) // 2, int(ox) // 2
            nh, nw = (H + 1) // 2, (W + 1) // 2
            if sp.shape[0] < oy + nh or sp.shape[1] < ox + nw:   # old cache/odd size
                oy = max((sp.shape[0] - nh) // 2, 0)
                ox = max((sp.shape[1] - nw) // 2, 0)
            sp = sp[oy:oy + nh, ox:ox + nw]
            if sp.shape != (nh, nw):
                self.flat_error = (f"master flat {sp.shape} does not cover the "
                                   f"{nh}x{nw} view grid")
                return False
            f = np.repeat(np.repeat(sp, 2, axis=0), 2, axis=1)[:H, :W]
            del sp
            lo, hi = np.percentile(f, [0.5, 99.5])
            self.flat_range = (float(f.min()), float(f.max()), float(lo), float(hi))
            f = np.clip((f - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)
            self.full["flat"] = f
            self.prev["flat"] = f[::self.prev_decim, ::self.prev_decim]
            return True
        except Exception as e:
            # Never take the render down for a QC view -- but say so, because a
            # silently missing button is what hid the bug above for a release.
            self.flat_error = f"{type(e).__name__}: {e}"
            sys.stderr.write(f"master-flat preview unavailable ({e})\n")
            return False

    @property
    def has_flat(self):
        return "flat" in self.full

    def _load_noise(self, wd):
        """The Noise view (noisemap.py): the measured noise of this merge,
        relative to the local brightness. Only when the run measured it."""
        self.noise_info = None
        try:
            from . import noisemap as _nm
            v = _nm.display(wd, 1)
            if v is None or v.shape != self.full["bg"].shape:
                return False
            self.full["noise"] = v
            self.prev["noise"] = v[::self.prev_decim, ::self.prev_decim]
            try:
                self.noise_info = json.load(open(os.path.join(wd, "noise_map.json")))
            except Exception:
                self.noise_info = None
            return True
        except Exception as e:
            sys.stderr.write(f"noise view unavailable ({e})\n")
            return False

    @property
    def has_noise(self):
        return "noise" in self.full

    def reload_contact(self):
        p = os.path.join(self.wd, "contact_rgb.npy")
        # contact.json (2026-11-19): the layer is encoded over the frame's own
        # peak, so nothing clips; `peak` is that peak in units of the frame's
        # 99.9th percentile. Without it, an older layer clipped at 1.
        self.contact_peak = 1.0
        try:
            self.contact_peak = float(json.load(open(os.path.join(self.wd, "contact.json")))["peak"])
        except Exception:
            pass
        if os.path.exists(p):
            c = np.load(p).astype(np.float32)
            self.full["contact"] = c
            _hp, _wp = self.prev["bg"].shape[:2]
            self.prev["contact"] = c[::self.prev_decim, ::self.prev_decim][:_hp, :_wp]
            return True
        return False

    @property
    def has_contact(self):
        return "contact" in self.full

    def geometry(self, decim=1):
        # ON THE PREVIEW GRID (decim > 1) a pixel is the area mean of a
        # decim x decim block (_decim), so its centre is at full-res
        # (decim*Y + (decim-1)/2): the centre moves by (decim-1)/2 before the
        # division. Measured from the block corner, the preview's disc edge,
        # limb profile and sky lift sat 1.5 full-res px off the picture
        # content (audit 2026-10-10). Full resolution (decim 1) is unchanged.
        o = (decim - 1) / 2.0
        return (self.cy - o) / decim, (self.cx - o) / decim, self.R / decim

    def mask_radius(self, decim=1):
        return self.Rmask / decim

    def mask_radius_map(self, shape, decim=1):
        """Per-azimuth mask radius on the given grid; scalar if no profile."""
        if not self.limb_prof:
            return self.Rmask / decim
        from .detail import limb_radius_map
        cy, cx, _ = self.geometry(decim)
        return limb_radius_map(np.asarray(self.limb_prof, np.float32) / decim,
                               shape, cy, cx, self.limb_margin / decim)


_geom_for_fill = {}


def _variant(src, key, kind, preview):
    k = key + "_" + kind
    if k in src:
        return src[k]
    sigma = 16.0 if kind == "lo" else 0.6 * 4   # full-res equivalents
    g = _geom_for_fill.get("g")
    if g is not None:
        out = _pgauss(_fill_disc(src[key], *g), sigma)
    else:
        out = _pgauss(src[key], sigma)
    # CACHED on the full-res dict (audit 2026-10-10): the export rebuilt the six
    # variants from scratch every time, ~21 s of parameter-independent blurs.
    # 174 MB each; only the ones a render actually asks for are kept.
    if not preview and isinstance(src, dict):
        src[k] = out
    return out


# THE MGN VIEW shows the MGN layer itself, stretched for inspection (2026-10-07):
# it used to show the composite's MGN term -- the layer times MGN contrast
# (0.15 by default) with the NAFE mix blended in -- which left about one display
# level of MGN in the outer corona and read as a posterised, blotchy layer.
VIEW_MGN_STRETCH = 1.0         # build 29 audit: 2.0 clipped 27-35 % of the layer to pure black/white, the view looked far harsher than what the composite gets


def _detail_layers(src, P, preview=True, views=False):
    """Runtime-transformed detail layers (shared by composite render and layer views)."""
    # Detail balance: blend the all-scale layer with the fine-only one. Because
    # an MGN layer is a weighted mean of its per-scale terms, this IS a ladder
    # change, not an approximation of one -- measured fine/coarse ratio 1.09 at
    # 0, 3.18 at 1, against 3.32 for the published recipe's true gains.
    _ds = float(P.get("detailScale", 0.0)) if "mgn_fine" in src else 0.0

    def _mgsrc(suffix=None):
        a = src["mgn"] if suffix is None else _variant(src, "mgn", suffix, preview)
        if _ds <= 0:
            return a
        b = src["mgn_fine"] if suffix is None else _variant(src, "mgn_fine", suffix, preview)
        return (1.0 - _ds) * a + _ds * b

    mgr = _mgsrc()
    if P["clarity"] > 0:
        mgr = mgr + P["clarity"] * (mgr - _mgsrc("lo"))
    if P["smoothing"] > 0:
        mgr = (1 - P["smoothing"]) * mgr + P["smoothing"] * _mgsrc("sm")
    mg = np.clip(0.5 + (mgr - 0.5) * P["mgnContrast"], 0, 1)
    fnr = src["fnrgf"]
    if P["clarity"] > 0:
        fnr = fnr + P["clarity"] * (fnr - _variant(src, "fnrgf", "lo", preview))
    if P["smoothing"] > 0:
        fnr = (1 - P["smoothing"]) * fnr + P["smoothing"] * _variant(src, "fnrgf", "sm", preview)
    D = (fnr - 0.5) * 8.0                     # back to sigma units
    s_hi = 2.5 / max(P["fnCompress"], 1e-4)   # 0 = FNRGF off (flat 0.5)
    fn = (np.where(D >= 0, np.tanh(D / s_hi), np.tanh(D / (1.5 * s_hi))) + 1) / 2
    fn0 = fn
    # NAFE-VN rides with the other two rather than replacing them: it sees the
    # faint outer structure they flatten away, and because it needs no disc
    # geometry it stays clean at the limb where they are most fragile.
    #
    # The stored layer is E, the equalized field -- not the paper's eq. 2
    # output B = (1-w) T_gamma(A) + w E. That combination happens HERE and one
    # level up: the composite's envelope plays the role of T_gamma, and
    # nafeMix is w. Their w runs 0.05..0.3, so the useful part of this slider
    # is the bottom third; past that the rank field starts to overwhelm the
    # envelope's own falloff.
    nf_ = src.get("nafe")
    if NAFE_ENABLED and nf_ is not None and P.get("nafeMix", 0.0) > 0:
        a = float(np.clip(P["nafeMix"], 0.0, 1.0))
        nfd = nf_
        if P["clarity"] > 0:
            nfd = nfd + P["clarity"] * (nfd - _variant(src, "nafe", "lo", preview))
        if P["smoothing"] > 0:
            nfd = (1 - P["smoothing"]) * nfd + P["smoothing"] * _variant(src, "nafe", "sm", preview)
        nfd = np.clip(0.5 + (nfd - float(np.median(nfd))) * 1.0, 0, 1)
        mg = np.clip((1 - a) * mg + a * nfd, 0, 1)
        fn = np.clip((1 - a) * fn + a * nfd, 0, 1)
    inner_eff = (1 - P["innerDenoise"]) * src["inner0"] + P["innerDenoise"] * src["inner"]
    if views:
        return mg, fn, inner_eff, mgr, fn0
    return mg, fn, inner_eff


# FINAL SHARPENING (Oct 2026). An image-editor finish, read out of a
# published action file and reproduced here, plus a noise
# gate the editor cannot have.
#
# The action: five copies of the finished image, High Pass at 1.5 / 3 / 6 /
# 12 / 24 px, all in Soft Light; the five stacked into a smart object and
# combined three ways -- the MEDIAN across the scales ("Mittel Toene", 80 %),
# the MINIMUM ("Tiefen", 60 %: only the darkening excursions) and the MAXIMUM
# ("Lichter", 40 %: only the brightening ones) -- grouped and pasted back.
# Soft light of a 0.5-grey high pass is unsharp masking that eases off in the
# shadows and highlights; the min/max split lets the dark and the bright side
# of every edge be weighted separately.
#
# What is different here, and why:
#   * The radii follow the solar radius (1.5 px at R = 620, the
#     reference bracket), so the same angular scales are sharpened on any
#     camera. The published ladder is fixed in pixels; this one is not.
#   * A noise gate. Measured on the reference set at full resolution the
#     action raises the 1 px band by x1.7, the 2 px band by x1.5 and the
#     8-16 px structure by x1.1-1.2: most of what it adds is grain. The
#     gate takes each scale's high pass through erf(|d| / (k sigma_s)) --
#     the WOW attenuation (Auchere et al. 2023) -- where sigma_s is the
#     expected noise amplitude of that high pass. sigma_s comes from the
#     picture itself: the robust spread of the finest band in 32 px tiles
#     (the finest band of a finished render is noise -- the set resolves to
#     1.4 px), carried to the other scales by each filter's measured white-
#     noise response. No model, no camera table; k is the "Noise gate"
#     slider, 0 switches it off and gives exactly the editor's result.
#   * Applied to the FINISHED display image, after tone and colour, before
#     the ring overlay -- where the action runs in the editor.
#   * Row bands with a margin of three times the widest radius, so a 44 Mpx
#     export does not hold five full-size high-pass planes at once.


# ---- block 3a: tone curve, contained whites, zoned partial-conv gains -------
def tone_lut_pts(pts, n=1024):
    """Monotone cubic (Fritsch-Carlson) through the user's points [[in, out],
    ...] on 0..1, as a LUT. Points are sorted by `in`; duplicate or reversed
    `out` values are clamped so the curve never turns back on itself."""
    P = sorted((float(x), float(y)) for x, y in pts)
    if not P or P[0][0] > 1e-6:
        P.insert(0, (0.0, 0.0))
    if P[-1][0] < 1 - 1e-6:
        P.append((1.0, 1.0))
    xs = np.array([p[0] for p in P]); ys = np.array([p[1] for p in P])
    keep = np.concatenate([[True], np.diff(xs) > 1e-4]); xs, ys = xs[keep], ys[keep]
    ys = np.maximum.accumulate(np.clip(ys, 0, 1))
    k = xs.size
    t = np.linspace(0, 1, n)
    if k < 2:
        return t.astype(np.float32)
    h = np.diff(xs); d = np.diff(ys) / h
    m = np.zeros(k); m[0] = d[0]; m[-1] = d[-1]
    for i in range(1, k - 1):
        m[i] = 0.0 if d[i - 1] * d[i] <= 0 else 2.0 / (1.0 / d[i - 1] + 1.0 / d[i])
    out = np.empty(n)
    for i in range(k - 1):
        sel = (t >= xs[i]) & (t <= xs[i + 1]); u = (t[sel] - xs[i]) / h[i]
        h00 = 2 * u ** 3 - 3 * u ** 2 + 1; h10 = u ** 3 - 2 * u ** 2 + u
        h01 = -2 * u ** 3 + 3 * u ** 2; h11 = u ** 3 - u ** 2
        out[sel] = h00 * ys[i] + h10 * h[i] * m[i] + h01 * ys[i + 1] + h11 * h[i] * m[i + 1]
    return np.clip(out, 0, 1).astype(np.float32)


def curve_is_identity(pts):
    try:
        return all(abs(float(x) - float(y)) < 1e-6 for x, y in pts)
    except Exception:
        return True


def _lut_apply(rgb, pts, rows=128, out=None, lut=None):
    """The curve through a LUT, in row blocks (audit 2026-10-10, C11): the
    one-shot version held idx, lo, fr, hi and two float64 gathers of the
    whole 44 Mpx x 3 picture at once, 4-5 GB on an export. Same arithmetic
    per element. `out` may be the input itself (in place)."""
    lut = tone_lut_pts(pts) if lut is None else lut
    n1 = lut.size - 1
    res = np.empty(rgb.shape, np.float32) if out is None else out
    for r0 in range(0, rgb.shape[0], rows):
        blk = rgb[r0:r0 + rows]
        idx = np.clip(blk * n1, 0, n1)
        lo = np.floor(idx).astype(np.int32); fr = (idx - lo).astype(np.float32)
        hi_i = np.minimum(lo + 1, n1)
        res[r0:r0 + rows] = (lut[lo] * (1 - fr) + lut[hi_i] * fr).astype(np.float32)
    return res


def apply_tone(rgb, pts, ceiling, moon_pts=None, eg=None, pin=None):
    """The tone curve (user points) on every channel, then 'contain whites':
    the picture is scaled down so the 99.99th percentile of its luminance
    sits at `ceiling` (1.0 = off). Never scales up.

    THE MOON HAS ITS OWN CURVE (0.24): the disc sits low on the
    display scale (Moon disc level ~0.1), exactly where a mid-tone lift bites
    hardest, so the main curve moved the Moon a lot and the corona hardly at
    all. With `eg` (1 outside the Moon, 0 on the disc, the disc's soft edge in
    between) the main curve acts outside the Moon and `moon_pts` on it."""
    g_on = bool(pts) and not curve_is_identity(pts)
    m_on = eg is not None and bool(moon_pts) and not curve_is_identity(moon_pts)
    if eg is None:
        if g_on:
            rgb = _lut_apply(rgb, pts)
    elif g_on or m_on:
        # blended in row blocks: no full-size G and M copies (audit C11)
        lg = tone_lut_pts(pts) if g_on else None
        lm = tone_lut_pts(moon_pts) if m_on else None
        egf = np.asarray(eg, np.float32)
        out = np.empty(rgb.shape, np.float32)
        rows = 128
        for r0 in range(0, rgb.shape[0], rows):
            blk = rgb[r0:r0 + rows]
            G = _lut_apply(blk, pts, lut=lg) if g_on else blk
            M = _lut_apply(blk, moon_pts, lut=lm) if m_on else blk
            e = egf[r0:r0 + rows][:, :, None]
            out[r0:r0 + rows] = (G * e + M * (1 - e)).astype(np.float32)
        rgb = out
        del out, egf
    if ceiling < 0.999:
        # PINNED (0.25.1, the 1:1 crop): a crop of the picture must use
        # the WHOLE picture's statistic, or its whites land elsewhere than the
        # export's. `pin` carries the number from a full-frame render.
        if pin is not None and "tone_p" in pin:
            p = float(pin["tone_p"])
        else:
            _s4 = rgb[::4, ::4]
            Y = 0.2126 * _s4[:, :, 0] + 0.7152 * _s4[:, :, 1] + 0.0722 * _s4[:, :, 2]
            p = float(np.percentile(Y, 99.99))
            if pin is not None:
                pin["tone_p"] = p
        if p > ceiling:
            rgb = (rgb * np.float32(ceiling / p)).astype(np.float32)
    return rgb


# THE LOOK CONTROLS (0.24). Four controls that act on the finished picture
# and set what a viewer reads as the "look" of a published eclipse, measured off
# published renders (looks/refs.json):
#   coronaLevel  the median display brightness of the inner corona, 1.05-1.15 R.
#                The published renders sit at 0.53-0.69, i.e. the corona is NOT
#                white there; ours was 0.9+. 0 = off (picture left as it is).
#   skyLevel     a screen lift of everything outside the Moon towards the sky
#                colour: the sky becomes ~skyLevel, the white corona is untouched.
#   skyColour    the lift's hue on one axis: 0 neutral grey, 1 a light sky blue
#                (R/G 0.766, B/G 1.323), 2 a deeper blue.
#   moonColour   the Moon disc's hue on the same axis (0 = neutral grey).
# All four off by default, so every render before them is unchanged.
LOOK_BLUE = np.array([0.766, 1.0, 1.323])


def look_chroma(t, base=None):
    b = LOOK_BLUE if base is None else np.asarray(base, np.float64)
    c = b ** float(t)
    return (c / (0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])).astype(np.float32)


def mono_tint(P, Y):
    """Mode 2: unit-luminance chroma per pixel, the Sky colour in the dark
    (sky, faint corona) grading into the Corona colour in the bright corona.
    Y is the stage luminance before the highlight knee, clamped to 0-1."""
    def _n(keys, dflt):
        h = np.clip(np.array([float(P.get(k, d)) for k, d in zip(keys, dflt)], np.float64), 0.02, 1.0)
        return np.log(h / (0.2126 * h[0] + 0.7152 * h[1] + 0.0722 * h[2])).astype(np.float32)
    ls = _n(("skyHueR", "skyHueG", "skyHueB"), (0.579, 0.756, 1.0))
    lc = _n(("coronaHueR", "coronaHueG", "coronaHueB"), (1.0, 1.0, 1.0))
    y0, y1 = TINT_GRADE
    g = np.clip((np.asarray(Y, np.float32) - y0) / (y1 - y0), 0.0, 1.0)
    g = g * g * (3.0 - 2.0 * g)
    t = np.exp((1.0 - g)[:, :, None] * ls[None, None, :] + g[:, :, None] * lc[None, None, :])
    tl = 0.2126 * t[:, :, 0] + 0.7152 * t[:, :, 1] + 0.0722 * t[:, :, 2]
    return (t / np.maximum(tl, 1e-6)[:, :, None]).astype(np.float32)


def sky_base(P):
    """The sky lift's direction from the picked colour (display RGB), green as
    the reference channel; the default pick is LOOK_BLUE / 1.323, the old axis."""
    h = np.array([float(P.get("skyHueR", 0.579)), float(P.get("skyHueG", 0.756)),
                  float(P.get("skyHueB", 1.0))], np.float64)
    h = np.clip(h, 0.02, 1.0)
    return h / h[1]


def moon_base(P):
    """The Moon tint's direction from the picked colour (display RGB), with
    green as the reference channel as LOOK_BLUE has it -- so the default pick
    (LOOK_BLUE / 1.323) gives exactly the old blue axis."""
    h = np.array([float(P.get("moonHueR", 0.579)), float(P.get("moonHueG", 0.756)),
                  float(P.get("moonHueB", 1.0))], np.float64)
    h = np.clip(h, 0.02, 1.0)
    return h / h[1]


def corona_white(layers, P, lo=1.05, hi=1.6):
    """Temperature and Tint that render the 1.05-1.6 R ring neutral -- the
    page's solveWhite over that ring, same chain (ratio, sky cast, corona gain)."""
    src = layers.prev if layers.prev is not None else layers.full
    decim = layers.prev_decim if layers.prev is not None else 1
    cy, cx, R = layers.geometry(decim)
    H, W = src["bg"].shape
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    rr = np.sqrt(yy * yy + xx * xx)
    Rm = max(layers.mask_radius(decim), lo * R)
    m = (rr >= Rm) & (rr < hi * R)
    a = np.clip(np.asarray(src["ratio"], np.float32)[m], 0.2, 3.0)
    if P.get("bgNeutral", 0) > 0:
        a = a / (1.0 + np.asarray(src["cconf"], np.float32)[m][:, None]
                 * (layers.bg_chroma[None, :] ** P["bgNeutral"] - 1.0))
    if P.get("coronaNeutral", 0) > 0:
        a = a * layers.corona_gain[None, :] ** P["coronaNeutral"]
    m0, m1, m2 = (float(np.median(a[:, k])) for k in range(3))
    temp = float(np.sqrt(m2 / max(m0, 1e-6)))
    return temp, float(m0 * temp / max(m1, 1e-6))


def look(rgb, P, r, R, eg, pin=None):
    """`pin`: a dict of the picture-wide numbers (ring median, contain-whites
    percentile, Moon disc median). Filled by a full-frame render, read by a
    crop render, so the crop matches the export (the 1:1 crop, 0.25.1)."""
    cl = float(P.get("coronaLevel", 0) or 0)
    sl = float(P.get("skyLevel", 0) or 0)
    mc = float(P.get("moonColour", 0) or 0)
    if cl <= 0 and sl <= 0 and mc == 0:
        return rgb
    rgb = np.asarray(rgb, np.float32)
    if cl > 0:
        m = (r >= 1.05 * R) & (r < 1.15 * R) & (eg > 0.999)
        med = None
        if pin is not None and "look_med" in pin:
            med = float(pin["look_med"])
        elif m.sum() > 50:
            v = rgb[m]
            med = float(np.median(0.2126 * v[:, 0] + 0.7152 * v[:, 1] + 0.0722 * v[:, 2]))
            if pin is not None:
                pin["look_med"] = med
        if med is not None:
            if med > 1e-4:
                k = np.float32(cl / med)
                # outside the Moon only: the disc keeps the level Moon disc level gives it
                rgb = rgb * (1 + (k - 1) * eg)[:, :, None]
                _hc = float(P.get("hlCompress", 0.0) or 0.0)
                if k > 1 or _hc > 0:     # hue-preserving shoulder, as the main knee
                    # HIGHLIGHT COMPRESSION ACTS HERE (2026-10-08). The main
                    # knee sits before this level step, on a picture that is
                    # still too dark to reach it; the step then lifted
                    # everything back, so the slider did nothing in any look
                    # that sets an inner corona level (all of them). The knee
                    # is now this shoulder's: 0.9 at 0 (unchanged), 0.55 at 1.
                    kn = np.float32(0.9 - 0.35 * _hc)
                    mx = rgb.max(axis=2)
                    ms = np.where(mx <= kn, mx, kn + (1 - kn) * np.tanh((mx - kn) / (1 - kn)))
                    rgb *= np.where(mx > 1e-6, ms / np.maximum(mx, 1e-6), 1.0)[:, :, None]
        # CONTAIN WHITES after the level step too, for the same reason:
        # applied before it, the step scaled it straight back out.
        cw = float(P.get("containWhites", 1.0) or 1.0)
        if cw < 0.999:
            if pin is not None and "look_pc" in pin:
                pc = float(pin["look_pc"])
            else:
                Yc = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]
                pc = float(np.percentile(Yc[::4, ::4], 99.99))
                del Yc
                if pin is not None:
                    pin["look_pc"] = pc
            if pc > cw:
                rgb = (rgb * np.float32(cw / pc)).astype(np.float32)
    if sl > 0:
        lift = np.clip(sl * look_chroma(P.get("skyColour", 0) or 0, sky_base(P))[None, None, :]
                       * eg[:, :, None], 0, 0.95)
        rgb = 1 - (1 - np.clip(rgb, 0, 1)) * (1 - lift)
    if mc != 0:
        # the tint is the DISC's own level times the hue shift, so the bright limb
        # inside the edge ramp is not multiplied into a coloured ring
        dm = eg <= 0
        yd = None
        if pin is not None and "look_yd" in pin:
            yd = float(pin["look_yd"])
        elif dm.sum() > 20:
            v = rgb[dm]
            yd = float(np.median(0.2126 * v[:, 0] + 0.7152 * v[:, 1] + 0.0722 * v[:, 2]))
            if pin is not None:
                pin["look_yd"] = yd
        if yd is not None:
            # per pixel (the maria keep their tint in proportion), capped at
            # twice the disc's level so the bright limb in the edge ramp is not
            # multiplied into a coloured ring
            ypx = np.minimum(0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2], 2.0 * yd)
            rgb = rgb + ((1 - eg) * ypx)[:, :, None] * (look_chroma(mc, moon_base(P))[None, None, :] - 1)
    return np.clip(rgb, 0, 1).astype(np.float32)


# Zoned partial-conv gains: a radial emphasis per mask scale, fine scales inside the
# zone radius, coarse ones outside, with a 0.4 R feather. zone 0 = as before.
PCONV_ZONE_SIGN = (1.0, 1.0, 0.0, -1.0, -1.0)      # 2, 4, 8, 16, 32 px
PCONV_ZONE_FEATHER_R = 0.4


def pconv_zone_t(r, R, zone_r):
    t = np.clip((r - zone_r * R) / (PCONV_ZONE_FEATHER_R * R) + 0.5, 0, 1)
    return (t * t * (3 - 2 * t)).astype(np.float32)        # 0 inside, 1 outside


INNER_DETAIL_GAIN = 6.0      # innerDetail 1 = exp(6 x layer); 6-9 looked right (2026-10-10)
INNER_DETAIL_SPAN = 0.05     # the page receives the layer over +-this, 16-bit
BAND_DETAIL_SPAN = 0.2      # filament detail layer, same packing
THREAD_DETAIL_GAIN = 2.2     # threadDetail 1 = exp(2.2 x layer): the strength of the 2026-11-25 picture test
THREAD_DETAIL_SPAN = 0.1    # thread detail layer, same packing


FINAL_RADII = (1.5, 3.0, 6.0, 12.0, 24.0)     # px at R = 620
FINAL_REF_R = 620.0
# the gate per scale, relative to the slider: the finest scale is nearly all
# noise and gets the full k, the coarse ones carry structure and little noise
# (WOW uses n_s = 5, 3, 1 on its first three scales and nothing beyond)
FINAL_GATE = (1.0, 0.6, 0.35, 0.2, 0.1)


def _soft_light(a, b):
    """Soft light (the image-editor blend mode), a = base, b = blend, both in 0..1"""
    d = np.where(a <= 0.25, ((16 * a - 12) * a + 4) * a, np.sqrt(np.clip(a, 0, None)))
    return np.where(b <= 0.5, a - (1 - 2 * b) * a * (1 - a), a + (2 * b - 1) * (d - a))


def _noise_response(radii):
    """rms of each BAND (finest: n - G_r0 n; then G_r(i-1) n - G_ri n) for unit
    white noise n -- the factor that carries a sigma measured on the finest
    band to the other bands"""
    rng = np.random.default_rng(7)
    n = rng.standard_normal((256, 256)).astype(np.float32)
    g = [_pgauss(n, s) for s in radii]
    out = [float((n - g[0]).std())]
    for i in range(1, len(radii)):
        out.append(float((g[i - 1] - g[i]).std()))
    return np.array(out)


# INNER SOFTENING (2026-10-28). One radial weight for everything that adds
# fine detail: the partial-convolution layer, the inner and filament detail
# layers, Structure and the final sharpening. At the limb it is 1 - limbSoft,
# it rises smoothly (smoothstep) to 1 at limbSoftR solar radii and stays 1
# beyond, so the streamers further out keep all their detail. The bright inner
# corona keeps its smooth glow instead of picking up texture where the stack is
# brightest. 0 = off: the weight is exactly 1 everywhere and nothing changes.
def limb_soft_weight(r_over_R, s, rr):
    s = float(np.clip(s, 0.0, 1.0)); rr = max(float(rr), 1.05)
    t = np.clip((np.asarray(r_over_R, np.float32) - np.float32(1.0)) / np.float32(rr - 1.0), 0, 1)
    return (np.float32(1.0) - np.float32(s) * (np.float32(1.0) - t * t * (3 - 2 * t))).astype(np.float32)


def final_sharpen(rgb, R, mid=0.0, dark=0.0, light=0.0, k=2.0, tile=32, band_rows=768,
                  soft=None):
    """rgb: finished display image, float32 in 0..1, (H, W, 3). R: solar radius
    on THIS grid (already divided by the preview decimation).

    The five high passes of the action are rebuilt from BANDS: b0 = I - G_1.5 I,
    b_i = G_r(i-1) I - G_ri I, and HP_i = b0 + ... + b_i. With the gate off the
    sums are exactly the high passes. With it on, each band is attenuated
    against its own noise level, so the pixel noise that every high pass
    carries (the 24 px one as much as the 1.5 px one) is taken out at the
    source instead of being let through wherever a coarse plane is strong."""
    if max(mid, dark, light) <= 1e-6:
        return rgb
    H, W = rgb.shape[:2]
    radii = [max(0.6, s * (float(R) / FINAL_REF_R)) for s in FINAL_RADII]
    resp = _noise_response(radii); resp = resp / max(resp[0], 1e-9)
    Y = (0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]).astype(np.float32)
    # the noise amplitude of the finest band, per tile, smoothed, back on the grid
    sig = None
    if k > 0:
        b1 = Y - _pgauss(Y, radii[0])
        ty, tx = max(H // tile, 1), max(W // tile, 1)
        bt = b1[:ty * tile, :tx * tile].reshape(ty, tile, tx, tile)
        s = 1.4826 * np.median(np.abs(bt), axis=(1, 3)).astype(np.float32)
        del b1, bt
        s = _pgauss(s, 1.0)
        sig = ndimage.zoom(s, (H / s.shape[0], W / s.shape[1]), order=1).astype(np.float32)
        sig = sig[:H, :W]
        if sig.shape != (H, W):
            sig = np.pad(sig, ((0, H - sig.shape[0]), (0, W - sig.shape[1])), mode="edge")
    margin = int(np.ceil(3 * radii[-1])) + 2
    out = np.empty_like(rgb)
    for y0 in range(0, H, band_rows):
        y1 = min(H, y0 + band_rows)
        a0, a1 = max(0, y0 - margin), min(H, y1 + margin)
        blk = rgb[a0:a1]; Yb = Y[a0:a1]
        gates = None
        if sig is not None:
            gates = []
            prev = Yb
            for i, s in enumerate(radii):
                cur = _pgauss(Yb, s)
                gates.append(erf(np.abs(prev - cur) / np.maximum(k * FINAL_GATE[i] * resp[i] * sig[a0:a1], 1e-6)).astype(np.float32))
                prev = cur
            del prev, cur
        hp = np.empty((len(radii),) + blk.shape, np.float32)
        for c in range(3):
            prev = blk[:, :, c]; acc = np.zeros(prev.shape, np.float32)
            for i, s in enumerate(radii):
                cur = _pgauss(blk[:, :, c], s)
                band = prev - cur
                if gates is not None:
                    band = band * gates[i]
                acc = acc + band
                hp[i, :, :, c] = acc + 0.5
                prev = cur
        med = np.median(hp, axis=0); mn = hp.min(axis=0); mx = hp.max(axis=0)
        del hp, gates
        o = blk.astype(np.float32)
        if mid > 0:
            o = o + mid * (_soft_light(o, np.clip(med, 0, 1)) - o)
        if dark > 0:
            o = o + dark * (_soft_light(o, np.clip(mn, 0, 1)) - o)
        if light > 0:
            o = o + light * (_soft_light(o, np.clip(mx, 0, 1)) - o)
        o = o[y0 - a0:y1 - a0]
        if soft is not None:
            # inner softening: the sharpened rows blended back towards the input
            _scy, _scx, _ss, _srr = soft
            _yy = (np.arange(y0, y1, dtype=np.float32) - np.float32(_scy))[:, None]
            _xx = (np.arange(W, dtype=np.float32) - np.float32(_scx))[None, :]
            _w = limb_soft_weight(np.sqrt(_yy * _yy + _xx * _xx) / np.float32(R), _ss, _srr)
            _b = blk[y0 - a0:y1 - a0]
            o = _b + _w[:, :, None] * (o - _b)
            del _yy, _xx, _w, _b
        out[y0:y1] = np.clip(o, 0, 1)
        del med, mn, mx, o
    return out


# STRUCTURE (2026-10-08, from testing: "Clarity does nothing, a Structure slider
# would be cool"). Local contrast on the FINISHED picture's brightness, between
# 0.01 R and 0.08 R (6-50 px on the reference set) -- the width of the streamers
# and the gaps between them. Clarity works on the MGN/FNRGF layers only, which
# the looks mix in at 0.1-0.2, so it barely shows; this acts on everything.
#  * band = NC(ln Y, 0.01 R) - NC(ln Y, 0.08 R), normalized convolution with
#    the Moon left out, so the disc's black does not leak into the averages;
#  * the band's mean per 1 px ring is taken out, so the corona's steep radial
#    falloff is not turned into a bright or dark ring at the limb;
#  * weight: midtones (4Y(1-Y)), 0 on the Moon, ramping in over 1.01-1.04 R;
#  * applied as a brightness ratio, so the colour is kept.
# 0 = off and the picture is untouched. Page (structureBoost) and export share it.
STRUCT_R = (0.01, 0.08)
STRUCT_K = 1.5
STRUCT_LIMB = (1.01, 1.04)


def structure_boost(rgb, cy, cx, R, s, pin=None, soft=None):
    if s <= 1e-6:
        return rgb
    H, W = rgb.shape[:2]
    yy = np.arange(H, dtype=np.float32)[:, None] - np.float32(cy)
    xx = np.arange(W, dtype=np.float32)[None, :] - np.float32(cx)
    rp = np.sqrt(yy * yy + xx * xx)
    del yy, xx
    Y = (0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]).astype(np.float32)
    l = np.log(np.maximum(Y, 1e-4)).astype(np.float32)
    m = (rp > STRUCT_LIMB[0] * R).astype(np.float32)
    lm = l * m
    del l
    s1, s2 = max(STRUCT_R[0] * R, 0.5), max(STRUCT_R[1] * R, 1.0)
    band = (_pgauss(lm, s1) / np.maximum(_pgauss(m, s1), 1e-4)).astype(np.float32)
    # the wide blur on a block-averaged copy (sigma 49 px at full size), then
    # back up: the same field to ~1e-3, a fraction of the time and memory
    q = int(s2 // 6) if s2 > 12 else 1
    if q > 1:
        H2, W2 = -(-H // q), -(-W // q)
        def _dn(a):
            p = np.pad(a, ((0, H2 * q - H), (0, W2 * q - W)), mode="edge")
            return p.reshape(H2, q, W2, q).mean((1, 3)).astype(np.float32)
        lo = _pgauss(_dn(lm), s2 / q) / np.maximum(_pgauss(_dn(m), s2 / q), 1e-4)
        yi = (np.arange(H, dtype=np.float32) + 0.5) / q - 0.5
        xi = (np.arange(W, dtype=np.float32) + 0.5) / q - 0.5
        for y0 in range(0, H, 1024):
            y1 = min(H, y0 + 1024)
            YY, XX = np.meshgrid(yi[y0:y1], xi, indexing="ij")
            band[y0:y1] -= ndimage.map_coordinates(lo, [YY, XX], order=1, mode="nearest")
        del lo, YY, XX
    else:
        band -= (_pgauss(lm, s2) / np.maximum(_pgauss(m, s2), 1e-4))
    del lm
    rb = rp.astype(np.int32)
    sel = m > 0
    if pin is not None and "struct_prof" in pin:
        # the whole picture's ring means, in units of R (a crop has partial rings)
        _pp = np.asarray(pin["struct_prof"], np.float32); _pR = float(pin["struct_prof_R"])
        _ix = np.clip(np.round(rb.astype(np.float32) / np.float32(R) * _pR).astype(np.int32), 0, _pp.size - 1)
        band -= _pp[_ix]
        del _ix
    else:
        # rings cut by the frame edge (2026-11-12, a ring all round at the
        # Sun's distance to the nearest edge on a tightly framed test set):
        # the band is biased within its wide blur of the edge, so those pixels
        # stay out of the ring means, and each sector that has left the frame
        # is carried on at its last offset from the mean
        _e = int(np.ceil(2.0 * s2))
        if H > 4 * _e and W > 4 * _e:
            sel = sel.copy()
            sel[:_e] = False
            sel[-_e:] = False
            sel[:, :_e] = False
            sel[:, -_e:] = False
        n_ = np.bincount(rb[sel], minlength=int(rb.max()) + 1)
        s_ = np.bincount(rb[sel], weights=band[sel].astype(np.float64), minlength=int(rb.max()) + 1)
        from .detail import sector_balanced_profile
        s_ = sector_balanced_profile(rb, sel, band, cy, cx, s_, n_, 0.0, R)
        prof = np.where(n_ > 0, s_ / np.maximum(n_, 1), 0.0).astype(np.float32)
        band -= prof[rb]
        if pin is not None:
            pin["struct_prof"], pin["struct_prof_R"] = prof, float(R)
    del rb, sel
    w = np.clip(4.0 * Y * (1.0 - Y), 0.0, 1.0) * np.clip(
        (rp / R - STRUCT_LIMB[0]) / (STRUCT_LIMB[1] - STRUCT_LIMB[0]), 0.0, 1.0)
    if soft is not None:                       # inner softening (limb_soft_weight)
        w = w * limb_soft_weight(rp / np.float32(R), soft[0], soft[1])
    g = np.exp(np.float32(s * STRUCT_K) * band * w).astype(np.float32)
    return np.clip(rgb * g[:, :, None], 0, 1).astype(np.float32)


def colour_mode(P, params=None):
    """Apply the Colour mode to a parameter set (in place, returned). Monochrome
    zeroes every colour control; mono + tints zeroes the corona's own colour and
    keeps the sky, Moon and prominence tints. Mode 0 changes nothing."""
    P.update(params or {})
    m = int(P.get("colourMode", 0) or 0)
    if m == 1:
        P.update(satur=0.0, skyColour=0.0, moonColour=0.0, promSat=0.0)
    elif m == 2:
        P["satur"] = 0.0
    return P


def render(layers: Layers, params, preview=False, view="composite", keep=None, pin=None):
    """keep: an optional dict; with a prominence layer and view "composite" the
    export path puts the picture WITHOUT that layer (stars and ring applied)
    into keep["corona"], so the corona file beside the prominence layer costs
    no second render (audit 2026-10-10: it rendered the whole picture twice)."""
    from .oldnames import migrate_keys
    params = migrate_keys(params or {})
    _corona = None
    P = colour_mode(dict(defaults_for(getattr(layers, "mode", None))), params)
    if getattr(layers, "has_promlayer", False):
        # THE 0.24 PROMINENCE LAYER: the corona no longer holds the prominences,
        # so the gate's three terms would only act on the corona where they were
        P["promGain"] = 0.0; P["promDetail"] = 0.0; P["promChroma"] = 0.0
    src = layers.prev if preview else layers.full
    decim = layers.prev_decim if preview else 1
    cy, cx, R = layers.geometry(decim)
    H, W = src["bg"].shape
    if view in ("mgn", "fnrgf"):
        _, _, _, mgr, fn0 = _detail_layers(src, P, preview=preview, views=True)
        v = np.clip(0.5 + (mgr - 0.5) * VIEW_MGN_STRETCH, 0, 1) if view == "mgn" else fn0
        return np.repeat(np.asarray(v, np.float32)[:, :, None], 3, axis=2)
    mg, fn, inner_eff = _detail_layers(src, P, preview=preview)
    if view == "inner":
        return np.repeat(inner_eff[:, :, None], 3, axis=2)
    if view == "prom":
        return np.repeat(src["prom"][:, :, None], 3, axis=2)
    if view == "tangential":
        return np.repeat(src["pel"][:, :, None], 3, axis=2)
    if view == "nafe":
        return np.repeat(np.clip(src.get("nafe", np.full_like(mg, 0.5)), 0, 1)[:, :, None], 3, axis=2)
    if view == "noise":
        f = src.get("noise")
        if f is None:
            return np.full((H, W, 3), 0.5, np.float32)
        return np.repeat(np.clip(f, 0, 1)[:, :, None], 3, axis=2)
    if view == "flat":
        f = src.get("flat")
        if f is None:
            return np.full((H, W, 3), 0.5, np.float32)
        return np.repeat(np.clip(f, 0, 1)[:, :, None], 3, axis=2)

    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx)
    Re = layers.mask_radius_map((H, W), decim) + P["discTrim"] / decim
    # the edge ramp ends 2 px outside the mask radius; its width is a slider
    _dsw = max(float(P.get("discSoft", 12.0)) * disc_soft_scale(layers.geometry(decim)[2] * decim), 1.0) / decim
    edge = np.clip((r - (Re + 2.0 / decim - _dsw)) / _dsw, 0, 1)
    def _ss(x):
        x = np.clip(x, 0, 1)
        return x * x * (3 - 2 * x)
    wf = _ss((r - 1.02 * R) / (0.55 * R))
    wI = edge * _ss((1.45 * R - r) / (0.40 * R))
    # INNER SOFTENING -- limb_soft_weight; None when off, so nothing below changes
    _lsS = float(np.clip(float(P.get("limbSoft", 0.0) or 0.0), 0.0, 1.0))
    _lsR = float(P.get("limbSoftR", 1.4) or 1.4)
    _lsW = limb_soft_weight(r / np.float32(R), _lsS, _lsR) if _lsS > 1e-6 else None
    # Glare dim gets its OWN profile. It used to share wI, whose smoothstep
    # window closes at 1.45 R -- and at full strength that is a 3.3x brightness
    # ramp ending at a definite radius, which prints as a ring. Instrumental
    # glare does not end at a radius; it is a broad wing off the limb. An
    # exponential decay from the mask edge has no boundary to see: it is
    # monotone, never reaches zero, and its log-slope changes smoothly
    # everywhere. Scale length 0.6 R puts it at 0.47 where the old window shut
    # off and 0.11 by 3 R.
    wG = edge * np.exp(-np.maximum(r - Re, 0.0) / (0.60 * R))

    # THE ENVELOPE CURVE: cube root, or the published log stretch. `bg` holds
    # xn**(1/3), so xn comes back by cubing it -- exactly here, and to 0.005% in
    # the browser, which is why that layer is sent at 16 bits.
    #
    # The published recipe uses log(1 + k*I) with k about a million, and says it makes
    # the inner and outer corona visible at once. The reason it works is that a
    # log gives every factor of two the same display range wherever it sits.
    # Measured on the reference bracket, output units per doubling:
    #
    #     radius        1.1 R    2 R     3 R     4 R     6 R
    #     cube root     0.197   0.057   0.044   0.041   0.039
    #     log, k=1e6    0.050   0.050   0.050   0.050   0.050
    #
    # OFF BY DEFAULT and exactly the old curve at 0. The control is log10(k);
    # The recipe's own value is 6. Turn radial flatten down as this goes up -- they do
    # the same job from opposite ends and both at once inverts the picture.
    # REMOVED 2026-10-08: at the recipe's 6 the test picture went white and no look
    # used it; old settings that carry logK render as 0.
    _lk = 0.0
    if _lk > 0:
        _K = np.float32(10.0 ** _lk)
        _env = (np.log1p(_K * np.clip(src["bg"], 0, 1) ** 3)
                / np.log1p(_K)).astype(np.float32)
    else:
        _env = src["bg"]
    # SKY PEDESTAL -- see Layers.sky_p3. The radial profile radial flatten
    # divides by is the same median with the same pedestal taken off, so the
    # far field is not over-lifted. 0 = off: exactly the picture before.
    _rp = src["rprof"]
    _ss = float(P.get("skySub", 0.0) or 0.0)
    _p3 = _ss * float(getattr(layers, "sky_p3", 0.0) or 0.0)
    if _p3 > 0:
        _env = np.cbrt(np.maximum(np.clip(_env, 0, None).astype(np.float32) ** 3
                                  - np.float32(_p3), 0)).astype(np.float32)
        _pm = float(getattr(layers, "prof_max", 1.0) or 1.0)
        _q = np.cbrt(np.maximum((layers.rprof_1d.astype(np.float64) * _pm) ** 3 - _p3, 0)) / _pm
        _rp = np.maximum(np.interp(r * decim, np.arange(_q.size, dtype=np.float32), _q),
                         0.12).astype(np.float32)
        del _q
    B = (_env ** P["envGamma"]) * (1 - P["innerDim"] * wG)
    del _env
    B = B / (_rp ** P["radialFlatten"])
    B *= (1 - P["radialFlatten"] * 0.5)       # keep overall level roughly stable
    det = (1 - P["fnMix"] * wf) * mg + P["fnMix"] * wf * fn
    det = det + P["pelGain"] * (src["pel"] - 0.5)
    det = det * (1 - P["innerMix"] * wI) + P["innerMix"] * wI * inner_eff
    # PROMINENCE DETAIL, inside the gate and nowhere else.
    #
    # The corona filters cannot carry it: MGN's normalisation window clips the
    # prominence (37% of the reference one sat hard against xn = 1.0) and its
    # local-sigma division is precisely what flattens a compact bright feature.
    # Measured as correlation with the red channel's own fine structure, which
    # normalisation cannot fake: the prominence layer scores 0.940 against
    # inner 0.317, MGN 0.274 and the merged HDR 0.262.
    #
    # `prom` is the same gate that decides where prominences are brightened, so
    # this can only act where the H-alpha colour test already fired -- it cannot
    # reach the corona at any setting.
    if P.get("promDetail", 0) > 0 and "promdet" in src:
        _pw = P["promDetail"] * np.clip(src["prom"], 0, 1)
        det = det * (1 - _pw) + _pw * src["promdet"]
        del _pw
    Y = B * (P["baseLift"] + P["detailGain"] * det)
    # PARTIAL-CONVOLUTION CHAIN, as an alternative to the line above.
    #
    #     im_enhanced = im_log + a*M_1 + b*M_2 + c*M_4 + ...
    #
    # Two differences from everything else here, and they are the point:
    #
    #   ADDITIVE, not multiplicative. The line above is envelope x detail, so a
    #   detail layer's contrast is proportional to the local brightness. The recipe
    #   ADDS the masks to the log-mapped image, so a thread of a given contrast
    #   in the log domain renders the same whether it sits at 1.1 R or 6 R.
    #
    #   LINEAR, not normalised. MGN and NAFE each divide by a LOCAL
    #   statistic, which is what lets them show the whole corona at once and
    #   also what gives every part of the frame the same texture amplitude.
    #   The recipe's weights are five scalars. Faint structure stays faint, and noise
    #   in the far field stays noise instead of being lifted to signal level.
    #
    # The amplification factors are the published 100:60:20:10 ratios at 2:4:8:16
    # px, extended one octave. They are divided by the rms of the FINEST mask --
    # one number for the whole set, so the ratios between scales are exactly as
    # published -- which is what makes a slider mean the same thing on a
    # different camera.
    _hmix = float(P.get("pconvMix", 0.0))
    _hview = (view == "partialconv")
    # Where the log-mapped base sits in the Partial-conv view, leaving the rest
    # of the range for the masks. The recipe's own base runs 0.13 to 0.75. See the
    # note where it is applied.
    _PCONV_HEADROOM = 0.75
    if _hview and not (getattr(layers, "has_pconv", False) and "pconvlog" in src):
        return np.full((H, W, 3), 0.5, np.float32)
    if (_hmix > 0 or _hview) and getattr(layers, "has_pconv", False) and "pconvlog" in src:
        # THE BASE STRETCH IS LIVE, not the one the masks were built at.
        #
        # The recipe's k = 1e6 is calibrated for a normalisation whose outer corona
        # sits near 1e-6. Ours does not. On the reference bracket, xn 1.0 at the
        # limb down to 5e-4 in the far field maps to im_log 1.00 down to 0.45 --
        # so the WHOLE corona lands in the top third of the display range, the
        # inner region flattens into a solid blob and the sky lifts to grey.
        # That is what a k too large for the data looks like, and it is the
        # first thing to turn down.
        #
        # The stored layer is invertible, so the base can be re-mapped without
        # rebuilding anything: xn = expm1(im_log * ln(1+Kb)) / Kb exactly
        # recovers the normalised linear image.
        #
        # The masks come along by a scalar. Wherever K*xn >> 1,
        #     log(1+K*xn)/log(1+K) = [ln K + ln xn] / ln(1+K)
        # so an unsharp mask of im_log is an unsharp mask of ln(xn) divided by
        # ln(1+K) -- i.e. the SAME mask at any K, up to that constant. Scaling
        # by ln(1+Kb)/ln(1+Kr) therefore moves the masks to the new base
        # exactly in the regime that carries the corona, and leaves them
        # bounded in the far field, where they were built bounded.
        _kb = float(getattr(layers, "pconv_logk", 6.0))
        _kr = float(P.get("pconvLogK", _kb))
        _base = np.asarray(src["pconvlog"], np.float32)
        _mscale = 1.0
        if abs(_kr - _kb) > 1e-6:
            _Kb, _Kr = 10.0 ** _kb, 10.0 ** _kr
            _xn = np.expm1(np.clip(_base, 0, 1) * np.log1p(_Kb)) / _Kb
            _base = (np.log1p(_Kr * np.clip(_xn, 0, None))
                     / np.log1p(_Kr)).astype(np.float32)
            del _xn
            _mscale = float(np.log1p(_Kb) / np.log1p(_Kr))
        # THE LADDER IS NORMALISED, so the five scale sliders set BALANCE and
        # the master sets STRENGTH. Without this they do both at once: all five
        # at 2 is a sum of 10 against the recipe's 1.95, so dragging them up to
        # "see the effect better" multiplied the whole chain by five and drove
        # the composite into clipping -- which looks like a blown-out inner
        # corona, not like too much amplification.
        _HD = (1.0, 0.6, 0.2, 0.1, 0.05)
        _hg = [float(P.get("pconv%d" % i, d)) for i, d in enumerate(_HD)]
        _n = min(layers.n_pconv, len(_hg))
        _sum = sum(_hg[:_n])
        _norm = (sum(_HD[:_n]) / _sum) if _sum > 1e-6 else 0.0
        _hg = [g * _norm for g in _hg]
        # NORMALISE THE GAIN TO THE MASK'S STRUCTURE, NOT ITS TOTAL SPREAD.
        #
        # `pconv_rms[0]` is the 2 px mask's spread over the whole corona, and on
        # a noisy bracket most of that is photon noise, so the slider was
        # effectively calibrated in units of noise: the same setting gave a
        # quiet picture on a clean set and a grainy one on a noisy set, and
        # turning it down to kill the grain took the structure with it at the
        # same rate. build_pconv now separates the two (total^2 = structure^2 +
        # resp^2 * sigma^2) and this uses the structure part, so the slider
        # holds the amount of real detail steady and lets the grain fall where
        # the data puts it. Workdirs built before 0.22.84 carry no such figure
        # and fall back to the old normalisation, unchanged.
        _rl = (layers.pconv_rms_struct
               if len(getattr(layers, "pconv_rms_struct", [])) == layers.n_pconv
               else layers.pconv_rms)
        _r0 = float(_rl[0]) if _rl else 1.0
        if (os.environ.get("ECLIPSEFORGE_PCONV_OLDNORM") != "1"
                and getattr(layers, "pconv_ref", 0.0) > 0.0):
            _r0 = layers.pconv_ref / PCONV_REF_C
        _k = float(P.get("pconvGain", 0.06)) * _mscale / max(_r0, 1e-9)
        # SOFT THRESHOLD AGAINST THE PIXEL'S OWN EXPECTED NOISE.
        #
        # An unsharp mask of a signal-free region is not flat: f - blur(f) gives
        # every noise speck a negative ring one to three pixels out. Measured on
        # pure white noise, the mask's autocorrelation reads +1.000, -0.061,
        # -0.027, -0.009 at lags 0..3 while the input noise reads +1.000,
        # -0.001, +0.001 -- so each grain acquires a dark surround, and a bright
        # point with a dark halo is what a lit bump looks like. That is the
        # embossed "3D pattern" in the background, and it is what the method
        # does wherever there is nothing but noise to work on.
        #
        # So a soft threshold (Donoho 1995, IEEE Trans. Inf. Theory 41, 613), at k times the sigma this pixel is
        # expected to carry: below it the coefficient is consistent with noise
        # and goes to zero, above it the coefficient keeps its own amplitude
        # minus the threshold. The recipe's linearity survives where there is signal,
        # which is the only place it means anything.
        #
        # AT 0 THIS IS EXACTLY THE OLD BEHAVIOUR, coefficient for coefficient.
        _hth = float(P.get("pconvDenoise", 0.0))
        _sig = (np.asarray(src["pconvsigma"], np.float32)
                if (_hth > 0 and "pconvsigma" in src) else None)
        # ... and, in the preview, scaled by what the area average took out of
        # each mask, so the same FRACTION of coefficients falls here as in the
        # export. See the note beside pconv_prev_att.
        _att = (layers.pconv_prev_att if (preview and
                len(getattr(layers, "pconv_prev_att", [])) == layers.n_pconv)
                else None)
        _E = np.zeros_like(Y)
        _zs = float(P.get("pconvZone", 0.0))
        _zt = pconv_zone_t(r, R, float(P.get("pconvZoneR", 1.8))) if _zs > 1e-6 else None
        for i in range(_n):
            if not _hg[i]:
                continue
            _mi = np.asarray(src["pconv%d" % i], np.float32)
            if _zt is not None and i < len(PCONV_ZONE_SIGN) and PCONV_ZONE_SIGN[i]:
                # fine masks weigh 1+zone inside and 1-zone outside, coarse the reverse
                _mi = _mi * (1.0 + np.float32(_zs * PCONV_ZONE_SIGN[i]) * (1.0 - 2.0 * _zt))
            if _sig is not None and i < len(layers.pconv_resp):
                _t = np.float32(_hth * layers.pconv_resp[i]
                                * (_att[i] if _att else 1.0)) * _sig
                _mi = np.sign(_mi) * np.maximum(np.abs(_mi) - _t, 0.0)
                del _t
            _E += np.float32(_hg[i]) * _mi
            del _mi
        del _sig
        _E *= np.float32(_k)                    # the masks, in im_log units
        Yh = _base + _E
        _base_keep = _base if _hview else None
        del _base
        # THE PARTIAL-CONVOLUTION RESULT ON ITS OWN, as a monochrome view -- the
        # recipe's im_enhanced and nothing else: no envelope, no radial flatten, no
        # prominence term, no disc fill, and NO level match (there is nothing
        # to match it to here). It moves with pconvLogK, pconvGain, pconvDenoise
        # and the five scale sliders, so it can be tuned in the preview and
        # then written out through the normal grayscale export path as a
        # 16-bit TIFF, the same way MGN/FNRGF/NAFE already are.
        if _hview:
            # HEADROOM, so the masks have somewhere to go.
            #
            # Our log map is normalised to put the 99.95th percentile of the
            # luminance at xn = 1, so `_base` reaches 1.000 at the limb and the
            # WHOLE display range is spent before a single mask is added. Every
            # positive coefficient there then clipped, which is why the bright
            # collar just outside the Moon came out as a flat white band with
            # the detail missing -- the one place the masks are strongest.
            #
            # The recipe's own log-mapped HDR (its stretching slide) runs from about
            # 0.13 in the sky to 0.75 at the limb, and the slide says so out
            # loud: "notice that the inner corona and prominences are not
            # clipped". The room above 0.75 is where a*M1 + b*M2 + ... lands.
            #
            # Scaling base and masks TOGETHER, so this is a display scaling and
            # nothing else: it cannot change the balance between them, and the
            # composite path below is untouched (it level-matches to the
            # multiplicative render's own annulus mean, which already sets its
            # exposure).
            # BASE WEIGHT (0.23.7). Yh = base + k*E. The view shows
            #     pconvBase * 0.75 * base + (1 - pconvBase) * 0.5 + 0.75 * k * E
            # so at 0 the masks sit on mid grey with the same amplitude they
            # have at 1: the slider moves the base under them and nothing else.
            _hb = float(np.clip(P.get("pconvBase", 1.0), 0.0, 1.0))
            _Y = np.float32(_PCONV_HEADROOM) * Yh
            del Yh
            if _hb < 1.0:
                _Y += np.float32((1.0 - _hb)) * (np.float32(0.5)
                                                - np.float32(_PCONV_HEADROOM) * _base_keep)
            # THE DISC IS PAINTED OUT TO THE MASKS' OWN EDGE (0.23.7). The
            # masks are zero inside Rmask + PCONV_LIMB_PAD by construction, so
            # that band showed the bare log base at its brightest -- a bright
            # rim with nothing on it. The recipe's disc runs flat to the corona
            # edge; so does this one now, at the base's own value at the
            # Moon's centre (the composite is untouched -- its edge blend
            # covers the same band).
            from .detail import PCONV_LIMB_PAD as _HLP
            _pad = (Re - P["discTrim"] / decim) + (_HLP + 1.0) / decim
            _cv = float(_Y[int(round(cy)), int(round(cx))]) if (
                0 <= int(round(cy)) < H and 0 <= int(round(cx)) < W) else 0.5
            _Y = np.where(r < _pad, np.float32(_cv), _Y).astype(np.float32)
            return np.repeat(np.clip(_Y, 0, 1)[:, :, None], 3, axis=2)
        # OVERLAY ONTO THE COMPOSITE (0.23.7), not crossfaded and not
        # multiplied.
        #
        # The crossfade mixed two images with different tone curves (the
        # log-mapped one is flat, so matched in the mean it was brighter at
        # the limb and darker outside: blow-out and lost outer detail). A
        # multiplication by exp(k E) -- the recipe's straight addition in the log
        # domain -- is right for LINEAR data, but Y here is already
        # tone-mapped, so it clipped the inner corona just the same.
        #
        # Overlay of a mid-grey layer is bounded by construction: below 0.5
        # the base is multiplied, above 0.5 it is screened, and no mask can
        # push a pixel past white; the contrast it adds tapers toward either
        # end of the range. It is what a high-pass layer does in an image editor
        # and what the recipe points to ("soft light blending mode"). The grey
        # layer is EXACTLY what the Partial-conv view draws at Base weight
        # 0: 0.5 + 0.75 k E. So the view shows the layer, and the slider is
        # its opacity.
        _d = np.clip(np.float32(_hmix * _PCONV_HEADROOM) * _E, -0.5, 0.5)
        if _lsW is not None:
            _d *= _lsW
        # THE 0.24 PROMINENCE LAYER: under the layer the corona's partial-conv detail is
        # eased out, so the trace the colour removal leaves at a prominence's
        # foot does not show through the layer's soft edge
        if getattr(layers, "has_promlayer", False) and float(P.get("promFade", 1.0)) > 0:
            _f = float(P.get("promFade", 1.0))
            if preview:
                _d *= (1.0 - np.float32(_f) * src["pl_F"][:_d.shape[0], :_d.shape[1]])
            else:
                _y0, _y1, _x0, _x1 = layers.pl_box
                _d[_y0:_y1, _x0:_x1] *= (1.0 - np.float32(_f) * layers.pl_full["F"])
        _lo = Y < 0.5
        Y = np.where(_lo, Y * (1.0 + 2.0 * _d),
                     1.0 - (1.0 - Y) * (1.0 - 2.0 * _d)).astype(np.float32)
        del Yh, _E, _d, _lo
    # prominence: local-contrast modulation inside the gate, with a small
    # positive bias so a detected prominence gains presence, not just texture.
    #
    # The contrast term used to be driven by the inner-corona layer, which was
    # the best thing available before 0.18. It is not any more. Scored as
    # correlation with the H-alpha red channel's own fine structure, measured on
    # the bright core of each prominence clear of the disc mask:
    #
    #     prominence   inner-driven   promdet-driven
    #     az 226           0.714          0.828
    #     az  44           0.357          0.361
    #     az  10           0.143          0.284
    #
    # The bias stays at 0.30. Lowering it to 0.10 scores 0.828 against 0.807 on
    # the big prominence, which is not worth changing how bright every user's
    # prominences render.
    #
    # Scoped: `prom` is 0 outside the gate, so the whole term is exactly 1
    # there, and a workdir with no promdet falls back to the old driver and
    # renders bit-identically. Both are checkable, which is the point.
    _pdrv = src["promdet"] if "promdet" in src else inner_eff
    Y = Y * (1 + P["promGain"] * src["prom"] * (0.30 + 1.3 * (_pdrv - 0.5)))
    del _pdrv
    Yd = P["discLevel"] * (1 + P["earthShine"] * (2 * src["earth"] - 1))
    Y = Y * edge + Yd * (1 - edge)
    del B, det, inner_eff, Yd, wf, wI, wG, mg, fn

    # NOT raised to the Saturation exponent here. Saturation is applied AFTER
    # Temperature, Tint and the sky-cast correction below, so that at 0 the
    # chroma collapses to white as balanced, not to the balance gains
    # themselves. Measured before 0.23.8: Saturation at its floor left the
    # whole frame the flat colour of the WB gains -- blue with the corona as
    # the white reference, warm with the sky.
    a = np.clip(src["ratio"], 0.2, 3.0)
    if P.get("bgNeutral", 0) > 0:
        # weighted by the same confidence that built `ratio` -- see the note
        # where _cconf is stored
        _bn = (layers.bg_chroma[None, None, :] ** P["bgNeutral"]) - 1.0
        a = a / (1.0 + src["cconf"][:, :, None] * _bn)
    # THE CORONA AS A WHITE REFERENCE, applied FLAT. This is 0.22.48's line,
    # restored unchanged after ten versions of trying to improve it.
    #
    # Everything added to it afterwards was a WEIGHT -- fade it by the corona
    # fraction (0.22.50), by the chroma confidence, by the sky fraction -- and
    # every one of those weights drew a boundary in the picture, because a
    # weight that varies with radius applied to a gain of about 4.7 in blue IS a
    # visible edge. The test verdict on each of them was the same, and the
    # verdict on this one was "0.22.48 was still good".
    #
    # What it does out in the field is not an accident to be corrected: the far
    # field's chroma has already been faded to neutral, and a flat gain turns
    # neutral into the sky-blue that makes the corona read as white against a
    # sky. That is the picture that works.
    # coronaNeutral (0.22.48-0.23.4) was a flat gain from the 1.05-1.6 R
    # annulus at a chosen strength. Since 0.23.5 the page's "Auto: corona"
    # button samples that same ring through this chain and sets Temperature
    # and Tint instead -- one mechanism for white, and one the user can also
    # aim by hand. The key is still honoured here for an old settings file.
    if P.get("coronaNeutral", 0) > 0:
        a *= (layers.corona_gain[None, None, :] ** P["coronaNeutral"])
    # Neutralise radial (0.22.x-0.23.4) lived here: a stored per-annulus colour
    # profile divided out at render time. Removed in 0.23.5. It was measured at
    # stack time on the full pipeline only, stored in the workdir rather than
    # the settings file, never implemented in the browser preview, and
    # unbounded -- a channel median through zero became a gain of a million.
    a[:, :, 0] *= P["temp"]
    a[:, :, 2] /= P["temp"]
    a[:, :, 1] *= P.get("tint", 1.0)
    # Saturation: the balanced chroma's departure from white, raised to a
    # power. 1 leaves it alone, 0 is monochrome, 2 doubles it in the log.
    if abs(P["satur"] - 1.0) > 1e-9:
        a = a ** np.float32(P["satur"])
    # renormalise to unit luminance so colour moves never change brightness
    al = (0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2])
    a /= np.maximum(al, 1e-6)[:, :, None]
    del al
    if int(P.get("colourMode", 0) or 0) == 2:
        a = a * mono_tint(P, np.clip(Y, 0.0, 1.0))      # mono + tints: sky colour -> corona colour by brightness
    a = a * edge[:, :, None] + (1 - edge)[:, :, None]   # neutral moon disc
    # PROMINENCE STRUCTURE, CARRIED IN COLOUR RATHER THAN BRIGHTNESS.
    #
    # Measured on the reference bracket: inside a prominence the red channel is
    # at 255 in 100% of the bright core, while green sits near 59 and blue near
    # 51. Red is the max channel everywhere in there, so the hue-preserving knee
    # below sets every channel from `ms` and the chroma ratio -- which means the
    # luminance detail we spent 0.18 and 0.19 improving cannot reach the picture
    # at all. Before the knee a promDetail change is 59 levels; after it, 13.
    #
    # Green and blue have ~200 unused levels. Putting the prominence's own
    # structure there costs nothing in red and shows immediately:
    #
    #                     G spread (p10-p90)   agreement with H-alpha in G
    #   promChroma 0.0        49 - 79 levels             0.368
    #   promChroma 0.6        57 - 105 levels            0.596
    #
    # and on the other two prominences 0.565 -> 0.762 and 0.740 -> 0.827. On
    # screen it is a mean of 13.6 levels, p90 27, against 1.5 for the 0.19.0
    # luminance change. Physically it reads as the denser material going pinker
    # rather than redder, which is what more continuum through more material
    # actually looks like.
    #
    # Scoped like everything else in the gate: `prom` is 0 outside it, so the
    # factor is exactly 1 there (measured residual 1.2e-07, float rounding).
    if abs(P.get("promChroma", 0)) > 1e-6 and "promdet" in src:
        _f = 1.0 + P["promChroma"] * np.clip(src["prom"], 0, 1) * (
            2.0 * np.asarray(src["promdet"], np.float32) - 1.0)
        if abs(P["satur"] - 1.0) > 1e-9:      # follows Saturation, so 0 is grey here too
            _f = np.clip(_f, 1e-3, None) ** np.float32(P["satur"])
        a[:, :, 1] *= _f
        a[:, :, 2] *= _f
        del _f
    rgb = Y[:, :, None] * a
    del a, Y, edge
    # hue-preserving highlight shoulder (parametric knee) + optional white rolloff
    m = rgb.max(axis=2)
    knee = 0.9 - 0.35 * P["hlCompress"]          # 0.9 (off) .. 0.55 (strong)
    ms = np.where(m <= knee, m, knee + (1 - knee) * np.tanh((m - knee) / (1 - knee)))
    scale = np.where(m > 1e-6, ms / np.maximum(m, 1e-6), 1.0)
    rgb *= scale[:, :, None]
    t = np.clip((ms - 0.9) / 0.1, 0, 1) * P["hlDesat"]
    rgb = rgb * (1 - t[:, :, None]) + (ms * t)[:, :, None]
    del m, ms, scale, t
    rgb = np.clip(rgb, 0, 1) ** (1 / P["outGamma"])
    rgb = np.clip((rgb - P["bgBlack"]) / (1 - P["bgBlack"]), 0, 1)
    _eg = np.clip((r - (Re + 2.0 / decim - _dsw)) / _dsw, 0, 1)
    # with an inner corona level, contain whites moves into look() (see there)
    rgb = apply_tone(np.ascontiguousarray(rgb, np.float32), P.get("toneCurve") or [],
                     1.0 if float(P.get("coronaLevel", 0) or 0) > 0 else float(P.get("containWhites", 1.0)),
                     moon_pts=P.get("moonCurve") or [], eg=_eg, pin=pin)
    # the look controls -- see look()
    rgb = look(rgb, P, r, R, _eg, pin=pin)
    del _eg
    # WHERE THE TWO DETAIL LAYERS START (2026-10-11, seen on a test
    # set). They are built right from the rim peak outward; how close to the
    # limb their texture is shown is a picture decision, and the right value
    # differs with the Moon's size and the limb's sharpness: too close and the
    # wobble of the limb's own bright rim is amplified into a chain of dashes,
    # too far and a smooth pale strip runs round the Moon. smoothstep from
    # `detailStart` px outside the (untrimmed) disc mask to twice that.
    _gdi = float(P.get("innerDetail", 0.0) or 0.0); _gbd = float(P.get("bandDetail", 0.0) or 0.0)
    _gtd = float(P.get("threadDetail", 0.0) or 0.0)
    _dfade = None
    if (_gdi > 0 or _gbd > 0 or _gtd > 0) and view == "composite":
        _ds = max(float(P.get("detailStart", 8.0) or 0.0), 0.0)
        _dm = (r - (Re - np.float32(P["discTrim"] / decim))) * np.float32(decim)
        _t = np.clip((_dm - np.float32(_ds)) / np.float32(max(_ds, 4.0)), 0, 1)
        _dfade = (_t * _t * (3 - 2 * _t)).astype(np.float32)
        del _dm, _t
        if _lsW is not None:
            _dfade *= _lsW
    _lsOn = _lsW is not None
    _lsW = None                                   # the map is not needed below
    # THE INNER DETAIL LAYER, on the finished picture's brightness (colour kept)
    _gd = float(P.get("innerDetail", 0.0) or 0.0)
    if _gd > 0 and view == "composite" and "indet" in src:
        _f = np.asarray(src["indet"], np.float32)[:rgb.shape[0], :rgb.shape[1]]
        if _dfade is not None:
            _f = _f * _dfade
        rgb = np.clip(rgb * np.exp(np.float32(INNER_DETAIL_GAIN * _gd) * _f)[:, :, None], 0, 1).astype(np.float32)
    _gb = float(P.get("bandDetail", 0.0) or 0.0)
    if _gb > 0 and view == "composite" and "bdet" in src:
        _f = np.asarray(src["bdet"], np.float32)[:rgb.shape[0], :rgb.shape[1]]
        _bc = float(P.get("bandCoarse", 1.0))
        if _bc < 1.0 and "bdetf" in src:
            _bc = max(_bc, 0.0)
            _f = (np.float32(_bc) * _f + np.float32(1.0 - _bc)
                  * np.asarray(src["bdetf"], np.float32)[:rgb.shape[0], :rgb.shape[1]])
        if _dfade is not None:
            _f = _f * _dfade
        _bf = float(P.get("bandFaint", 0.0) or 0.0)
        if _bf > 0:
            _y = (0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]) / np.float32(_bf)
            _y = np.clip(_y, 0, 1)
            _f = _f * (_y * _y * (3 - 2 * _y))
        rgb = np.clip(rgb * np.exp(np.float32(_gb) * _f)[:, :, None], 0, 1).astype(np.float32)
        del _f
    # THE THREAD DETAIL LAYER, the same way (colour kept)
    if _gtd > 0 and view == "composite" and "tdet" in src:
        _f = np.asarray(src["tdet"], np.float32)[:rgb.shape[0], :rgb.shape[1]]
        if _dfade is not None:
            _f = _f * _dfade
        rgb = np.clip(rgb * np.exp(np.float32(THREAD_DETAIL_GAIN * _gtd) * _f)[:, :, None], 0, 1).astype(np.float32)
        del _f
    # STRUCTURE, then FINAL SHARPENING, on the finished picture, before the ring overlay.
    if view in ("composite", "moon") and float(P.get("structure", 0.0)) > 1e-6:
        rgb = structure_boost(np.ascontiguousarray(rgb, np.float32), cy, cx, R,
                              float(P["structure"]), pin=pin,
                              soft=(_lsS, _lsR) if _lsOn else None)
    if max(float(P.get("finalMid", 0)), float(P.get("finalDark", 0)),
           float(P.get("finalLight", 0))) > 1e-6:
        rgb = final_sharpen(np.ascontiguousarray(rgb, np.float32), R,
                            float(P["finalMid"]), float(P["finalDark"]),
                            float(P["finalLight"]), float(P.get("finalNoise", 0)),
                            soft=(cy, cx, _lsS, _lsR) if _lsOn else None)
    # THE MOON GLOW (2026-11-18), on the finished picture, before the
    # prominence and star layers
    if view in ("composite", "moon") and float(P.get("moonGlow", 0.0) or 0.0) > 1e-6:
        rgb = moon_glow(rgb, float(P["moonGlow"]), cy, cx, R,
                        getattr(layers, "glow_shape", None),
                        alpha=moon_alpha(layers, P, decim, rgb.shape[:2]),
                        gate=src.get("prom"))
    # THE CINEMATIC FINISH (2026-11-19): corona glow, Moon in the sky's
    # colour, vignette -- after the Moon glow, before the prominence and star
    # layers
    if view == "composite" and max(float(P.get("coronaGlow", 0) or 0), float(P.get("vignette", 0) or 0),
                                   float(P.get("moonSky", 0) or 0)) > 1e-6:
        rgb = cine(rgb, P, cy, cx, R, moon_alpha(layers, P, decim, rgb.shape[:2]), pin=pin)
    # THE 0.24 PROMINENCE LAYER, over the finished picture (after the final
    # sharpening, so its soft edge is not sharpened into a line)
    if view == "composite" and getattr(layers, "has_promlayer", False):
        from .promlayer import overlay as _pov
        if preview:
            _m = {k: src["pl_" + k] for k in ("L", "C", "W1", "W2", "F")}
            _hh, _ww = rgb.shape[:2]
            _m = {k: v[:_hh, :_ww] for k, v in _m.items()}
            _pov(rgb, _m, P, R)
        else:
            _y0, _y1, _x0, _x1 = layers.pl_box
            _sub = np.ascontiguousarray(rgb[_y0:_y1, _x0:_x1])
            if keep is not None and float(P.get("promLayer", 1.0)) > 0:
                _corona = rgb.copy()          # the picture without the layer
            _pov(_sub, layers.pl_full, P, R)
            rgb[_y0:_y1, _x0:_x1] = _sub
    # A CONFIRMED COMET is part of the picture; its strength control raises
    # it there, before the stars are laid on (comets.overlay)
    if view == "composite" and getattr(layers, "has_comet", False):
        from .comets import overlay as _cov
        _cov(rgb, layers.cm_prev if preview else layers.cm_full, P)
        if _corona is not None:
            _cov(_corona, layers.cm_full, P)
    # THE STAR LAYER, over the finished picture too (stars.overlay)
    if view == "composite" and getattr(layers, "has_stars", False):
        from .stars import overlay as _sov
        _sov(rgb, layers.st_prev if preview else layers.st_full, P,
             getattr(layers, "corona_gain", None))
        if _corona is not None:
            _sov(_corona, layers.st_full, P, getattr(layers, "corona_gain", None))
    if _corona is not None and not (P["ringBlend"] > 0 and "contact" in src):
        keep["corona"] = _corona
        _corona = None
    if P["ringBlend"] > 0 and "contact" in src:
        c = src["contact"]
        sc = P["ringScale"]
        rdy, rdx = P["ringDY"] / decim, P["ringDX"] / decim
        if abs(sc - 1) > 1e-4 or abs(rdy) > 1e-3 or abs(rdx) > 1e-3:
            # out(y,x) = in(cy + (y-cy-rdy)/sc, cx + (x-cx-rdx)/sc)
            mat = np.array([[1 / sc, 0], [0, 1 / sc]], np.float64)
            off = [cy - (cy + rdy) / sc, cx - (cx + rdx) / sc]
            ct = np.empty_like(c)
            for ch in range(3):
                ct[:, :, ch] = ndimage.affine_transform(
                    c[:, :, ch], mat, offset=off, order=1, mode="constant", cval=0)
            c = ct
        ring = ring_light(c, rgb, P, cy, cx, R, getattr(layers, "contact_peak", 1.0))
        rgb = 1 - (1 - rgb) * (1 - P["ringBlend"] * ring)
        if _corona is not None:
            keep["corona"] = 1 - (1 - _corona) * (1 - P["ringBlend"] * ring)
            _corona = None
    # THE MOON VIEW (0.24): the finished Moon on its own -- the composite's
    # disc (level, earthshine, colour, its own curve), black outside it, the
    # disc's soft edge as the fade. What the Moon-layer export carries.
    if view == "moon":
        rgb = rgb * (1.0 - moon_alpha(layers, P, decim, rgb.shape[:2]))[:, :, None]
    return rgb


GLOW_RING = (1.02, 1.04)      # R: where the corona beside the limb is sampled
GLOW_BINS = 720
GLOW_SMOOTH = 4.0             # bins (2 degrees): sigma of the smoothing along the limb
# PROMINENCES ARE LEFT OUT of the glow's colour (2026-11-20): the prominence
# gate's pixels above GLOW_GATE are not sampled (moon_glow), and a running
# median over GLOW_MEDIAN bins (12.5 degrees) takes out what is left of
# narrow bright features before the smoothing.
GLOW_GATE = 0.05
GLOW_MEDIAN = 25


GLOW_TREND = (0.85, 0.95)     # R: the fall-off's trend is fitted here and carried on to the limb
GLOW_SOFT = 0.6               # the fall-off raised to this power: a softer, wider glow


def glow_profile(shape):
    """The Moon glow's fall-off as the render uses it (2026-11-19).

    1. Beyond 0.95 R the measured rings are replaced by the trend of
       0.85-0.95 R (an exponential in r), where that is lower: on the 600 mm
       set the last three rings jump away from it (0.60 / 0.79 / 1.00 against
       a trend of 0.52 / 0.60 / 0.69) -- most likely the stack's own edge,
       the corona smeared into the disc as the Moon drifts and the limb's
       blur, not glow -- and drew a dense bright rim.
    2. Scaled to 1 at the last ring and raised to GLOW_SOFT, so the glow
       reaches further in and the edge stands out less (chosen by eye on the
       600 mm set from 1 / 0.75 / 0.6 / 0.45)."""
    shp = np.asarray(shape, np.float64)
    rc = np.arange(len(shp)) * 0.01 + 0.005
    m = (rc >= GLOW_TREND[0]) & (rc <= GLOW_TREND[1]) & (shp > 0)
    if m.sum() >= 4:
        p = np.polyfit(rc[m], np.log(shp[m]), 1)
        k = rc > GLOW_TREND[1]
        shp[k] = np.minimum(shp[k], np.exp(np.polyval(p, rc[k])))
    if shp[-1] > 0:
        shp = shp / shp[-1]
    return [float(v) for v in np.clip(shp, 0, None) ** GLOW_SOFT]


GLOW_DETAIL = 0.5    # share of the fine detail (< 0.03 R) the corona glow gives back
# share of the corona glow kept on the Moon's disc (2026-11-20): the glow is a
# wide blur and spread over the dark disc as a veil -- on a test set it lifted
# the Moon from 56 to 76 levels and turned it olive in the warm look
GLOW_ON_MOON = 0.15


def cine(rgb, P, cy, cx, R, alpha, pin=None):
    """THE CINEMATIC FINISH (2026-11-19), on the finished picture.

    Asked for after comparing renders with references that have "more
    dynamic, some glow, some pep". Measured against those references, the
    looks so far had the smallest brightness range between the inner corona
    and the sky of all thirteen images compared, and one of the brightest
    skies. Fitting the tone curve to their brightness profile matched the
    numbers but amplified the grain in the outer corona about three times.
    What the references have instead is light: a smooth glow around the Moon
    with the filaments drawn on top of it.

    coronaGlow: a bloom from the corona's own light -- the picture above 45 %
    brightness (the disc left out), blurred over 0.13 R and 0.5 R, in the
    inner corona's own colour, screened on. Being blurred it lifts the corona
    without lifting its grain. The fine detail it would wash out (scales below
    0.03 R) is given back in part (GLOW_DETAIL), so the loops at the limb stay
    visible without the mottled texture there coming back in full.
    moonSky: the Moon's disc tinted to the sky's own colour (its median beyond
    3 R, softened), keeping its brightness; the tint fades out on the disc's
    bright pixels (the glow at the limb).
    vignette: the frame darkened toward its corners, from 30 % of the way out
    from the centre.

    The picture-wide numbers (the glow map itself, the corona's and the sky's
    colour, the frame's centre and size in units of R) go into `pin`, so a 1:1
    crop renders as that window of the whole picture: the glow is a blur over
    half a lunar radius, and a crop on its own would miss the light around it
    (measured: +44 levels in a crop against +33 in the picture)."""
    rgb = np.asarray(rgb, np.float32)
    pin_ok = pin is not None and "cine_frame" in pin
    H, W = rgb.shape[:2]
    yy = np.arange(H, dtype=np.float32)[:, None]
    xx = np.arange(W, dtype=np.float32)[None, :]
    rn = np.sqrt((yy - np.float32(cy)) ** 2 + (xx - np.float32(cx)) ** 2) / np.float32(R)
    al = np.clip(np.asarray(alpha, np.float32), 0, 1)
    lw = np.array([0.2126, 0.7152, 0.0722], np.float32)
    amt = float(P.get("coronaGlow", 0) or 0)
    if amt > 1e-6:
        if pin_ok and pin.get("cine_g") is not None:
            # a crop: the whole picture's glow map, sampled where this window is
            gp = np.asarray(pin["cine_g"], np.float32)
            gcy, gcx, gR = pin["cine_g_geo"]
            g = ndimage.map_coordinates(
                gp, [np.repeat(gcy + (yy - np.float32(cy)) / np.float32(R) * gR, W, 1),
                     np.repeat(gcx + (xx - np.float32(cx)) / np.float32(R) * gR, H, 0)],
                order=1, mode="nearest").astype(np.float32)
        else:
            Y = rgb @ lw
            src = np.clip((Y - 0.45) / 0.55, 0, 1) * (1 - al)
            f = max(1, int(round(float(R) / 100.0)))
            sm = src[::f, ::f]
            g = 0.6 * ndimage.gaussian_filter(sm, 0.13 * R / f) + 0.4 * ndimage.gaussian_filter(sm, 0.5 * R / f)
            g = g / max(float(g.max()), 1e-6)
            if pin is not None and not pin_ok:
                pin["cine_g"] = g.astype(np.float32)
                pin["cine_g_geo"] = [float(cy) / f, float(cx) / f, float(R) / f]
            g = ndimage.map_coordinates(g, [np.repeat(yy / f, W, 1), np.repeat(xx / f, H, 0)],
                                        order=1, mode="nearest").astype(np.float32)
            del Y, src
        if pin_ok and pin.get("cine_k"):
            k = np.asarray(pin["cine_k"], np.float32)
        else:
            sel = (rn >= 1.1) & (rn < 1.5)
            k = rgb[sel].mean(axis=0) if sel.sum() > 50 else np.ones(3, np.float32)
            k = np.sqrt(k / max(float(k.mean()), 1e-6)).astype(np.float32)
            if pin is not None:
                pin["cine_k"] = [float(v) for v in k]
        gl = np.clip(np.float32(amt) * g[:, :, None] * k[None, None, :], 0, 1)
        gl *= (1 - np.float32(1 - GLOW_ON_MOON) * al)[:, :, None]
        det = np.empty_like(rgb)
        for c in range(3):
            det[:, :, c] = rgb[:, :, c] - ndimage.gaussian_filter(rgb[:, :, c], 0.03 * R)
        rgb = np.clip(rgb + gl * (1 - rgb) + np.float32(GLOW_DETAIL) * gl * det, 0, 1)
        del g, gl, det
    ms = float(P.get("moonSky", 0) or 0)
    if ms > 1e-6:
        sk = None
        if pin_ok and pin.get("cine_sky") is not None:
            sk = np.asarray(pin["cine_sky"], np.float32)
        elif not pin_ok:
            sky = rn > 3.0
            if sky.sum() < 2000:
                sky = rn > 2.2
            if sky.sum() > 500:
                sk = np.median(rgb[sky], axis=0)
            if pin is not None:
                pin["cine_sky"] = None if sk is None else [float(v) for v in sk]
        if sk is not None:
            sk = sk / max(float(sk @ lw), 1e-6)
            sk = np.clip(sk, 1e-3, None) ** 0.8           # a softer tint than the sky itself
            sk = (sk / max(float(sk @ lw), 1e-6)).astype(np.float32)
            Ym = (rgb @ lw)[:, :, None]
            # fading out on the bright pixels: the glow at the limb stays
            # white rather than turning into a bright blue ring
            w = (np.float32(ms) * al)[:, :, None] * np.clip(1 - Ym / 0.6, 0, 1)
            rgb = np.clip(rgb * (1 - w) + Ym * sk[None, None, :] * w, 0, 1)
    vg = float(P.get("vignette", 0) or 0)
    if vg > 1e-6:
        if pin_ok:
            fy, fx, fd = pin["cine_frame"]
            hc, wc, dd = cy + fy * R, cx + fx * R, fd * R
        else:
            hc, wc, dd = (H - 1) / 2.0, (W - 1) / 2.0, float(np.hypot(H / 2.0, W / 2.0))
        dn = np.sqrt((yy - np.float32(hc)) ** 2 + (xx - np.float32(wc)) ** 2) / np.float32(dd)
        v = 1 - np.float32(vg) * np.clip((dn - 0.3) / 0.7, 0, 1) ** 1.6
        rgb = rgb * v[:, :, None]
    if pin is not None and not pin_ok:
        pin["cine_frame"] = [((H - 1) / 2.0 - cy) / R, ((W - 1) / 2.0 - cx) / R,
                             float(np.hypot(H / 2.0, W / 2.0)) / R]
    return rgb.astype(np.float32)


def moon_glow(rgb, strength, cy, cx, R, shape=None, alpha=None, gate=None):
    """THE MOON GLOW (2026-11-18): the corona's light scattered onto the dark
    Moon, as a long exposure shows it -- strongest at the rim, fading toward
    the centre, brighter under bright streamers.

    The glow's brightness and colour at the rim are the finished picture's own
    corona just outside the limb (GLOW_RING, per direction in GLOW_BINS bins,
    smoothed with a sigma of 2 degrees); `strength` 1 means the glow at the rim equals
    that corona. Inward it falls off with the radial shape the Moon layer
    measured on the Moon-aligned stack (moonlayer.glow_shape; 1 at the rim).
    It is screened onto the disc and the strip out to GLOW_RING[0], and
    nowhere made brighter than the corona beside it, so the pale strip at the
    limb cannot become a bright ring.

    Measured on the sample dataset (half size, R = 307 px) at 0.6, levels of
    255 at 2, 4, 8, 15, 30 and 60 px inside the limb: 146, 135, 118, 89, 64,
    48 (glow 0: 61, 41, 34, 35, 36, 35); the strip outside the limb stays at
    the corona's level (187-190)."""
    if shape is None:
        from .moonlayer import DEFAULT_GLOW_SHAPE
        shape = glow_profile(DEFAULT_GLOW_SHAPE)
    H, W = rgb.shape[:2]
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    yy -= np.float32(cy); xx -= np.float32(cx)
    rn = np.sqrt(yy * yy + xx * xx) / np.float32(R)
    tb = ((np.arctan2(yy, xx) + np.pi) / (2 * np.pi) * GLOW_BINS).astype(np.int32) % GLOW_BINS
    del yy, xx
    ring = (rn >= GLOW_RING[0]) & (rn < GLOW_RING[1])
    if ring.sum() < 50:
        return rgb
    # PROMINENCES LEFT OUT (2026-11-20): the ring runs through them, and on a
    # set with many their red was carried into the disc as stripes. Measured
    # on a test set: three groups of 8-12 degrees, R/G up to 18 against the
    # corona's 1.6-1.8. The pixels of the prominence gate are left out; a
    # direction with none left takes its neighbours' value (below).
    if gate is not None:
        g = np.asarray(gate, np.float32)[:H, :W]
        if g.shape == ring.shape:
            keep = ring & (g <= GLOW_GATE)
            if keep.sum() >= 50:
                ring = keep
    cnt = np.bincount(tb[ring], None, GLOW_BINS)
    C = np.empty((GLOW_BINS, 3), np.float32)
    for k in range(3):
        v = np.bincount(tb[ring], rgb[:, :, k][ring], GLOW_BINS) / np.maximum(cnt, 1)
        # an empty bin (the ring off the frame) takes its neighbours' value
        if (cnt == 0).any() and (cnt > 0).any():
            idx = np.arange(GLOW_BINS); okb = cnt > 0
            v = np.interp(idx, idx[okb], v[okb], period=GLOW_BINS)
        v = ndimage.median_filter(v, size=GLOW_MEDIAN, mode="wrap")
        C[:, k] = ndimage.gaussian_filter1d(v, GLOW_SMOOTH, mode="wrap")
    # THE SHAPE. The measured fall-off ends at the last ring centre (0.985 R);
    # it is carried on to the limb with its own last slope instead of being
    # held at 1, which drew a flat band 9 px wide inside the limb at full
    # size (R = 621 px: 169 levels flat from 9 to 4 px inside at 0.85).
    shp = np.asarray(shape, np.float32)
    rc = np.arange(len(shp), dtype=np.float32) * 0.01 + 0.005
    slope = float(shp[-1] - shp[-2]) / 0.01 if len(shp) > 1 else 0.0
    rc = np.append(rc, 1.0).astype(np.float32)
    shp = np.append(shp, shp[-1] + max(slope, 0.0) * (1.0 - float(rc[-2]))).astype(np.float32)
    # WHERE IT GOES (2026-11-19): on the disc, and in the disc's soft edge in
    # proportion to how much of each pixel is disc (`alpha`, the render's own
    # edge ramp): pixel = alpha x glowing disc + (1 - alpha) x corona. Before,
    # the glow was screened over the edge and faded out separately, and on a
    # full-size set the two ramps crossed: a bright line at the limb and a
    # darker one 3-4 px out (182 -> 177 -> 192 levels at 0.85, R = 621 px).
    if alpha is None:
        alpha = (rn < 1.0).astype(np.float32)
    on = alpha > 0
    full = alpha >= 0.999
    # the disc's own level next to the limb, per direction, for the edge
    # pixels whose disc part cannot be seen on its own
    near = full & (rn >= 0.96) & (rn < 0.99)
    Dl = np.zeros((GLOW_BINS, 3), np.float32)
    if near.sum() > 50:
        cn = np.bincount(tb[near], None, GLOW_BINS); okn = cn > 0
        for k in range(3):
            v = np.bincount(tb[near], rgb[:, :, k][near], GLOW_BINS) / np.maximum(cn, 1)
            if (~okn).any() and okn.any():
                idx = np.arange(GLOW_BINS)
                v = np.interp(idx, idx[okn], v[okn], period=GLOW_BINS)
            Dl[:, k] = ndimage.gaussian_filter1d(v, GLOW_SMOOTH, mode="wrap")
    o = rgb[on]
    a = alpha[on][:, None].astype(np.float32)
    D = np.where(full[on][:, None], o, Dl[tb[on]])
    f = np.interp(np.minimum(rn[on], 1.0), rc, shp, left=float(shp[0]),
                  right=float(shp[-1])).astype(np.float32)
    Cd = C[tb[on]]
    G = np.clip(np.float32(strength) * Cd * f[:, None], 0, 1)
    # capped at the corona beside the limb with a soft knee from 80 % of it,
    # so a strong glow still rises to the limb instead of running flat (a
    # hard cap drew an 11 px flat band at 0.85 on R = 621 px)
    Gs = 1.0 - (1.0 - D) * (1.0 - G)
    cap = np.maximum(D, Cd); kn = 0.8 * cap; span = np.maximum(cap - kn, 1e-6)
    Gd = np.where(Gs > kn, kn + span * np.tanh((Gs - kn) / span), Gs).astype(np.float32)
    out = rgb.copy()
    # in the soft edge the glow is a floor under the picture: the larger of
    # the two. Both rise toward the corona, so the profile only ever rises.
    # (A mix by the ramp did not work: the picture's edge is steeper than its
    # ramp, mixed before the tone curve -- it overshot by 20 levels 4-6 px
    # out, or dipped 8 levels where the ramp began, at 0.85 on R = 621 px.)
    out[on] = np.where(full[on][:, None], Gd, np.maximum(o, Gd))
    return out.astype(np.float32)


def ring_light(c, rgb, P, cy, cx, R, peak=1.0):
    """THE DIAMOND RING'S OWN LIGHT (2026-11-19), from the contact layer `c`,
    ready to be screened on.

    `c` is display-encoded over the frame's own peak (lin = c^2.2, 1 = the
    brightest channel of the bead, contact.json), so its bright core keeps a
    gradient and its colour; an older layer was clipped at the frame's 99.9th
    percentile, and there 35 % of the ring's pixels had a channel at 1 and
    14 % were flat white (measured on a test set).

    1. THE FLOOR. The whole frame used to be screened on, and its sky and
       corona paled the picture (sky +15 levels, corona +18-20, Moon +30 on
       the test set). Now a floor t is taken off the linear light, softly
       (x m, m = bl/(bl + t), bl = the light blurred over 0.6 % of R),
       t = 10^(-1 - 2.5 x ringSize) of the peak: 0 keeps the bead and what is
       above 10 % of it, 1 the glare down to 0.03 %. On the test set the
       contact frame's Moon is at 0.015 % of the peak, its sky at 0.004 %.
    1b. ITS EXPOSURE. Ring exposure multiplies the light by 2^EV before the
       highlight shoulder: 0 = the peak just white, a thin arc as the camera
       saw it; higher = a thicker, glowing core.
    2. ITS COLOUR. The glare as shot came out orange (red/green 1.36,
       blue/green 0.70 on the test set: the camera white balance, before any
       of the look's colour work). The glare's own median colour is divided
       out, so Ring temperature 1 is white; above 1 warmer, below cooler.
       Ring saturation raises the chroma to a power, as Saturation does.
    3. ITS HIGHLIGHTS. A hue-preserving shoulder on the brightest channel,
       knee at 1 - 0.5 x ringHL, going to white at the very top: the core
       turns white without the hard channel-by-channel clip that tinted its
       edge.
    4. ITS FALL-OFF. Back to display with gamma 2.2 - 1.1 x ringFall: 0 is the
       soft fall-off of a plain display conversion, 1 a steep one -- a smaller,
       harder core with less grey glare over the corona around it."""
    c = np.clip(np.asarray(c, np.float32), 0, 1)
    # IN UNITS OF THE BEAD'S PEAK, not of the frame's 99.9th percentile: on
    # the test set the peak is 103x that percentile, and measured against it
    # the mask and the white point turned everything above 1 % of it white --
    # a wide blob, and the red prominence white with it. Relative to the peak
    # the ring renders as a camera shows it: a thin bright arc, its glare
    # falling off around it. (`peak` stays for the record; a layer built
    # before 2026-11-19 was clipped at 1 and is used as it is.)
    lin = c ** 2.2
    Y = 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]
    bl = ndimage.gaussian_filter(Y, max(0.006 * float(R), 0.7))
    sz = min(max(float(P.get("ringSize", 0.5)), 0.0), 1.0)
    t = 10.0 ** (-1.0 - 2.5 * sz)
    # the floor taken off softly: bl^2/(bl + t) -- bl - t well above the
    # floor, fading as bl^2/t below it, so the glare thins out by itself
    # instead of being cut. A mask between t and 3t did cut it: next to the
    # bead the glare falls 3x within a few pixels, and with the exposure
    # raised that showed as a hard edge on the Moon.
    m = (bl / (bl + np.float32(t))).astype(np.float32)
    # chroma at unit luminance, the glare's own median colour divided out
    a = lin / np.maximum(Y, 1e-6)[:, :, None]
    sel = (Y > t) & (Y < 0.3)
    if sel.sum() > 50:
        k = np.median(a[sel], axis=0)
    else:
        k = np.ones(3, np.float32)
    k = k / max(float(0.2126 * k[0] + 0.7152 * k[1] + 0.0722 * k[2]), 1e-6)
    a = np.clip(a / k[None, None, :], 0.05, 20.0)
    T = float(P.get("ringTemp", 1.2))
    a[:, :, 0] *= T
    a[:, :, 2] /= T
    S = float(P.get("ringSat", 1.0))
    if abs(S - 1.0) > 1e-9:
        a = a ** np.float32(S)
    a /= np.maximum(0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2], 1e-6)[:, :, None]
    ring = (Y * m * np.float32(2.0 ** float(P.get("ringExpo", 0.0))))[:, :, None] * a
    mx = ring.max(axis=2)
    knee = 1.0 - 0.5 * min(max(float(P.get("ringHL", 0.5)), 0.0), 1.0)
    ms = np.where(mx <= knee, mx, knee + (1 - knee) * np.tanh((mx - knee) / max(1 - knee, 1e-3)))
    ring *= (ms / np.maximum(mx, 1e-6))[:, :, None]
    w = np.clip((ms - 0.9) / 0.1, 0, 1)[:, :, None]
    ring = ring * (1 - w) + ms[:, :, None] * w
    g = 2.2 - 1.1 * min(max(float(P.get("ringFall", 0.6)), 0.0), 1.0)
    ring = np.clip(ring, 0, 1) ** np.float32(1.0 / g)
    return np.clip(ring, 0, 1).astype(np.float32)


def crop_layers(L, y0, y1, x0, x1):
    """A shallow copy of `L` whose full-resolution arrays are the box
    [y0:y1, x0:x1] -- so render(crop, P, preview=False) renders that window
    of the export at full resolution in a fraction of the time. Picture-wide
    numbers are NOT the crop's: pass the `pin` of a full-frame render.
    (The 1:1 crop, 0.25.1; the same shim the cloud comparisons used.)"""
    import copy
    C = copy.copy(L)
    Hf, Wf = L.full["bg"].shape
    y0, y1, x0, x1 = max(0, y0), min(Hf, y1), max(0, x0), min(Wf, x1)
    C.full = {}
    for k, v in L.full.items():
        if hasattr(v, "shape") and len(v.shape) >= 2 and v.shape[:2] == (Hf, Wf):
            C.full[k] = np.ascontiguousarray(v[y0:y1, x0:x1])
        else:
            C.full[k] = v
    og, om = L.geometry, L.mask_radius_map

    def geometry(decim=1):
        cy, cx, Rr = og(decim)
        return (cy - y0, cx - x0, Rr) if decim == 1 else (cy, cx, Rr)

    def mask_radius_map(shape, decim=1):
        if decim != 1:
            return om(shape, decim)
        return np.ascontiguousarray(om((Hf, Wf), 1)[y0:y1, x0:x1])
    C.geometry, C.mask_radius_map = geometry, mask_radius_map
    if getattr(L, "has_promlayer", False):
        py0, py1, px0, px1 = L.pl_box
        a0, a1, b0, b1 = max(py0, y0), min(py1, y1), max(px0, x0), min(px1, x1)
        if a1 > a0 and b1 > b0:
            C.pl_box = (a0 - y0, a1 - y0, b0 - x0, b1 - x0)
            C.pl_full = {k: (np.ascontiguousarray(v[a0 - py0:a1 - py0, b0 - px0:b1 - px0])
                             if hasattr(v, "shape") and v.ndim >= 2 else v)
                         for k, v in L.pl_full.items()}
        else:
            C.has_promlayer = False
    if getattr(L, "has_stars", False):
        st = []
        for s in L.st_full:
            cy, cx, rin, rout, sig, sy0, sx0, Ls, N, Cc = s
            st.append((cy - y0, cx - x0, rin, rout, sig, sy0 - y0, sx0 - x0, Ls, N, Cc))
        C.st_full = st
    C.shape = (y1 - y0, x1 - x0)
    C.crop_box = (y0, y1, x0, x1)
    return C


# THE DISC'S SOFT EDGE ON A SMALL MOON (2026-11-28). The edge softness is a
# width in pixels (default 12). On a Moon of 133 px radius that is 9 % of the
# radius: the corona's fade-in then reaches so far into the disc that it
# crosses the Moon glow, and a second edge shows inside the limb -- the
# brightness rose to 0.224 at 125 px, fell to 0.217 and rose again to the
# limb at 135 px. With 8 px or less it rises all the way and one edge is
# left. From a Moon radius of DISC_SOFT_FULL_R px up the width is as set;
# below, it shrinks with the radius (133 px: 6.7 px). The page's
# discSoftScale is the same.
DISC_SOFT_FULL_R = 240.0


def disc_soft_scale(r_full):
    try:
        return float(min(1.0, max(float(r_full), 1.0) / DISC_SOFT_FULL_R))
    except Exception:
        return 1.0


def moon_alpha(layers, P, decim, shape):
    """1 on the Moon's disc, 0 outside, the disc's soft edge between -- the
    same ramp the render uses to put the disc in (1 - edge)."""
    H, W = shape
    cy, cx, R = layers.geometry(decim)
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx)
    Re = layers.mask_radius_map((H, W), decim) + float(P.get("discTrim", 0.0)) / decim
    _dsw = max(float(P.get("discSoft", 12.0)) * disc_soft_scale(R * decim), 1.0) / decim
    return (1.0 - np.clip((r - (Re + 2.0 / decim - _dsw)) / _dsw, 0, 1)).astype(np.float32)


def export_moon_layer(layers, params, out_path, composite, size="full"):
    """THE MOON AS ITS OWN LAYER (0.24): a 16-bit RGBA TIFF on the
    export's grid -- the composite's own disc pixels, alpha = the disc with its
    soft edge. Laid over the composite (Normal) it changes nothing; it is there
    to be edited on its own."""
    import tifffile
    from . import icc
    P = dict(defaults_for(getattr(layers, "mode", None))); P.update(params or {})
    a = moon_alpha(layers, P, 1, composite.shape[:2])
    full = np.concatenate([np.asarray(composite, np.float32) * (a[:, :, None] > 0),
                           a[:, :, None]], -1)
    full = apply_orient(full, P.get("orient", ""))
    if size == "half":
        h2, w2 = full.shape[0] // 2 * 2, full.shape[1] // 2 * 2
        f = full[:h2, :w2].reshape(h2 // 2, 2, w2 // 2, 2, 4)
        aa = f[..., 3].mean(axis=(1, 3))
        c = (f[..., :3] * f[..., 3:4]).sum(axis=(1, 3)) / np.maximum(
            f[..., 3].sum(axis=(1, 3)), 1e-9)[..., None]
        full = np.concatenate([c, aa[..., None]], -1)
    prof = icc.srgb_profile()
    tifffile.imwrite(out_path, (np.clip(full, 0, 1) * 65535 + 0.5).astype(np.uint16),
                     photometric="rgb", extrasamples=[2], compression="zlib",
                     extratags=[(34675, 1, len(prof), prof, False)])


def _range_note(a, gray):
    """What fraction of the container this view actually uses.

    A detail view is rendered at the slider setting it will contribute to the
    composite, not at a setting that fills the histogram: measured on the
    reference render, MGN occupies 14% of the 16-bit range where FNRGF occupies
    81%. Someone compositing the layers by hand needs to know that before they
    stretch one in another program, so it goes in the file.
    """
    try:
        lo, hi = np.percentile(a, [1, 99])
        return "p1 %.4f p99 %.4f (%.0f%% of full scale)" % (lo, hi, 100 * (hi - lo))
    except Exception:
        return "unknown"


def _png_add_iccp(path, prof):
    """Insert an iCCP chunk into a PNG that was written without one.

    OpenCV writes the only 16-bit PNG we can produce and has no way to embed a
    profile, so this file went out untagged -- the exact case the sRGB tagging
    was added to prevent, and the one that makes astronomy software read it as linear.
    Rewriting the container is cheap and lossless: iCCP goes after IHDR, which
    is where the spec requires it (PNG 1.2, 4.2.2.4).
    """
    import struct
    import zlib
    try:
        with open(path, "rb") as f:
            blob = f.read()
        if blob[:8] != b"\x89PNG\r\n\x1a\n" or b"iCCP" in blob[:4096]:
            return
        ihdr_len = struct.unpack(">I", blob[8:12])[0]
        cut = 8 + 12 + ihdr_len                  # end of the IHDR chunk
        body = b"sRGB\0\0" + zlib.compress(prof, 9)
        chunk = (struct.pack(">I", len(body)) + b"iCCP" + body
                 + struct.pack(">I", zlib.crc32(b"iCCP" + body) & 0xFFFFFFFF))
        with open(path, "wb") as f:
            f.write(blob[:cut] + chunk + blob[cut:])
    except Exception:
        pass                                     # a missing tag is not fatal


def thumbnail(arr, path, width=480):
    """A small sRGB JPEG of a finished picture (float 0..1, HxW or HxWx3) for
    the Versions strip: box-binned to about `width` px wide, so a 44 Mpx
    export costs a few hundred ms and 30 kB."""
    a = np.asarray(arr, np.float32)
    if a.ndim == 2:
        a = np.repeat(a[:, :, None], 3, axis=2)
    f = max(1, int(round(a.shape[1] / float(width))))
    H2, W2 = a.shape[0] // f * f, a.shape[1] // f * f
    if f > 1:
        a = a[:H2, :W2].reshape(H2 // f, f, W2 // f, f, 3).mean(axis=(1, 3))
    Image.fromarray((np.clip(a, 0, 1) * 255 + 0.5).astype(np.uint8)).save(
        path, quality=86, optimize=True)
    return path


# THE MERGE ITSELF, as a 32-bit float TIFF (2026-10-29): the linear HDR
# before any look -- no stretch, no detail layers, no colour controls -- for
# finishing in other software. The pixels are hdr_rgb.npy as the stack wrote it
# (white balanced, sRGB primaries, linear), scaled so the corona's 99.99th
# percentile of luminance outside the Moon sits at 1.0; brighter features
# (prominence cores) stay above 1, nothing is clipped. Orientation and the
# 50 % size apply as for every export. A linear ICC profile is embedded.
def export_hdr32(wd, out_path, orient="", size="full", geometry=None):
    import tifffile
    from . import icc
    from .pipeline import load_big
    hdr = load_big(os.path.join(wd, "hdr_rgb.npy"))
    a = np.asarray(hdr, np.float32)
    if size == "half":
        h2, w2 = a.shape[0] // 2, a.shape[1] // 2
        a = a[:h2 * 2, :w2 * 2].reshape(h2, 2, w2, 2, 3).mean(axis=(1, 3)).astype(np.float32)
    a = np.nan_to_num(np.maximum(a, 0.0), nan=0.0, posinf=0.0)
    Y = 0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2]
    sel = Y > 0
    if geometry is not None:
        q = 0.5 if size == "half" else 1.0
        cy, cx, R = (float(geometry["cy"]) * q, float(geometry["cx"]) * q,
                     float(geometry["R"]) * q)
        yy = np.arange(a.shape[0], dtype=np.float32)[:, None] - np.float32(cy)
        xx = np.arange(a.shape[1], dtype=np.float32)[None, :] - np.float32(cx)
        sel &= (yy * yy + xx * xx) > np.float32((1.02 * R) ** 2)
        del yy, xx
    ref = float(np.percentile(Y[sel][::7], 99.99)) if sel.any() else 1.0
    del Y, sel
    a /= np.float32(max(ref, 1e-12))
    a = apply_orient(a, orient)
    prof = icc.linear_profile()
    tifffile.imwrite(out_path, np.ascontiguousarray(a, np.float32), photometric="rgb",
                     extratags=[(34675, 1, len(prof), prof, False)],
                     description=("EclipseForgeHDR merged HDR; scene-linear, sRGB primaries, "
                                  "camera white balance; no look applied; 1.0 = the corona's "
                                  "99.99th luminance percentile outside the Moon"))
    return ref


def plain_stack(wd, size="full", geometry=None, step=1):
    """THE PLAIN HDR STACK (2026-11-08): the merge itself made viewable with one
    neutral stretch -- no detail layers, no look, no sharpening -- as a
    starting point for finishing elsewhere, and as a control picture of what
    the stack holds. Whatever the look on tab 3 is, this is the same.

    The stretch is a logarithm on LUMINANCE, the colour carried by the ratio
    (so it is not shifted channel by channel): 1.0 is the corona's 99.99th
    percentile outside the Moon, as in the 32-bit export, the top of the scale
    the 99.999th of the whole frame (prominence cores included), and the log's
    knee is set so the sky -- the 2nd percentile outside the Moon -- lands at
    6 % of the output. Returns display-encoded RGB in 0..1 (float32).
    `step` decimates for a thumbnail."""
    from .pipeline import load_big
    hdr = load_big(os.path.join(wd, "hdr_rgb.npy"))
    a = np.asarray(hdr[::step, ::step] if step > 1 else hdr, np.float32)
    if size == "half" and step == 1:
        h2, w2 = a.shape[0] // 2, a.shape[1] // 2
        a = a[:h2 * 2, :w2 * 2].reshape(h2, 2, w2, 2, 3).mean(axis=(1, 3)).astype(np.float32)
    a = np.nan_to_num(np.maximum(a, 0.0), nan=0.0, posinf=0.0)
    Y = 0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2]
    sel = Y > 0
    if geometry is not None:
        q = (0.5 if (size == "half" and step == 1) else 1.0) / float(step)
        cy, cx, R = (float(geometry["cy"]) * q, float(geometry["cx"]) * q, float(geometry["R"]) * q)
        yy = np.arange(a.shape[0], dtype=np.float32)[:, None] - np.float32(cy)
        xx = np.arange(a.shape[1], dtype=np.float32)[None, :] - np.float32(cx)
        sel &= (yy * yy + xx * xx) > np.float32((1.02 * R) ** 2)
        del yy, xx
    if not sel.any():
        sel = Y > 0
    sub = Y[sel][::3] if sel.sum() > 300000 else Y[sel]
    ref = float(np.percentile(sub, 99.99)) if sub.size else 1.0
    ref = max(ref, 1e-12)
    top = max(1.0, float(np.percentile(sub, 99.999)) / ref) if sub.size else 1.0
    sky = float(np.percentile(sub, 2.0)) / ref if sub.size else 1e-4
    sky = min(max(sky, 1e-7), 0.5)
    lo, hi = 0.0, 16.0                       # log10 k: knee placed by bisection
    for _ in range(40):
        m = 0.5 * (lo + hi)
        k = 10.0 ** m
        if np.log1p(k * sky) / np.log1p(k * top) > 0.06:
            hi = m
        else:
            lo = m
    k = 10.0 ** (0.5 * (lo + hi))
    Yn = Y / np.float32(ref)
    f = (np.log1p(np.float32(k) * Yn) / np.float32(np.log1p(k * top))).astype(np.float32)
    g = np.where(Yn > 1e-12, f / np.maximum(Yn, 1e-12), 0.0).astype(np.float32)
    out = a / np.float32(ref) * g[:, :, None]
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def write_picture(arr, fmt, out_path, gray=False, description=""):
    """One display-encoded picture (0..1) to tif16 | tif8 | png | jpg, tagged
    sRGB when it is colour."""
    from . import icc
    _prof = icc.srgb_profile()
    if gray and arr.ndim == 3:
        arr = np.ascontiguousarray(0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2])
    _tags = [] if gray else [(34675, 1, len(_prof), _prof, False)]
    if fmt == "tif16":
        import tifffile
        tifffile.imwrite(out_path, (arr * 65535 + 0.5).astype(np.uint16), compression="zlib",
                         extratags=_tags, photometric="minisblack" if gray else "rgb",
                         description=description)
    elif fmt == "tif8":
        import tifffile
        tifffile.imwrite(out_path, (arr * 255 + 0.5).astype(np.uint8), compression="zlib",
                         extratags=_tags, photometric="minisblack" if gray else "rgb")
    elif fmt == "png":
        a16 = (arr * 65535 + 0.5).astype(np.uint16)
        try:
            import cv2
            cv2.imwrite(out_path, a16 if gray else a16[:, :, ::-1])
            if not gray:
                _png_add_iccp(out_path, _prof)
        except Exception:
            Image.fromarray((arr * 255 + 0.5).astype(np.uint8)).save(
                out_path, icc_profile=(None if gray else _prof))
    elif fmt == "jpg":
        Image.fromarray((arr * 255 + 0.5).astype(np.uint8)).save(
            out_path, quality=92, optimize=True, icc_profile=(None if gray else _prof))
    else:
        raise ValueError(fmt)
    return out_path


def export(layers: Layers, params, fmt, out_path, view="composite", size="full",
           notes=None, thumb=None, keep=None, rgb_in=None):
    """fmt: tif16 | tif8 | png (16-bit when OpenCV present, else 8-bit) | jpg.
    notes: an optional list the caller passes in to collect warnings about the
    file that was just written -- see the black-point check below.
    view: composite | mgn | fnrgf | nafe | inner | prom | tangential |
    partialconv | flat (detail views export grayscale).
    size: full | half (half = 2x2 binned, ~2x better SNR).
    rgb_in: an already rendered picture (before orientation) to write instead
    of rendering -- the corona file beside the prominence layer."""
    rgb = render(layers, params, preview=False, view=view, keep=keep) if rgb_in is None else rgb_in
    if keep is not None:          # the rendered picture, for the prominence-layer export
        keep["rgb"] = rgb
    # THE BLACK POINT CLIPS EACH CHANNEL ON ITS OWN, and used to say nothing
    # when it did. Where green and blue fall under it and red does not, the
    # outer field prints as flat saturated red with the structure still visible
    # in it -- a test export did exactly that, and looked like a stacking
    # fault rather than a slider. Count it and say so.
    if notes is not None and view == "composite":
        try:
            _bb = float((params or {}).get("bgBlack", 0.0) or 0.0)
            if _bb > 0:
                _h, _w = rgb.shape[:2]
                _dy = np.arange(_h, dtype=np.float32)[:, None] - layers.cy
                _dx = np.arange(_w, dtype=np.float32)[None, :] - layers.cx
                _out = (_dy * _dy + _dx * _dx) > (layers.Rmask + 8.0) ** 2
                _n = float(_out.sum())
                if _n > 1000.0:
                    _flat = (_out & (rgb[:, :, 1] <= 0.0) & (rgb[:, :, 2] <= 0.0)
                             & (rgb[:, :, 0] > 0.2))
                    _f = float(_flat.sum()) / _n
                    if _f > 0.01:
                        notes.append(
                            "WARNING: Black point %.3f drives green and blue to "
                            "zero on %.0f%% of the corona while red stays up, so "
                            "that area prints as flat red. Lower Black point, or "
                            "correct the colour before raising it." % (_bb, 100.0 * _f))
        except Exception:
            pass
    rgb = apply_orient(rgb, (params or {}).get("orient", ""))
    if size == "half":
        H2, W2 = rgb.shape[0] // 2 * 2, rgb.shape[1] // 2 * 2
        rgb = rgb[:H2, :W2].reshape(H2 // 2, 2, W2 // 2, 2, -1).mean(axis=(1, 3))
        if rgb.shape[-1] == 1:
            rgb = rgb[:, :, 0]
        rgb = np.ascontiguousarray(rgb)
    gray = view not in ("composite", "moon")
    arr16 = (rgb[:, :, 0] if gray else rgb)
    # MONOCHROME composite: one channel, the picture's luminance
    if view == "composite" and int((params or {}).get("colourMode", 0) or 0) == 1 and rgb.ndim == 3:
        gray = True
        arr16 = np.ascontiguousarray(0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2])
    # Tag the file. The render is already in display encoding (the browser
    # preview shows these exact bytes as sRGB), so sRGB is what it IS -- but it
    # was going out untagged, leaving every host to guess. Image editors guessed
    # right by accident; astronomy software assumes linear and got it wrong.
    from . import icc
    _prof = icc.srgb_profile()
    # ONLY ON RGB (0.22.78). This is an RGB sRGB profile, and it was being
    # written into minisblack TIFFs and mode-L JPEGs, where the profile class
    # does not match the data -- some hosts flag it, others apply it. A detail
    # view is a single channel of measurement, not colour, so it goes untagged.
    _tags = [] if gray else [(34675, 1, len(_prof), _prof, False)]
    if fmt == "tif16":
        import tifffile
        tifffile.imwrite(out_path, (arr16 * 65535 + 0.5).astype(np.uint16),
                         compression="zlib", extratags=_tags,
                         photometric="minisblack" if gray else "rgb",
                         description="eclipseforgehdr %s, range %s, params: %s"
                         % (view, _range_note(arr16, gray), json.dumps(params)))
    elif fmt == "tif8":
        import tifffile
        tifffile.imwrite(out_path, (arr16 * 255 + 0.5).astype(np.uint8),
                         compression="zlib", extratags=_tags,
                         photometric="minisblack" if gray else "rgb")
    elif fmt == "png":
        arr = (arr16 * 65535 + 0.5).astype(np.uint16)
        try:
            import cv2
            cv2.imwrite(out_path, arr if gray else arr[:, :, ::-1])
            if not gray:
                _png_add_iccp(out_path, _prof)   # cv2 writes no profile at all
        except Exception:
            Image.fromarray((arr16 * 255 + 0.5).astype(np.uint8)).save(
                out_path, icc_profile=(None if gray else _prof))
    elif fmt == "jpg":
        Image.fromarray((arr16 * 255 + 0.5).astype(np.uint8)).save(
            out_path, quality=92, optimize=True,
            icc_profile=(None if gray else _prof))
    else:
        raise ValueError(fmt)
    if thumb:
        try:
            thumbnail(arr16, thumb)
        except Exception:
            pass
    return out_path

